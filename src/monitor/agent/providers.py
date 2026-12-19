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
from urllib.parse import urlparse

import httpx

from monitor.config import Settings

PROVIDERS_FILE = "providers.json"
MODEL_PREFS_FILE = "model_prefs.json"
HIDDEN_PROVIDERS_FILE = "hidden_providers.json"


def is_local_provider(kind: str, base_url: str) -> bool:
    """Определяет, работает ли провайдер локально (данные не уходят на внешние серверы)."""
    if kind in ("lmstudio", "ollama"):
        return True
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except ValueError:
        return False
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or host.endswith(".local"):
        return True
    if host.startswith(("192.168.", "10.")):
        return True
    if host.startswith("172."):
        parts = host.split(".")
        if len(parts) >= 2 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
            return True
    return False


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
            "is_local": is_local_provider(self.kind, self.base_url),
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


def _hidden_path(settings: Settings) -> Path:
    return settings.agent_dir / HIDDEN_PROVIDERS_FILE


def load_hidden_providers(settings: Settings) -> list[str]:
    if getattr(settings, "_isolated_no_env", False):
        return []
    path = _hidden_path(settings)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [str(x).strip() for x in data if isinstance(x, str) and x.strip()] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_hidden_providers(settings: Settings, ids: list[str]) -> list[str]:
    cleaned = list(dict.fromkeys(str(x).strip() for x in ids if str(x).strip()))
    path = _hidden_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
    return cleaned


def remove_provider(settings: Settings, provider_id: str) -> str:
    """Удаляет пользовательский провайдер или скрывает встроенный; сбрасывает модель в model_prefs, если она была выбрана."""
    pid = (provider_id or "").strip()
    customs = load_custom_providers(settings)
    remaining = [c for c in customs if str(c.get("id") or "").strip() != pid]
    if len(remaining) < len(customs):
        save_custom_providers(settings, remaining)
        mode = "deleted"
    else:
        hidden = load_hidden_providers(settings)
        if pid and pid not in hidden:
            hidden.append(pid)
            save_hidden_providers(settings, hidden)
        mode = "hidden"

    prefs = load_model_prefs(settings)
    chat_reset = prefs["chat"]["provider_id"] == pid
    proc_reset = prefs["processing"]["provider_id"] == pid
    if chat_reset or proc_reset:
        save_model_prefs(
            settings,
            chat={"provider_id": None, "model": None} if chat_reset else None,
            processing={"provider_id": None, "model": None} if proc_reset else None,
        )
    return mode


def restore_hidden_provider(settings: Settings, provider_id: str) -> list[str]:
    pid = (provider_id or "").strip()
    hidden = [x for x in load_hidden_providers(settings) if x != pid]
    return save_hidden_providers(settings, hidden)


def builtin_providers(settings: Settings) -> list[ProviderSpec]:
    items: list[ProviderSpec] = []
    hidden = set(load_hidden_providers(settings))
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
    return [s for s in items if s.id not in hidden]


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


def _parse_nightrig_slots(payload: Any) -> list[ProviderSpec]:
    if not isinstance(payload, dict):
        return []
    specs: list[ProviderSpec] = []
    for slot in payload.get("running") or []:
        if not isinstance(slot, dict):
            continue
        if str(slot.get("status") or "").lower() not in ("online", "ready", "running"):
            continue
        urls = slot.get("urls") or {}
        local_url = str(urls.get("local") or "").strip().rstrip("/")
        if not local_url:
            port = slot.get("port")
            if port:
                local_url = f"http://127.0.0.1:{port}/v1"
        if not local_url:
            continue
        slot_id = str(slot.get("id") or local_url).strip()
        alias = str(slot.get("alias") or "").strip()
        model_name = str(slot.get("model") or "").strip()
        label = alias or model_name or slot_id
        models = [m for m in dict.fromkeys([alias, model_name]) if m]
        specs.append(
            ProviderSpec(
                id=f"nightrig:{slot_id}",
                name=f"NightRig — {label}",
                kind="custom",
                base_url=local_url,
                api_key="nightrig",
                default_model=models[0] if models else "",
                supports_tools=True,
                thinking=None,
                enabled=True,
                builtin=True,
                models=models,
                online=True,
            )
        )
    return specs


import logging
import threading
import time

