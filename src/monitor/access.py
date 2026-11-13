"""Доступы к источникам: что истекло и вход прямо с сайта.

Сайт открыт только на этом компьютере, поэтому вход идёт так же, как из командной строки: окно браузера
открывается здесь, пользователь входит, окно закрывается, токен или куки сохраняются зашифрованными.
Ключ ВК вводится в поле на сайте. Telegram сайт не логинит: код из SMS и пароль 2FA — только в терминале.
"""

import asyncio
import logging
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from monitor.config import Settings
from monitor.models import Source
from monitor.secrets import SecretsError, check_key, get_secret, put_secret
from monitor.sources_config import ensure_owner

log = logging.getLogger(__name__)


@dataclass
class LoginState:
    status: str = "idle"  # idle / running / done / failed
    error: str | None = None
    started_at: datetime | None = None


@dataclass
class Logins:
    """Входы, запущенные с сайта: по одному на доступ, статус опрашивает страница."""

    states: dict[str, LoginState] = field(default_factory=dict)

    def state(self, kind: str) -> LoginState:
        return self.states.setdefault(kind, LoginState())


LOGINS = Logins()

TITLES = {"elearn": "eLearn", "lk": "ЛК УрФУ (расписание)", "kontur": "Контур.Толк (расшифровки)",
          "vk": "ВКонтакте: сервисный ключ (видео)", "vk_user": "ВКонтакте: вход (посты со стены)", "telegram": "Telegram"}


def _sources(session: Session, type_: str) -> list[Source]:
    from monitor.sync import active

    return [s for s in session.scalars(select(Source).where(Source.type == type_)) if active(s)]


def _secret(session: Session, settings: Settings, kind: str, name: str) -> bool:
    try:
        return bool(get_secret(session, settings, ensure_owner(session, settings.owner_tg_id).id, kind, name))
    except SecretsError:
        return False


def status(session: Session, settings: Settings) -> list[dict]:
    """Доступы, которые нужны источникам: ok / expired (вход истёк) / missing (не задан)."""
    from monitor.connectors.elearn import TOKEN_KIND
    from monitor.connectors.vk import TOKEN_KIND as VK_KIND, TOKEN_NAME as VK_NAME
    from monitor.lk.client import COOKIES_KIND, LK_URL

    out = []

    def add(kind: str, state: str, method: str, note: str | None = None, needed: bool = True):
        # needed=False: доступ можно задать заранее, но без источников его отсутствие ничему не мешает
        login = LOGINS.state(kind)
        out.append({"kind": kind, "title": TITLES[kind], "state": state, "method": method, "note": note,
                    "needed": needed, "login": {"status": login.status, "error": login.error}})

    elearn = _sources(session, "elearn")
    has_token = _secret(session, settings, TOKEN_KIND, settings.elearn_url)
    add("elearn", "expired" if any(s.last_status == "auth_expired" for s in elearn) else "ok" if has_token else "missing",
        "browser")

    lk = session.scalars(select(Source).where(Source.type == "lk")).all()
    has_lk = _secret(session, settings, COOKIES_KIND, LK_URL)
    if lk or has_lk:
        add("lk", "expired" if any(s.last_status == "auth_expired" for s in lk) else "ok" if has_lk else "missing", "browser")

    if _kontur_needed(session):
        add("kontur", "expired", "browser", "Контур не отдал расшифровки: нужен вход")

    # Ключ ВК виден всегда: без него группу не добавить
    from monitor.connectors.vk import vk_token

    vk = _sources(session, "vk")
    token = vk_token(session, settings, user=False)
    add("vk", "expired" if any(s.last_status == "auth_expired" for s in vk) else "ok" if token else "missing", "token",
        "Сервисный ключ: id.vk.com → «Мои приложения» → создать (Web) → «Сервисный ключ доступа»", needed=bool(vk))
    from monitor.connectors.vk_auth import app_settings, user_token

    try:
        app = app_settings(session, settings)
    except SecretsError:
        app = {}
    wall_closed = any((s.cursor or {}).get("wall_closed") for s in vk)
    signed_in = bool(user_token(session, settings)) if app.get("app_id") else False
    add("vk_user", "ok" if signed_in else "expired" if app.get("app_id") else "missing", "vk_login",
        "ВК отдаёт стену групп только после входа. Нужен ID приложения со страницы приложения ВК; "
        "в приложении в «Доступах» включите «Стена» и «Видео», доверенный адрес — http://localhost",
        needed=wall_closed)
    out[-1]["app_id"] = app.get("app_id")

    tg = _sources(session, "telegram")
    if tg and settings.tg_api_id:
        live = settings.tg_session_path.with_suffix(".session").exists()
        expired = any(s.last_status == "auth_expired" for s in tg)
        add("telegram", "expired" if expired else "ok" if live else "missing", "command",
            "Вход в Telegram только в терминале (код и пароль 2FA): monitor login")
    return out


