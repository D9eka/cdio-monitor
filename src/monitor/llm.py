"""Нейронка через OpenAI-совместимый API (DeepSeek и другие): LLM_BASE_URL, LLM_API_KEY, LLM_MODEL в .env.

- Ответ строго JSON и проверяется pydantic-схемой. Не по схеме — одна повторная попытка с текстом ошибки.
- Каждый вызов записывается в llm_runs: вход, ответ, токены. Тот же вход второй раз не отправляется,
  поэтому повторный прогон бесплатный, а разбор можно повторить, поменяв только код применения.
- Без ключа нейронка не вызывается вовсе (NoLlm), всё остальное работает как раньше.
"""

import hashlib
import json
import re
import time
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from monitor.config import Settings
from monitor.models import LlmRun

_THINK_RE = re.compile(r"(?:<think>.*?</think>|<\|thought\|>.*?(?:<channel\|>|</thought>))", re.S | re.I)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)

T = TypeVar("T", bound=BaseModel)


class NoLlm(Exception):
    """Нейронка не настроена: нет LLM_API_KEY или LLM_MODEL."""


class LlmError(Exception):
    """Нейронка не ответила или дважды ответила не по схеме."""


def configured(settings: Settings) -> bool:
    from monitor.agent.providers import resolve_processing_endpoint

    return resolve_processing_endpoint(settings) is not None


def _extract_json_text(text: str) -> str:
    """Вытаскивает чистый JSON даже если локальная модель обернула его в <think> или ```json."""
    cleaned = _THINK_RE.sub("", text or "").strip()
    m = _FENCE_RE.search(cleaned)
    if m:
        cleaned = m.group(1).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start >= 0 and end > start:
        return cleaned[start : end + 1]
    return cleaned


def schema_hint(schema: type[BaseModel]) -> str:
    """Схема ответа для промпта: модели проще держать формат, если он показан явно."""
    return json.dumps(schema.model_json_schema(), ensure_ascii=False, separators=(",", ":"))