_log = logging.getLogger(__name__)
_NIGHTRIG_CACHE_LOCK = threading.Lock()
_NIGHTRIG_CACHE: dict[str, tuple[float, list[ProviderSpec]]] = {}
_NIGHTRIG_TTL_S = 5.0
_NIGHTRIG_STALE_FALLBACK_S = 30.0
_NIGHTRIG_TIMEOUT_S = 2.0


def _nightrig_cache_get(base: str, *, allow_stale: bool = False) -> list[ProviderSpec] | None:
    now = time.monotonic()
    with _NIGHTRIG_CACHE_LOCK:
        entry = _NIGHTRIG_CACHE.get(base)
        if not entry:
            return None
        ts, items = entry
        age = now - ts
        if age <= _NIGHTRIG_TTL_S or (allow_stale and age <= _NIGHTRIG_STALE_FALLBACK_S):
            return list(items)
    return None


def _nightrig_cache_set(base: str, items: list[ProviderSpec]) -> None:
    with _NIGHTRIG_CACHE_LOCK:
        _NIGHTRIG_CACHE[base] = (time.monotonic(), list(items))


async def _discover_nightrig_providers(settings: Settings, http: httpx.AsyncClient) -> list[ProviderSpec]:
    base = (getattr(settings, "nightrig_url", "") or "").strip().rstrip("/")
    if not base or getattr(settings, "_isolated_no_env", False):
        return []
    cached = _nightrig_cache_get(base)
    if cached is not None:
        return cached
    try:
        resp = await http.get(f"{base}/api/servers", timeout=_NIGHTRIG_TIMEOUT_S)
        if resp.status_code >= 400:
            _log.warning("NightRig %s ответил HTTP %s", base, resp.status_code)
            return _nightrig_cache_get(base, allow_stale=True) or []
        slots = _parse_nightrig_slots(resp.json())
        _nightrig_cache_set(base, slots)
        return slots
    except Exception as exc:
        _log.warning("Ошибка опроса NightRig (%s): %s", base, exc)
        return _nightrig_cache_get(base, allow_stale=True) or []


def _discover_nightrig_sync(settings: Settings) -> list[ProviderSpec]:
    base = (getattr(settings, "nightrig_url", "") or "").strip().rstrip("/")
    if not base or getattr(settings, "_isolated_no_env", False):
        return []
    cached = _nightrig_cache_get(base)
    if cached is not None:
        return cached
    try:
        resp = httpx.get(f"{base}/api/servers", timeout=_NIGHTRIG_TIMEOUT_S)
        if resp.status_code >= 400:
            _log.warning("NightRig %s ответил HTTP %s", base, resp.status_code)
            return _nightrig_cache_get(base, allow_stale=True) or []
        slots = _parse_nightrig_slots(resp.json())
        _nightrig_cache_set(base, slots)
        return slots
    except Exception as exc:
        _log.warning("Ошибка опроса NightRig (%s): %s", base, exc)
        return _nightrig_cache_get(base, allow_stale=True) or []


async def discover_providers(settings: Settings, probe: bool = True) -> list[ProviderSpec]:
    """Возвращает все провайдеры; при probe=True быстро проверяет доступность и список моделей."""
    specs = builtin_providers(settings)
    if not probe:
        return specs
    async with httpx.AsyncClient() as http:
        hidden = set(load_hidden_providers(settings))
        nightrig_specs = [ns for ns in await _discover_nightrig_providers(settings, http) if ns.id not in hidden]
        nightrig_urls = {ns.base_url.rstrip("/") for ns in nightrig_specs}
        # Если NightRig уже занимает порт встроенного lmstudio/ollama (например :1234) —
        # показываем именно живой слот NightRig вместо пустого/дублирующего LM Studio.
        if nightrig_urls:
            specs = [
                s
                for s in specs
                if not (s.id in ("lmstudio", "ollama") and s.base_url.rstrip("/") in nightrig_urls)
            ]
        # Ставим NightRig сразу после cloud (если он есть), чтобы локальные модели были наверху
        insert_at = 1 if specs and specs[0].id == "cloud" else 0
        for idx, ns in enumerate(nightrig_specs):
            specs.insert(insert_at + idx, ns)
        was_nightrig_online = {ns.id: (ns.online, list(ns.models), ns.default_model) for ns in nightrig_specs}
        await asyncio.gather(*(_probe_one(s, http) for s in specs))
        # Если NightRig /api/servers подтверждает online, не сбрасываем слот в offline из-за 503 при прогреве /v1/models
        for s in specs:
            if s.id in was_nightrig_online and not s.online:
                orig_online, orig_models, orig_default = was_nightrig_online[s.id]
                if orig_online and s.error and s.error.startswith("HTTP 5"):
                    s.online = True
                    s.models = list(dict.fromkeys(orig_models + s.models))
                    if not s.default_model:
                        s.default_model = orig_default
    # Для DeepSeek предпочитаем deepseek-v4-pro в чате и переваривании, если явно не переопределено
    for s in specs:
        if s.id == "cloud" and not settings.chat_llm_model and "deepseek-v4-pro" in s.models:
            s.default_model = "deepseek-v4-pro"
    return specs