def _kontur_needed(session: Session) -> bool:
    from monitor.models import Artifact
    from monitor.transcribe.run import transcript_of

    return any(transcript_of(a).get("status") == "no_access" and transcript_of(a).get("source") == "kontur"
               for a in session.scalars(select(Artifact).where(Artifact.kind == "folder")))


def problems(session: Session, settings: Settings) -> list[dict]:
    return [a for a in status(session, settings) if a["state"] != "ok" and a["needed"]]


def save_vk_token(session: Session, settings: Settings, token: str) -> None:
    from monitor.connectors.vk import TOKEN_KIND, TOKEN_NAME

    from monitor.connectors.vk import check_token

    check_key(settings)
    problem = check_token(token)
    if problem:
        raise ValueError(problem)
    put_secret(session, settings, ensure_owner(session, settings.owner_tg_id).id, TOKEN_KIND, TOKEN_NAME, token.strip())
    _clear_expired(session, "vk")


def _clear_expired(session: Session, type_: str) -> None:
    for s in session.scalars(select(Source).where(Source.type == type_, Source.last_status == "auth_expired")):
        s.last_status = None


def start_login(kind: str, settings: Settings, factory: sessionmaker[Session], on_done=None) -> LoginState:
    """Вход в окне браузера в фоне. Повторное нажатие, пока окно открыто, ничего не запускает."""
    state = LOGINS.state(kind)
    if state.status == "running":
        return state
    check_key(settings)  # без ключа шифрования сохранить вход некуда: сразу понятная ошибка
    state.status, state.error, state.started_at = "running", None, datetime.now(UTC)

    def run():
        try:
            asyncio.run(_login(kind, settings, factory))
            state.status = "done"
            if on_done:
                on_done(kind)
        except Exception as exc:
            log.exception("Вход %s не выполнен", kind)
            state.status, state.error = "failed", str(exc)[:300]

    threading.Thread(target=run, daemon=True).start()
    return state


async def _login(kind: str, settings: Settings, factory: sessionmaker[Session]) -> None:
    if kind == "elearn":
        import httpx

        from monitor.connectors.elearn import TOKEN_KIND
        from monitor.elearn import auth
        from monitor.elearn.client import ElearnClient

        base = settings.elearn_url.rstrip("/")
        token = await auth.login_browser(base)
        async with httpx.AsyncClient(timeout=60) as http:
            await ElearnClient(http, base, token).call("core_webservice_get_site_info")
        with factory() as session:
            put_secret(session, settings, ensure_owner(session, settings.owner_tg_id).id, TOKEN_KIND, settings.elearn_url, token)
            _clear_expired(session, "elearn")
            session.commit()
    elif kind == "lk":
        from monitor.lk.client import COOKIES_KIND, LK_URL, login_browser

        cookies = await login_browser("auto")
        with factory() as session:
            put_secret(session, settings, ensure_owner(session, settings.owner_tg_id).id, COOKIES_KIND, LK_URL, cookies)
            _clear_expired(session, "lk")
            session.commit()
    elif kind == "vk_user":
        from monitor.connectors.vk_auth import login

        await login(factory, settings)
        with factory() as session:
            for s in session.scalars(select(Source).where(Source.type == "vk")):
                s.cursor = {k: v for k, v in (s.cursor or {}).items() if k != "wall_closed"}
            session.commit()
    elif kind == "kontur":
        from monitor.transcribe.kontur import login, tolk_recordings

        with factory() as session:
            folders = tolk_recordings(session, only_missing=False)
        if not folders:
            raise RuntimeError("записей Толка с расшифровкой нет")
        await login(settings, folders[0].meta_json["transcription_url"], "auto")
    else:
        raise ValueError(f"С сайта не войти: {kind}")
