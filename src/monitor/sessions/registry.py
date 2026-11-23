"""Реестр провайдеров доступа: встроенных и подключаемых из внешних систем.

Любой новый источник (или внешний модуль со своим кодом) вызывает register_provider(provider),
после чего он автоматически:
- отображается на странице «Источники и доступы» (access.status);
- поддерживает кнопку входа с сайта (POST /api/access/{kind}/login);
- участвует в фоновой задаче поддержания токенов (scheduler.keepalive_tokens).
"""

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from monitor.config import Settings
from monitor.models import Artifact, Source
from monitor.secrets import SecretsError, get_secret, put_secret
from monitor.sessions.base import AccessInfo, AccessProvider
from monitor.sources_config import ensure_owner

PROVIDERS: dict[str, AccessProvider] = {}
_BUILTINS_LOADED = False


def register_provider(provider: AccessProvider) -> None:
    """Зарегистрировать провайдер доступа (встроенный или внешний)."""
    PROVIDERS[provider.kind] = provider


def unregister_provider(kind: str) -> None:
    PROVIDERS.pop(kind, None)


def get_provider(kind: str) -> AccessProvider | None:
    ensure_builtins()
    return PROVIDERS.get(kind)


def list_providers() -> list[AccessProvider]:
    ensure_builtins()
    return list(PROVIDERS.values())


def _active_sources(session: Session, type_: str) -> list[Source]:
    from monitor.sync import active

    return [s for s in session.scalars(select(Source).where(Source.type == type_)) if active(s)]


def _has_secret(session: Session, settings: Settings, kind: str, name: str) -> bool:
    try:
        return bool(get_secret(session, settings, ensure_owner(session, settings.owner_tg_id).id, kind, name))
    except SecretsError:
        return False


def _clear_expired(session: Session, type_: str) -> None:
    for s in session.scalars(select(Source).where(Source.type == type_, Source.last_status == "auth_expired")):
        s.last_status = None


# --- встроенные провайдеры ---


class ElearnProvider:
    kind = "elearn"
    title = "eLearn"
    method = "browser"
    sync_job = "sources"

    def inspect(self, session: Session, settings: Settings) -> AccessInfo:
        from monitor.connectors.elearn import TOKEN_KIND

        sources = _active_sources(session, "elearn")
        has = _has_secret(session, settings, TOKEN_KIND, settings.elearn_url)
        state = "expired" if any(s.last_status == "auth_expired" for s in sources) else "ok" if has else "missing"
        return AccessInfo(self.kind, self.title, state, self.method, needed=True)

    async def login(self, session_factory: sessionmaker[Session], settings: Settings) -> None:
        import httpx

        from monitor.connectors.elearn import TOKEN_KIND
        from monitor.elearn import auth
        from monitor.elearn.client import ElearnClient

        base = settings.elearn_url.rstrip("/")
        profile = settings.data_dir / "browser" / "urfu" if settings.lk_persistent_profile else None
        token = await auth.login_browser(base, user_data_dir=profile)
        async with httpx.AsyncClient(timeout=60) as http:
            await ElearnClient(http, base, token).call("core_webservice_get_site_info")
        with session_factory() as session:
            put_secret(session, settings, ensure_owner(session, settings.owner_tg_id).id, TOKEN_KIND, settings.elearn_url, token)
            _clear_expired(session, "elearn")
            session.commit()

    async def keepalive(self, session_factory: sessionmaker[Session], settings: Settings) -> str | None:
        return None  # мобильный токен Moodle долгоживущий