class Llm:
    def __init__(self, settings: Settings, client=None):
        self.is_local = False
        if client is None:
            from monitor.agent.providers import resolve_processing_endpoint

            ep = resolve_processing_endpoint(settings)
            if ep is None:
                raise NoLlm(
                    "нейронка не настроена: выберите локальную модель в «Настройке моделей» или впишите LLM_API_KEY и LLM_MODEL в .env"
                )
            from openai import AsyncOpenAI

            self.is_local = bool(ep["is_local"])
            client = AsyncOpenAI(
                base_url=ep["base_url"] or None,
                api_key=ep["api_key"],
                timeout=300 if self.is_local else 120,
                max_retries=1 if self.is_local else 2,
            )
            self.model = ep["model"]
            thinking = ep["thinking"]
            if self.is_local:
                self.extra = {
                    "extra_body": {
                        "chat_template_kwargs": {"enable_thinking": bool(thinking is True)},
                        "repeat_penalty": 1.05,
                    }
                }
            else:
                self.extra = (
                    {}
                    if thinking is None
                    else {"extra_body": {"thinking": {"type": "enabled" if thinking else "disabled"}}}
                )
        else:
            self.model = settings.llm_model or "test"
            self.extra = (
                {}
                if settings.llm_thinking is None
                else {"extra_body": {"thinking": {"type": "enabled" if settings.llm_thinking else "disabled"}}}
            )
        self.client = client

    def key(self, task: str, version: int, messages: list[dict]) -> str:
        raw = json.dumps([self.model, task, version, messages], ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def cached(self, session: Session, task: str, version: int, messages: list[dict], schema: type[T]) -> T | None:
        run = session.scalar(select(LlmRun).where(LlmRun.key == self.key(task, version, messages)))
        if run is None or run.response_json is None or run.error:
            return None
        try:
            return schema.model_validate(run.response_json)
        except ValidationError:
            return None  # схему поменяли: спросим заново

    async def ask(self, session: Session, task: str, version: int, messages: list[dict], schema: type[T]) -> T:
        found = self.cached(session, task, version, messages, schema)
        if found is not None:
            return found
        # Пока ждём ответ модели (секунды), в базе ничего не меняем: иначе открытая запись держит SQLite,
        # и остальные задачи автообновления получают «database is locked». Итог пишется после ответа
        usage = {"prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0}
        started = time.monotonic()
        dialog = list(messages)
        result, error = None, None
        try:
            for _ in range(2):
                text = await self._complete(usage, dialog)
                try:
                    result = schema.model_validate(json.loads(_extract_json_text(text)))
                    error = None
                    break
                except (json.JSONDecodeError, ValidationError) as exc:
                    error = f"ответ не по схеме: {str(exc)[:800]}"
                    dialog += [{"role": "assistant", "content": text},
                               {"role": "user", "content": f"Ответ не по схеме: {str(exc)[:800]}\n"
                                                           "Верни исправленный ответ: только JSON по той же схеме."}]
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:1000]
        key = self.key(task, version, messages)
        run = session.scalar(select(LlmRun).where(LlmRun.key == key))
        if run is None:
            run = LlmRun(key=key, task=task, model=self.model, request_json=messages)
            session.add(run)
        run.prompt_tokens, run.cached_tokens, run.completion_tokens = (
            usage["prompt_tokens"], usage["cached_tokens"], usage["completion_tokens"])
        run.took_s = round(time.monotonic() - started, 2)
        run.response_json = result.model_dump(mode="json") if result is not None else None
        run.error = error
        session.flush()
        if result is None:
            raise LlmError(error)
        return result

    async def _complete(self, usage: dict, dialog: list[dict]) -> str:
        max_tok = 1536
        try:
            resp = await self.client.chat.completions.create(
                model=self.model,
                messages=dialog,
                temperature=0,
                max_tokens=max_tok,
                response_format={"type": "json_object"},
                **self.extra,
            )
        except Exception:
            if not self.is_local:
                raise
            # Часть локальных серверов отклоняет response_format=json_object или extra_body
            try:
                resp = await self.client.chat.completions.create(
                    model=self.model, messages=dialog, temperature=0, max_tokens=max_tok, **self.extra
                )
            except Exception:
                resp = await self.client.chat.completions.create(
                    model=self.model, messages=dialog, temperature=0, max_tokens=max_tok
                )
        u = getattr(resp, "usage", None)
        if u is not None:
            usage["prompt_tokens"] += u.prompt_tokens or 0
            usage["completion_tokens"] += u.completion_tokens or 0
            # DeepSeek: prompt_cache_hit_tokens; OpenAI: prompt_tokens_details.cached_tokens
            details = getattr(u, "prompt_tokens_details", None)
            usage["cached_tokens"] += (getattr(u, "prompt_cache_hit_tokens", None)
                                       or (getattr(details, "cached_tokens", None) if details else None) or 0)
        return resp.choices[0].message.content or ""


def estimate_tokens(messages: list[dict]) -> int:
    """Грубая оценка без токенизатора: русский текст около 3 символов на токен."""
    return sum(len(m["content"]) for m in messages) // 3 + 4 * len(messages)


def usage(session: Session, settings: Settings) -> dict[str, Any]:
    """Сколько ушло токенов по задачам и примерно рублей по ценам из .env."""
    rows = session.execute(select(LlmRun.task, func.count(), func.sum(LlmRun.prompt_tokens), func.sum(LlmRun.cached_tokens),
                                  func.sum(LlmRun.completion_tokens), func.sum(case((LlmRun.error.is_not(None), 1), else_=0)))
                           .group_by(LlmRun.task)).all()
    out: dict[str, Any] = {"tasks": {}, "rub": 0.0}
    for task, calls, prompt, cached, completion, errors in rows:
        prompt, cached, completion = prompt or 0, cached or 0, completion or 0
        rub = ((prompt - cached) * settings.llm_price_in + cached * settings.llm_price_cached
               + completion * settings.llm_price_out) / 1_000_000
        out["tasks"][task] = {"calls": calls, "prompt": prompt, "cached": cached, "completion": completion,
                              "errors": errors or 0, "rub": round(rub, 2)}
        out["rub"] += rub
    out["rub"] = round(out["rub"], 2)
    return out