def _prefs_path(settings: Settings) -> Path:
    return settings.agent_dir / MODEL_PREFS_FILE


def load_model_prefs(settings: Settings) -> dict[str, dict[str, str | None]]:
    """Загружает выбранные пользователем модели по умолчанию для чата и обработки данных."""
    empty = {
        "chat": {"provider_id": None, "model": None},
        "processing": {"provider_id": None, "model": None},
    }
    if getattr(settings, "_isolated_no_env", False):
        return empty
    path = _prefs_path(settings)
    if not path.exists():
        return empty
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(raw, dict):
        return empty
    out = {}
    for role in ("chat", "processing"):
        slot = raw.get(role) if isinstance(raw.get(role), dict) else {}
        pid = str(slot.get("provider_id") or "").strip() or None
        mdl = str(slot.get("model") or "").strip() or None
        out[role] = {"provider_id": pid, "model": mdl}
    return out


def save_model_prefs(
    settings: Settings,
    *,
    chat: dict[str, Any] | None = None,
    processing: dict[str, Any] | None = None,
) -> dict[str, dict[str, str | None]]:
    """Сохраняет выбранные модели для чата и/или обработки данных в data/agent/model_prefs.json."""
    cur = load_model_prefs(settings)
    for role, incoming in (("chat", chat), ("processing", processing)):
        if incoming is None:
            continue
        pid = str(incoming.get("provider_id") or "").strip() or None
        mdl = str(incoming.get("model") or "").strip() or None
        cur[role] = {"provider_id": pid, "model": mdl}
    path = _prefs_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return cur


def resolve_processing_endpoint(settings: Settings) -> dict[str, Any] | None:
    """Синхронно возвращает активный эндпоинт для обработки данных (посты, пары, конспекты).

    Приоритет: выбор пользователя из model_prefs.json['processing'] -> слоты NightRig (если выбран локальный) -> настройки .env.
    """
    prefs = load_model_prefs(settings)["processing"]
    hidden = set(load_hidden_providers(settings))
    nightrig_specs = [ns for ns in _discover_nightrig_sync(settings) if ns.id not in hidden]
    specs = builtin_providers(settings) + nightrig_specs
    if prefs["provider_id"]:
        spec = next((s for s in specs if s.id == prefs["provider_id"] and s.enabled), None)
        # Если в настройках выбран lmstudio (:1234), но запущен NightRig на другом порту (например :1235) — подхватываем его
        if spec is not None and spec.id == "lmstudio" and nightrig_specs:
            try:
                httpx.get(f"{spec.base_url}/models", timeout=0.5).raise_for_status()
            except Exception:
                spec = nightrig_specs[0]
        if spec is not None:
            model = prefs["model"] or spec.default_model or (settings.llm_model if spec.id == "cloud" else "")
            if spec.id.startswith("nightrig:") and spec.default_model:
                model = spec.default_model
            if model:
                return {
                    "provider_id": spec.id,
                    "provider_name": spec.name,
                    "base_url": spec.base_url,
                    "api_key": spec.api_key or "not-needed",
                    "model": model,
                    "is_local": is_local_provider(spec.kind, spec.base_url),
                    "thinking": spec.thinking,
                }
        # Если пользователь явно сохранил провайдера, но его сейчас нет (например, слот NightRig остановлен) —
        # НЕ откатываемся молча на облачный DeepSeek из .env.
        return None
    if settings.llm_api_key and settings.llm_model:
        base_url = (settings.llm_base_url or "").rstrip("/")
        name = "DeepSeek" if "deepseek" in base_url.lower() else "Облако (.env)"
        return {
            "provider_id": "cloud",
            "provider_name": name,
            "base_url": base_url,
            "api_key": settings.llm_api_key,
            "model": settings.llm_model,
            "is_local": is_local_provider("cloud", base_url),
            "thinking": settings.llm_thinking,
        }
    return None


