"""Универсальное потокобезопасное хранилище OAuth2-токенов с refresh_token.

Подходит для любых OAuth2-провайдеров с коротким access_token и (возможно одноразовым) refresh_token:
VK ID, Google, GitHub, Яндекс OAuth, Microsoft и внешние пользовательские коннекторы.

Решает три главные проблемы автосистем:
1. Гонка потоков (double-checked locking с перечитыванием из БД): два параллельных потока никогда не
   отправят один и тот же одноразовый refresh_token.
2. Временные сбои сети/VPN: ретраи с паузой и TransientAuthError вместо тихого return None, которое
   сбрасывало источник в auth_expired.
3. Превентивное продление (keepalive) заранее до истечения TTL + безопасный read-only inspect_meta().
"""

from collections.abc import Callable
from datetime import UTC, datetime
import json
import logging
import threading
import time
from typing import Any

import httpx
from sqlalchemy.orm import Session, sessionmaker

from monitor.config import Settings
from monitor.secrets import SecretsError, get_secret, put_secret
from monitor.sessions.base import AuthRevokedError, TransientAuthError
from monitor.sources_config import ensure_owner

log = logging.getLogger(__name__)

_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[tuple[str, str], threading.Lock] = {}

RefreshFn = Callable[[dict[str, Any], Session, Settings, httpx.Client], dict[str, Any]]


def _lock_for(kind: str, name: str) -> threading.Lock:
    key = (kind, name)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