class LkProvider:
    kind = "lk"
    title = "ЛК УрФУ (расписание)"
    method = "browser"
    sync_job = "schedule"

    def inspect(self, session: Session, settings: Settings) -> AccessInfo | None:
        from monitor.lk.client import COOKIES_KIND, LK_SESSION, LK_URL

        sources = session.scalars(select(Source).where(Source.type == "lk")).all()
        has = _has_secret(session, settings, COOKIES_KIND, LK_URL)
        if not sources and not has:
            return None
        state = "expired" if any(s.last_status == "auth_expired" for s in sources) else "ok" if has else "missing"
        note = (
            "Пока Монитор запущен, сессия ЛК продлевается сама каждые 40 мин. "
            "После долгой паузы (например, ночью) Keycloak УрФУ сбрасывает вход."
            if state != "ok"
            else None
        )
        return AccessInfo(self.kind, self.title, state, self.method, needed=True, note=note)

    async def login(self, session_factory: sessionmaker[Session], settings: Settings) -> None:
        from monitor.lk.client import COOKIES_KIND, LK_SESSION, LK_URL

        cookies = await LK_SESSION.interactive_login(settings=settings, channel="auto")
        with session_factory() as session:
            put_secret(session, settings, ensure_owner(session, settings.owner_tg_id).id, COOKIES_KIND, LK_URL, cookies)
            _clear_expired(session, "lk")
            session.commit()

    async def keepalive(self, session_factory: sessionmaker[Session], settings: Settings) -> str | None:
        from monitor.lk.client import LK_SESSION

        res = await LK_SESSION.keepalive(session_factory, settings)
        if res == "ок":
            with session_factory() as session:
                _clear_expired(session, "lk")
                session.commit()
        return res


class KonturProvider:
    kind = "kontur"
    title = "Контур.Толк (расшифровки)"
    method = "browser"
    sync_job = None

    def inspect(self, session: Session, settings: Settings) -> AccessInfo | None:
        from monitor.transcribe.run import transcript_of

        needed = any(
            transcript_of(a).get("status") == "no_access" and transcript_of(a).get("source") == "kontur"
            for a in session.scalars(select(Artifact).where(Artifact.kind == "folder"))
        )
        if not needed:
            return None
        return AccessInfo(self.kind, self.title, "expired", self.method, needed=True,
                          note="Контур не отдал расшифровки: нужен вход")

    async def login(self, session_factory: sessionmaker[Session], settings: Settings) -> None:
        from monitor.transcribe.kontur import login, tolk_recordings

        with session_factory() as session:
            folders = tolk_recordings(session, only_missing=False)
        if not folders:
            raise RuntimeError("записей Толка с расшифровкой нет")
        await login(settings, folders[0].meta_json["transcription_url"], "auto")

    async def keepalive(self, session_factory: sessionmaker[Session], settings: Settings) -> str | None:
        return None


class VkServiceProvider:
    kind = "vk"
    title = "ВКонтакте: сервисный ключ (видео)"
    method = "token"
    sync_job = "sources"

    def inspect(self, session: Session, settings: Settings) -> AccessInfo:
        from monitor.connectors.vk import vk_token

        sources = _active_sources(session, "vk")
        token = vk_token(session, settings, user=False)
        state = "expired" if any(s.last_status == "auth_expired" for s in sources) else "ok" if token else "missing"
        return AccessInfo(
            self.kind,
            self.title,
            state,
            self.method,
            needed=bool(sources),
            note=(
                "Где взять ключ: откройте кабинет приложений ВК → выберите своё приложение (или создайте новое типа Web) → "
                "раздел «Ключи доступа» / «Настройки» → нажмите значок глаза у «Сервисный ключ доступа» и скопируйте его сюда."
            ),
            extra={
                "help_links": [
                    {"label": "Кабинет VK ID (Приложения)", "url": "https://id.vk.com/about/business/go"},
                    {"label": "Мои приложения (dev.vk.com)", "url": "https://dev.vk.com/ru/admin/apps-list"},
                ]
            },
        )

    async def login(self, session_factory: sessionmaker[Session], settings: Settings) -> None:
        raise ValueError("Сервисный ключ ВК задаётся в поле ввода, а не в окне браузера")

    async def keepalive(self, session_factory: sessionmaker[Session], settings: Settings) -> str | None:
        return None


