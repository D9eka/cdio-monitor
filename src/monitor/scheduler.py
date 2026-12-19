"""Автообновление: пока работает сайт (monitor web), источники забираются сами.

Задачи — те же, что команды monitor sync / resolve / schedule sync. Каждая выполняется в своём
потоке со своим циклом событий: скачивание видео не тормозит сайт. Задачи не идут одновременно
(общая блокировка): SQLite не любит параллельную запись. Ошибка одной задачи не мешает другим,
а протухший вход виден на сайте через sources.last_status.

Ссылки раскрываются только из свежих сообщений (AUTO_RESOLVE_DAYS): пересланные записи прошлых лет —
это гигабайты видео, которые обычно не нужны. Старое качается командой monitor resolve.

Telegram в автообновление входит, только если настроен живой API (TG_API_ID и файл сессии);
иначе чаты обновляются импортом экспорта вручную.
"""

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from monitor.config import Settings
from monitor.models import Source

log = logging.getLogger(__name__)

LINK_KINDS = ("yadisk", "elearn", "bbb", "tolk", "video", "other")  # video и other: сведения о видео и копии страниц
RARE_HOURS = 6  # расписание и перепроверка Диска меняются редко
VIDEO_COPY_MINUTES = 10  # копии видео, которые попросили на сайте (или LLM): по одному за прогон


@dataclass
class JobState:
    name: str
    title: str
    every_minutes: int
    last_started: datetime | None = None
    last_finished: datetime | None = None
    ok: bool | None = None
    result: str | None = None
    next_run: datetime | None = None
    running: bool = False


Job = Callable[[Settings, sessionmaker[Session]], str]


@dataclass
class AutoSync:
    settings: Settings
    session_factory: sessionmaker[Session]
    jobs: dict[str, tuple[JobState, Job]] = field(default_factory=dict)

    def __post_init__(self):
        self._lock = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._scheduler = BackgroundScheduler(timezone=UTC)
        every = self.settings.auto_sync_minutes
        self.add("sources", "Источники: eLearn, ВК, Telegram (если есть живой API)", every, sync_sources)
        if self.settings.auto_resolve_links:
            days = self.settings.auto_resolve_days
            links_title = "Ссылки из сообщений: Диск, eLearn, записи пар" + (f" (за {days} дней)" if days > 0 else "")
            self.add("links", links_title, every, resolve_new_links)
            self.add("recheck", "Обновления на Яндекс.Диске", RARE_HOURS * 60, recheck_yadisk)
        self.add("texts", "Текст из документов и OCR", every, normalize_texts)
        self.add("schedule", "Расписание из ЛК", RARE_HOURS * 60, sync_lk)
        self.add("video_copies", "Копии видео по просьбе", VIDEO_COPY_MINUTES, save_video_copies, own_lock=True)
        if self.settings.token_keepalive_minutes > 0:
            self.add("keepalive", "Поддержание доступов (токены и сессии)",
                     self.settings.token_keepalive_minutes, keepalive_tokens, own_lock=True)
        from monitor.llm import configured

        if self.settings.auto_llm and configured(self.settings):
            self.add("llm", "Нейронка: новые посты и пары", every, analyze_new, own_lock=True)
        if self.settings.auto_transcribe:
            self.add("transcribe", "Расшифровка новых записей пар", every, transcribe_new, own_lock=True)

    def add(self, name: str, title: str, every_minutes: int, job: Job, own_lock: bool = False) -> None:
        """own_lock — долгая задача (расшифровка) со своей блокировкой: не держит eLearn и ссылки часами."""
        self.jobs[name] = (JobState(name, title, every_minutes), job)
        if own_lock:
            self._locks[name] = threading.Lock()

    def start(self, first_delay: timedelta = timedelta(minutes=1)) -> None:
        first = datetime.now(UTC) + first_delay
        for i, (name, (state, _)) in enumerate(self.jobs.items()):
            # Первый прогон через минуту после старта, задачи друг за другом, а не все разом
            self._scheduler.add_job(self.run, "interval", args=[name], id=name, minutes=state.every_minutes,
                                    next_run_time=first + timedelta(seconds=10 * i), max_instances=1, coalesce=True)
        self._scheduler.start()

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    def run_soon(self, name: str) -> None:
        """Одна задача сейчас в фоне (например, копия видео сразу после нажатия кнопки)."""
        if name in self.jobs:
            threading.Thread(target=self.run, args=[name], daemon=True).start()

    def run_all_now(self) -> None:
        """«Обновить сейчас»: все задачи по очереди в фоне."""
        threading.Thread(target=lambda: [self.run(name) for name in self.jobs], daemon=True).start()

    def run(self, name: str) -> None:
        state, job = self.jobs[name]
        with self._locks.get(name, self._lock):
            state.running, state.last_started = True, datetime.now(UTC)
            try:
                state.result, state.ok = job(self.settings, self.session_factory), True
            except Exception as exc:
                log.warning("Автообновление «%s»: %s", state.title, exc)
                # Понятные сообщения («нет входа», «сессия истекла») — как есть, остальное с типом ошибки
                understood = isinstance(exc, RuntimeError) or type(exc).__name__ == "SessionExpired"
                state.result = str(exc) if understood else f"{type(exc).__name__}: {exc}"
                state.ok = False
            finally:
                state.running, state.last_finished = False, datetime.now(UTC)

    def status(self) -> list[dict]:
        result = []
        for name, (state, _) in self.jobs.items():
            job = self._scheduler.get_job(name) if self._scheduler.running else None
            result.append({"name": name, "title": state.title, "every_minutes": state.every_minutes,
                           "last_started": state.last_started, "last_finished": state.last_finished,
                           "ok": state.ok, "result": state.result, "running": state.running,
                           "next_run": job.next_run_time if job else None})
        return result


