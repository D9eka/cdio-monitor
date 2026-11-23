"""Мульти-провайдер LLM для ИИ-агента: облако (DeepSeek и др.), LM Studio, Ollama и кастомные OpenAI API.

- Автоматически обнаруживает модели на локальных серверах (LM Studio /v1/models, Ollama /api/tags)
  и на облачном API (/models).
- Пользовательские провайдеры хранятся в data/agent/providers.json и правятся прямо с сайта.
- Поддерживает переключение модели и провайдера на лету для чата и для «переваривания» базы знаний.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from monitor.config import Settings

PROVIDERS_FILE = "providers.json"


class ProviderError(Exception):
    """Провайдер LLM не найден или не настроен."""


@dataclass
class ProviderSpec:
    id: str
    name: str
    kind: str  # cloud | lmstudio | ollama | custom
    base_url: str
    api_key: str = ""
    default_model: str = ""
    supports_tools: bool = True
    thinking: bool | None = None
    enabled: bool = True
    builtin: bool = False
    models: list[str] = field(default_factory=list)
    embedding_models: list[str] = field(default_factory=list)
    model_tools: dict[str, bool] = field(default_factory=dict)
    online: bool | None = None
    error: str | None = None

    def model_supports_tools(self, model_name: str | None = None) -> bool:
        if model_name and model_name in self.model_tools:
            return self.model_tools[model_name]
        return self.supports_tools

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "base_url": self.base_url,
            "has_key": bool(self.api_key),
            "default_model": self.default_model,
            "supports_tools": self.supports_tools,
            "thinking": self.thinking,
            "enabled": self.enabled,
            "builtin": self.builtin,
            "models": self.models,
            "embedding_models": self.embedding_models,
            "model_tools": self.model_tools,
            "online": self.online,
            "error": self.error,
        }


def _providers_path(settings: Settings) -> Path:
    return settings.agent_dir / PROVIDERS_FILE


def load_custom_providers(settings: Settings) -> list[dict[str, Any]]:
    path = _providers_path(settings)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_custom_providers(settings: Settings, items: list[dict[str, Any]]) -> None:
    path = _providers_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    cleaned: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items:
        pid = str(raw.get("id") or "").strip()
        base_url = str(raw.get("base_url") or "").strip()
        if not pid or not base_url or pid in seen or pid in ("cloud", "lmstudio", "ollama"):
            continue
        seen.add(pid)
        cleaned.append({
            "id": pid,
            "name": str(raw.get("name") or pid).strip(),
            "kind": str(raw.get("kind") or "custom"),
            "base_url": base_url.rstrip("/"),
            "api_key": str(raw.get("api_key") or ""),
            "default_model": str(raw.get("default_model") or "").strip(),
            "supports_tools": bool(raw.get("supports_tools", True)),
            "thinking": raw.get("thinking"),
            "enabled": bool(raw.get("enabled", True)),
        })
    path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")


def builtin_providers(settings: Settings) -> list[ProviderSpec]:
    items: list[ProviderSpec] = []
    if settings.llm_api_key and (settings.llm_base_url or settings.llm_model):
        default_m = settings.chat_llm_model or settings.llm_model or ""
        thinking = settings.chat_llm_thinking if settings.chat_llm_thinking is not None else settings.llm_thinking
        name = "DeepSeek" if (settings.llm_base_url or "").lower().find("deepseek") >= 0 else "Облако (.env)"
        items.append(
            ProviderSpec(
                id="cloud",
                name=name,
                kind="cloud",
                base_url=(settings.llm_base_url or "https://api.openai.com/v1").rstrip("/"),
                api_key=settings.llm_api_key,
                default_model=default_m,
                supports_tools=True,
                thinking=thinking,
                enabled=True,
                builtin=True,
                models=[m for m in dict.fromkeys([default_m, settings.llm_model or ""]) if m],
            )
        )
    items.append(
        ProviderSpec(
            id="lmstudio",
            name="LM Studio (локальная)",
            kind="lmstudio",
            base_url=settings.lmstudio_url.rstrip("/"),
            api_key="lm-studio",
            default_model="",
            supports_tools=True,
            thinking=None,
            enabled=True,
            builtin=True,
        )
    )
    items.append(
        ProviderSpec(
            id="ollama",
            name="Ollama (локальная)",
            kind="ollama",
            base_url=settings.ollama_url.rstrip("/"),
            api_key="ollama",
            default_model="",
            supports_tools=True,
            thinking=None,
            enabled=True,
            builtin=True,
        )
    )
    for raw in load_custom_providers(settings):
        items.append(
            ProviderSpec(
                id=raw["id"],
                name=raw.get("name") or raw["id"],
                kind=raw.get("kind") or "custom",
                base_url=raw["base_url"].rstrip("/"),
                api_key=raw.get("api_key") or "",
                default_model=raw.get("default_model") or "",
                supports_tools=bool(raw.get("supports_tools", True)),
                thinking=raw.get("thinking"),
                enabled=bool(raw.get("enabled", True)),
                builtin=False,
                models=[raw["default_model"]] if raw.get("default_model") else [],
            )
        )
    return items


async def _probe_one(spec: ProviderSpec, http: httpx.AsyncClient) -> ProviderSpec:
    if not spec.enabled:
        spec.online = False
        return spec
    is_local = spec.kind in ("lmstudio", "ollama") or "127.0.0.1" in spec.base_url or "localhost" in spec.base_url
    timeout = 1.5 if is_local else 4.0
    headers = {"Authorization": f"Bearer {spec.api_key}"} if spec.api_key else {}
    urls: list[str] = []
    if spec.kind == "ollama":
        root = spec.base_url[:-3] if spec.base_url.endswith("/v1") else spec.base_url
        urls.append(f"{root}/api/tags")
    urls.append(f"{spec.base_url}/models")

    for url in urls:
        try:
            resp = await http.get(url, headers=headers, timeout=timeout)
            if resp.status_code >= 400:
                spec.error = f"HTTP {resp.status_code}"
                continue
            payload = resp.json()
            found: list[str] = []
            emb_found: list[str] = []
            # LM Studio отдаёт и models (с capabilities/type), и data (OpenAI-формат)
            raw_entries = list(payload.get("models") or []) + list(payload.get("data") or [])
            for entry in raw_entries:
                if not isinstance(entry, dict):
                    continue
                mid = entry.get("id") or entry.get("name") or entry.get("model")
                if not isinstance(mid, str) or not mid:
                    continue
                mtype = str(entry.get("type") or "").lower()
                is_embed = "embed" in mid.lower() or mtype == "embeddings"
                if is_embed:
                    if mid not in emb_found:
                        emb_found.append(mid)
                    continue
                if mid not in found:
                    found.append(mid)
                caps = entry.get("capabilities")
                if isinstance(caps, list) and mid not in spec.model_tools:
                    spec.model_tools[mid] = any("tool" in str(c).lower() for c in caps)
            if emb_found:
                spec.embedding_models = emb_found
            if found:
                # Сохраняем приоритет: если есть deepseek-v4-pro и chat_llm_model не задана явно — ставим первой
                merged = list(dict.fromkeys(found + spec.models))
                spec.models = merged
                if not spec.default_model:
                    spec.default_model = found[0]
            spec.online = True
            spec.error = None
            return spec
        except Exception as exc:
            spec.error = type(exc).__name__
    spec.online = False
    return spec


async def discover_providers(settings: Settings, probe: bool = True) -> list[ProviderSpec]:
    """Возвращает все провайдеры; при probe=True быстро проверяет доступность и список моделей."""
    specs = builtin_providers(settings)
    if not probe:
        return specs
    async with httpx.AsyncClient() as http:
        await asyncio.gather(*(_probe_one(s, http) for s in specs))
    # Для DeepSeek предпочитаем deepseek-v4-pro в чате и переваривании, если явно не переопределено
    for s in specs:
        if s.id == "cloud" and not settings.chat_llm_model and "deepseek-v4-pro" in s.models:
            s.default_model = "deepseek-v4-pro"
    return specs


async def resolve_provider(
    settings: Settings,
    provider_id: str | None = None,
    model: str | None = None,
    *,
    prefer_pro: bool = True,
) -> tuple[Any, ProviderSpec, str]:
    """Возвращает (AsyncOpenAI, ProviderSpec, model_name) для чата или переваривания."""
    from openai import AsyncOpenAI

    specs = await discover_providers(settings, probe=True)
    chosen: ProviderSpec | None = None
    if provider_id:
        chosen = next((s for s in specs if s.id == provider_id), None)
        if chosen is None:
            raise ProviderError(f"Провайдер LLM «{provider_id}» не найден")
    else:
        # Сначала облачный провайдер (если настроен), иначе первый живой локальный (LM Studio / Ollama)
        chosen = next((s for s in specs if s.id == "cloud" and s.enabled), None)
        if chosen is None:
            chosen = next((s for s in specs if s.online and s.models), None)
        if chosen is None:
            raise ProviderError(
                "Не настроен ни один провайдер LLM: задайте LLM_API_KEY в .env или запустите LM Studio / Ollama"
            )

    resolved_model = (model or "").strip()
    if not resolved_model:
        if prefer_pro and chosen.id == "cloud" and "deepseek-v4-pro" in chosen.models and not settings.chat_llm_model:
            resolved_model = "deepseek-v4-pro"
        else:
            resolved_model = chosen.default_model or (chosen.models[0] if chosen.models else "")
    if not resolved_model:
        raise ProviderError(
            f"У провайдера «{chosen.name}» не найдена модель. Загрузите модель в {chosen.name} или укажите её имя."
        )

    is_local = chosen.kind in ("lmstudio", "ollama")
    client = AsyncOpenAI(
        base_url=chosen.base_url,
        api_key=chosen.api_key or "not-needed",
        timeout=300.0 if is_local else 180.0,
        max_retries=1 if is_local else 2,
    )
    return client, chosen, resolved_model