class VkUserProvider:
    kind = "vk_user"
    title = "ВКонтакте: вход (посты со стены)"
    method = "vk_login"
    sync_job = "sources"

    def inspect(self, session: Session, settings: Settings) -> AccessInfo:
        from monitor.connectors.vk_auth import app_settings, token_info

        sources = _active_sources(session, "vk")
        try:
            app = app_settings(session, settings)
        except SecretsError:
            app = {}
        wall_closed = any((s.cursor or {}).get("wall_closed") for s in sources)
        meta = token_info(session, settings) if app.get("app_id") else None
        has_https = bool(settings.public_url and settings.public_url.startswith("https://"))
        redirect_hint = (
            f"{settings.public_url.rstrip('/')}/api/access/vk_user/callback"
            if has_https
            else "https://localhost"
        )
        base_note = (
            f"В настройках приложения ВК добавьте Доверенный Redirect URL {redirect_hint} "
            "и в разделе «Доступы» включите «Стена» и «Видео». "
            "Для открытых групп вход не обязателен — достаточно сервисного ключа выше."
        )
        note = base_note
        if meta is None:
            state = "expired" if app.get("app_id") else "missing"
        elif meta["revoked"] or (meta["expired"] and not meta["has_refresh"]):
            state = "expired"
            if meta.get("last_error"):
                note = f"Вход истёк ({meta['last_error']}). {base_note}"
        else:
            state = "ok"
            if not meta.get("has_wall"):
                note = (
                    f"Внимание: токен выдан без права «Стена» (scope: {meta.get('scope') or 'пусто'}). "
                    "Включите доступ «Стена» и «Видео» в настройках приложения на id.vk.com и войдите заново."
                )
            elif meta.get("last_error"):
                note = f"Последняя попытка продления: {meta['last_error']} (повторим автоматически)."
        return AccessInfo(
            self.kind,
            self.title,
            state,
            self.method,
            needed=wall_closed,
            note=note,
            extra={
                "app_id": app.get("app_id"),
                "has_https_callback": has_https,
                "help_links": [
                    {"label": "Открыть приложение в кабинете ВК", "url": "https://id.vk.com/about/business/go"},
                ],
            },
        )

    async def login(self, session_factory: sessionmaker[Session], settings: Settings) -> None:
        from monitor.connectors.vk_auth import login

        await login(session_factory, settings)
        with session_factory() as session:
            for s in session.scalars(select(Source).where(Source.type == "vk")):
                s.cursor = {k: v for k, v in (s.cursor or {}).items() if k != "wall_closed"}
                if s.last_status == "auth_expired":
                    s.last_status = None
            session.commit()

    async def keepalive(self, session_factory: sessionmaker[Session], settings: Settings) -> str | None:
        from monitor.connectors.vk_auth import keepalive

        return keepalive(session_factory, settings)


class TelegramProvider:
    kind = "telegram"
    title = "Telegram"
    method = "command"
    sync_job = None

    def inspect(self, session: Session, settings: Settings) -> AccessInfo | None:
        sources = _active_sources(session, "telegram")
        if not sources or not settings.tg_api_id:
            return None
        live = settings.tg_session_path.with_suffix(".session").exists()
        expired = any(s.last_status == "auth_expired" for s in sources)
        state = "expired" if expired else "ok" if live else "missing"
        return AccessInfo(self.kind, self.title, state, self.method, needed=True,
                          note="Вход в Telegram только в терминале (код и пароль 2FA): monitor login")

    async def login(self, session_factory: sessionmaker[Session], settings: Settings) -> None:
        raise ValueError("Вход в Telegram выполняется только в терминале: monitor login")

    async def keepalive(self, session_factory: sessionmaker[Session], settings: Settings) -> str | None:
        return None


def ensure_builtins() -> None:
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    _BUILTINS_LOADED = True
    for p in (
        ElearnProvider(),
        LkProvider(),
        KonturProvider(),
        VkServiceProvider(),
        VkUserProvider(),
        TelegramProvider(),
    ):
        PROVIDERS.setdefault(p.kind, p)