# --- задачи: каждая возвращает короткий итог для сайта ---


def source_types(settings: Settings, session_factory: sessionmaker[Session]) -> list[str]:
    """Какие типы источников забирать: те, у кого есть коннектор и есть включённые источники.

    Telegram — только при живом API (TG_API_ID и файл сессии); без него чаты пополняются загрузкой экспорта.
    """
    from monitor.connectors import TYPES
    from monitor.sync import active

    with session_factory() as session:
        present = {s.type for s in session.scalars(select(Source)) if active(s)}
    types = [t for t in TYPES if t in present or t == "elearn"]
    live_tg = settings.tg_api_id and settings.tg_session_path.with_suffix(".session").exists()
    return [t for t in types if t != "telegram" or live_tg]


def sync_sources(settings: Settings, session_factory: sessionmaker[Session]) -> str:
    """Все источники с коннектором по очереди: ошибка одного типа не мешает остальным."""
    parts, errors = [], []
    for source_type in source_types(settings, session_factory):
        try:
            parts.append(f"{source_type}: {_sync_type(source_type, settings, session_factory)}")
        except Exception as exc:
            log.exception("Ошибка обновления %s", source_type)
            errors.append(f"{source_type}: {exc}")
    if errors:
        raise RuntimeError("; ".join(errors + parts))
    return "; ".join(parts)


def sync_elearn(settings: Settings, session_factory: sessionmaker[Session]) -> str:
    return _sync_type("elearn", settings, session_factory)


def _sync_type(source_type: str, settings: Settings, session_factory: sessionmaker[Session]) -> str:
    from monitor.connectors import get_factory
    from monitor.elearn.client import InvalidToken
    from monitor.sources_config import load_sources
    from monitor.sync import sync_type

    cfg = load_sources(settings.sources_file)
    try:
        reports = asyncio.run(sync_type(source_type, cfg, settings, session_factory, get_factory(source_type)))
    except InvalidToken:
        _mark_expired(session_factory, source_type)
        raise RuntimeError("Сессия eLearn истекла. Выполните: monitor elearn login") from None
    items = sum(r.stats.items for r in reports)
    deadlines = sum(r.deadlines.added + r.deadlines.moved for r in reports if r.deadlines)
    files = sum(r.files.downloaded_files for r in reports if r.files)
    problems = [f"{r.name}: {r.error or r.status}" for r in reports if r.status != "ok" or r.error]
    line = f"новых записей {items}, сроков {deadlines}, файлов {files}"
    return line + (f"; проблемы: {'; '.join(problems)}" if problems else "")


def fresh_since(settings: Settings) -> datetime | None:
    """С какой даты сообщения их ссылки раскрываются сами. Старое (записи прошлых лет) — вручную."""
    days = settings.auto_resolve_days
    return datetime.now(UTC) - timedelta(days=days) if days > 0 else None


def resolve_new_links(settings: Settings, session_factory: sessionmaker[Session], kinds=LINK_KINDS) -> str:
    from monitor.resolvers import resolve_links

    parts = []
    for kind in kinds:
        report = asyncio.run(resolve_links(kind, session_factory, settings, since=fresh_since(settings)))
        if report.links:
            parts.append(f"{kind}: " + ", ".join(f"{k} {v}" for k, v in report.links.items()))
    return "; ".join(parts) or "новых ссылок нет"