def describe_model_prefs(settings: Settings, specs: list[ProviderSpec]) -> dict[str, Any]:
    """Возвращает сохранённые и фактические (эффективные) модели для чата и обработки данных."""
    saved = load_model_prefs(settings)
    by_id = {s.id: s for s in specs}

    def _eff_chat() -> dict[str, Any]:
        pid, mdl = saved["chat"]["provider_id"], saved["chat"]["model"]
        if pid:
            spec = by_id.get(pid)
            if spec is None:
                return {"provider_id": None, "model": None, "provider_name": None, "is_local": None}
            chosen_model = mdl or spec.default_model or (spec.models[0] if spec.models else None)
            if not chosen_model:
                return {"provider_id": None, "model": None, "provider_name": None, "is_local": None}
            return {
                "provider_id": spec.id,
                "model": chosen_model,
                "provider_name": spec.name,
                "is_local": is_local_provider(spec.kind, spec.base_url),
            }
        spec = next((s for s in specs if s.online and s.models), None) or next((s for s in specs if s.models), None)
        if spec is None:
            return {"provider_id": None, "model": None, "provider_name": None, "is_local": None}
        chosen_model = spec.default_model or (spec.models[0] if spec.models else None)
        return {
            "provider_id": spec.id,
            "model": chosen_model,
            "provider_name": spec.name,
            "is_local": is_local_provider(spec.kind, spec.base_url),
        }

    def _eff_proc() -> dict[str, Any]:
        pid, _mdl = saved["processing"]["provider_id"], saved["processing"]["model"]
        ep = resolve_processing_endpoint(settings)
        if ep is not None:
            return {
                "provider_id": ep["provider_id"],
                "model": ep["model"],
                "provider_name": ep["provider_name"],
                "is_local": ep["is_local"],
            }
        if pid:
            return {"provider_id": None, "model": None, "provider_name": None, "is_local": None}
        spec = next((s for s in specs if s.online and s.models), None)
        if spec is None:
            return {"provider_id": None, "model": None, "provider_name": None, "is_local": None}
        return {
            "provider_id": spec.id,
            "model": spec.default_model or (spec.models[0] if spec.models else None),
            "provider_name": spec.name,
            "is_local": is_local_provider(spec.kind, spec.base_url),
        }

    return {"chat": _eff_chat(), "processing": _eff_proc(), "saved": saved}


async def resolve_provider(
    settings: Settings,
    provider_id: str | None = None,
    model: str | None = None,
    *,
    prefer_pro: bool = True,
    role: str = "chat",
) -> tuple[Any, ProviderSpec, str]:
    """Возвращает (AsyncOpenAI, ProviderSpec, model_name) для чата или переваривания."""
    from openai import AsyncOpenAI

    specs = await discover_providers(settings, probe=True)
    if not provider_id and not model:
        pref = load_model_prefs(settings).get(role) or {}
        if pref.get("provider_id") and any(s.id == pref["provider_id"] for s in specs):
            provider_id = pref["provider_id"]
            model = pref.get("model")

    chosen: ProviderSpec | None = None
    if provider_id:
        chosen = next((s for s in specs if s.id == provider_id), None)
        if chosen is None:
            raise ProviderError(f"Провайдер LLM «{provider_id}» не найден")
        if chosen.id == "lmstudio" and not chosen.online:
            nr = next((s for s in specs if s.id.startswith("nightrig:") and s.online and s.models), None)
            if nr is not None:
                chosen = nr
                model = nr.default_model or nr.models[0]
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

    local = is_local_provider(chosen.kind, chosen.base_url)
    client = AsyncOpenAI(
        base_url=chosen.base_url,
        api_key=chosen.api_key or "not-needed",
        timeout=300.0 if local else 180.0,
        max_retries=1 if local else 2,
    )
    return client, chosen, resolved_model