class OAuthRefreshStore:
    """Абстрактное хранилище OAuth2-пары (access_token + refresh_token) в таблице credentials."""

    def __init__(
        self,
        cred_kind: str,
        cred_name: str,
        refresh_fn: RefreshFn,
        *,
        leeway_s: int = 600,
        max_retries: int = 3,
        retry_delay: float = 1.5,
    ):
        self.cred_kind = cred_kind
        self.cred_name = cred_name
        self.refresh_fn = refresh_fn
        self.leeway_s = leeway_s
        self.max_retries = max_retries
        self.retry_delay = retry_delay

    def _read(self, session: Session, settings: Settings) -> dict[str, Any] | None:
        try:
            owner_id = ensure_owner(session, settings.owner_tg_id).id
            raw = get_secret(session, settings, owner_id, self.cred_kind, self.cred_name)
        except (SecretsError, Exception):
            return None
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except ValueError:
            return None

    def save(self, session: Session, settings: Settings, token: dict[str, Any]) -> None:
        """Сохраняет свежий токен, сбрасывая флаги прошлой ошибки/отзыва."""
        clean = {
            **token,
            "refreshed_at": datetime.now(UTC).isoformat(),
            "revoked": False,
            "last_error": None,
        }
        owner_id = ensure_owner(session, settings.owner_tg_id).id
        put_secret(session, settings, owner_id, self.cred_kind, self.cred_name, json.dumps(clean))

    def _save_status(self, session: Session, settings: Settings, token: dict[str, Any], *,
                     revoked: bool = False, error: str | None = None) -> None:
        updated = {**token, "revoked": revoked, "last_error": (error or "")[:300] or None}
        owner_id = ensure_owner(session, settings.owner_tg_id).id
        put_secret(session, settings, owner_id, self.cred_kind, self.cred_name, json.dumps(updated))

    def inspect_meta(self, session: Session, settings: Settings) -> dict[str, Any] | None:
        """Безопасные метаданные токена без секретов и без сетевых запросов."""
        token = self._read(session, settings)
        if not token or not token.get("access_token"):
            return None
        expires_in = round(float(token.get("expires_at") or 0) - time.time())
        return {
            "expires_in_s": expires_in,
            "expired": expires_in <= 0,
            "has_refresh": bool(token.get("refresh_token")),
            "scope": token.get("scope") or "",
            "user_id": token.get("user_id"),
            "refreshed_at": token.get("refreshed_at"),
            "revoked": bool(token.get("revoked")),
            "last_error": token.get("last_error"),
        }

    def get_access_token(
        self,
        session: Session,
        settings: Settings,
        *,
        http: httpx.Client | None = None,
        leeway_s: int | None = None,
        raise_transient: bool = False,
    ) -> str | None:
        """Возвращает действующий access_token; при необходимости потокобезопасно продлевает его.

        None — входа не было или refresh_token отозван.
        При raise_transient=True пробрасывает TransientAuthError вместо None, чтобы вызывающий код
        отличал обрыв сети от реального протухания доступа.
        """
        margin = self.leeway_s if leeway_s is None else leeway_s
        token = self._read(session, settings)
        if not token or not token.get("access_token"):
            return None
        if float(token.get("expires_at") or 0) - time.time() > margin:
            return str(token["access_token"])
        if token.get("revoked") or not token.get("refresh_token"):
            return None

        # Double-checked locking: внутри лока перечитываем БД в свежей сессии,
        # чтобы второй поток сразу получил уже обновлённый токен и не сжёг одноразовый refresh_token
        lock = _lock_for(self.cred_kind, self.cred_name)
        factory = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
        with lock:
            with factory() as fresh_sess:
                token = self._read(fresh_sess, settings)
                if not token or not token.get("access_token"):
                    return None
                if float(token.get("expires_at") or 0) - time.time() > margin:
                    return str(token["access_token"])
                if token.get("revoked") or not token.get("refresh_token"):
                    return None

                own = http is None
                client = http or httpx.Client(timeout=30)
                last_transient: Exception | None = None
                try:
                    for attempt in range(self.max_retries):
                        try:
                            fresh = self.refresh_fn(token, fresh_sess, settings, client)
                            # Сохраняем прежние поля (например, user_id/device_id), если ответ их не повторил
                            merged = {**token, **fresh}
                            self.save(fresh_sess, settings, merged)
                            fresh_sess.commit()
                            return str(merged["access_token"])
                        except AuthRevokedError as exc:
                            log.warning("OAuth %s/%s: токен отозван или истёк: %s", self.cred_kind, self.cred_name, exc)
                            self._save_status(fresh_sess, settings, token, revoked=True, error=str(exc))
                            fresh_sess.commit()
                            return None
                        except (httpx.HTTPError, TransientAuthError) as exc:
                            last_transient = exc
                            if attempt + 1 < self.max_retries and self.retry_delay > 0:
                                time.sleep(self.retry_delay * (attempt + 1))
                finally:
                    if own:
                        client.close()

                # Сеть или сервер временно недоступны: сохраняем last_error, но НЕ помечаем revoked!
                log.warning("OAuth %s/%s: временная ошибка продления: %s", self.cred_kind, self.cred_name, last_transient)
                self._save_status(fresh_sess, settings, token, revoked=False, error=f"сеть: {last_transient}")
                fresh_sess.commit()
                # Если старый access_token формально ещё не истёк (продлевали заранее), можно вернуть его
                if float(token.get("expires_at") or 0) - time.time() > 15:
                    return str(token["access_token"])
                if raise_transient:
                    raise TransientAuthError(f"Не удалось продлить токен {self.cred_kind}: {last_transient}") from last_transient
                return None

    def keepalive(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        *,
        leeway_s: int = 1500,
        http: httpx.Client | None = None,
    ) -> str | None:
        """Превентивное продление для планировщика. Возвращает короткий итог или None."""
        with session_factory() as session:
            meta = self.inspect_meta(session, settings)
            if meta is None or not meta["has_refresh"]:
                return None
            if meta["revoked"]:
                return "нужен повторный вход"
            if meta["expires_in_s"] > leeway_s:
                return f"ок (ещё {meta['expires_in_s'] // 60} мин)"
            tok = self.get_access_token(session, settings, http=http, leeway_s=leeway_s, raise_transient=True)
            return "продлён" if tok else "нужен повторный вход"