def recheck_yadisk(settings: Settings, session_factory: sessionmaker[Session]) -> str:
    from monitor.resolvers import resolve_links

    report = asyncio.run(resolve_links("yadisk", session_factory, settings, recheck=True, since=fresh_since(settings)))
    changes = sum(report.stats.events.values())
    return f"ссылок {sum(report.links.values())}, изменений в файлах {changes}"


NORMALIZE_BUDGET_S = 600  # за прогон: OCR долгий, остальное доделается в следующий раз


def normalize_texts(settings: Settings, session_factory: sessionmaker[Session]) -> str:
    from monitor.normalize.run import normalize_pending

    stats = normalize_pending(session_factory, settings, time_budget=NORMALIZE_BUDGET_S)
    done = sum(stats.statuses.values())
    line = f"разобрано документов {done}, с текстом {stats.statuses['ok']}, сообщений {stats.items}"
    return line + ("; остальное в следующий раз" if stats.stopped_early else "")


def analyze_new(settings: Settings, session_factory: sessionmaker[Session]) -> str:
    """Новые и изменённые посты за AUTO_RESOLVE_DAYS и новые расшифровки. Старое — monitor llm posts."""
    from monitor.processing.run import analyze_posts, analyze_transcripts

    days = settings.auto_resolve_days
    since = datetime.now(UTC) - timedelta(days=days) if days > 0 else None
    posts = asyncio.run(analyze_posts(session_factory, settings, limit=200, since=since))
    pairs = asyncio.run(analyze_transcripts(session_factory, settings, limit=5))
    line = f"постов {posts.done}, пар {pairs.done}, задач {posts.tasks + pairs.tasks}"
    if posts.queued:
        line += f", видео в очередь {posts.queued}"
    return line + (f"; ошибок {posts.failed + pairs.failed}" if posts.failed or pairs.failed else "")


def sync_lk(settings: Settings, session_factory: sessionmaker[Session]) -> str:
    from monitor.connectors.lk_schedule import sync_from_lk
    from monitor.sources_config import ensure_owner

    with session_factory() as session:
        user = ensure_owner(session, settings.owner_tg_id)
        stats = asyncio.run(sync_from_lk(session, settings, user))
        session.commit()
    return f"новых пар {stats.added}, изменено {stats.updated}, исчезло {stats.removed}"


def _mark_expired(session_factory: sessionmaker[Session], source_type: str) -> None:
    with session_factory() as session:
        for s in session.scalars(select(Source).where(Source.type == source_type)):
            s.last_status = "auth_expired"
        session.commit()


def transcribe_new(settings: Settings, session_factory: sessionmaker[Session]) -> str:
    """Одна новая запись за прогон (за AUTO_RESOLVE_DAYS), видеокарта остальное время свободна."""
    from monitor.transcribe.engine import find_whisper
    from monitor.transcribe.queue import GPU_LOCK
    from monitor.transcribe.run import transcribe_pending

    engine = find_whisper(settings)
    if engine is None:
        raise RuntimeError("whisper.cpp не собран или нет модели: см. docs/ACCESS.md")
    if not GPU_LOCK.acquire(blocking=False):
        return "видеокарта занята ручной расшифровкой"
    try:
        stats = transcribe_pending(session_factory, settings.blobs_dir, engine, limit=1, since=fresh_since(settings))
    finally:
        GPU_LOCK.release()
    return ", ".join(f"{k} {v}" for k, v in stats.statuses.items()) or "новых записей нет"


def save_video_copies(settings: Settings, session_factory: sessionmaker[Session]) -> str:
    """Одно видео из очереди «Сохранить копию» за прогон: видеозагрузки долгие, остальное не ждёт."""
    from monitor.resolvers.video import save_queued

    counts = save_queued(session_factory, settings, limit=1)
    return ", ".join(f"{k} {v}" for k, v in counts.items()) or "очередь пуста"


def keepalive_tokens(settings: Settings, session_factory: sessionmaker[Session]) -> str:
    """Универсальное превентивное продление токенов и сессий всех зарегистрированных провайдеров."""
    from monitor.sessions import list_providers

    async def run() -> list[str]:
        parts: list[str] = []
        for provider in list_providers():
            try:
                res = await provider.keepalive(session_factory, settings)
                if res:
                    parts.append(f"{provider.kind}: {res}")
            except Exception as exc:
                log.warning("Keepalive %s: %s", provider.kind, exc)
                parts.append(f"{provider.kind}: ошибка ({exc})")
        return parts

    parts = asyncio.run(run())
    return "; ".join(parts) or "продлевать нечего"
