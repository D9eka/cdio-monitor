"""Командная строка: `monitor ...`."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import typer

from monitor.config import get_settings
from monitor.secrets import SecretsError

app = typer.Typer(help="Монитор — сбор учебных артефактов", no_args_is_help=True)


def _fail(message: str) -> None:
    typer.secho(message, fg=typer.colors.RED, err=True)
    raise typer.Exit(1)


@app.command()
def login() -> None:
    """Войти в Telegram: спросит телефон, код и пароль 2FA. Сессия сохранится в data/."""
    from monitor.connectors.telegram import make_client

    async def run() -> None:
        client = make_client(get_settings())
        await client.start()
        me = await client.get_me()
        typer.echo(f"Вход выполнен: {me.first_name or ''} (@{me.username or '—'}), id {me.id}")
        await client.disconnect()

    try:
        asyncio.run(run())
    except RuntimeError as exc:
        _fail(str(exc))


@app.command("list-chats")
def list_chats(limit: int = typer.Option(200, help="Сколько диалогов показать")) -> None:
    """Показать мои чаты с id, чтобы вписать нужные в sources.yaml."""
    from monitor.connectors.telegram import make_client

    async def run() -> None:
        client = make_client(get_settings())
        await client.connect()
        try:
            if not await client.is_user_authorized():
                _fail("Нет активной сессии. Сначала выполните: monitor login")
            typer.echo(f"{'chat_id':>16}  {'тип':<8}  название")
            async for d in client.iter_dialogs(limit=limit):
                kind = "канал" if d.is_channel and not d.is_group else "группа" if d.is_group else "личка"
                typer.echo(f"{d.id:>16}  {kind:<8}  {d.name}")
        finally:
            await client.disconnect()

    try:
        asyncio.run(run())
    except RuntimeError as exc:
        _fail(str(exc))


@app.command()
def sync(source_type: str = typer.Argument(..., metavar="TYPE", help="Тип источника, например telegram")) -> None:
    """Забрать новое из всех источников указанного типа из sources.yaml."""
    from monitor.connectors import get_factory
    from monitor.db import make_session_factory, upgrade_db
    from monitor.sources_config import load_sources
    from monitor.sync import sync_type

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    try:
        factory = get_factory(source_type)
        cfg = load_sources(settings.sources_file)
    except (KeyError, FileNotFoundError) as exc:
        _fail(str(exc.args[0]) if exc.args else str(exc))
    upgrade_db(settings.database_url)

    try:
        reports = asyncio.run(sync_type(source_type, cfg, settings, make_session_factory(), factory))
    except (RuntimeError, SecretsError) as exc:
        _fail(str(exc))

    if not reports:
        typer.echo(f"Источников типа {source_type} для синхронизации нет")
        return
    relogin = "monitor elearn login" if source_type == "elearn" else "monitor login"
    for r in reports:
        line = f"{r.name}: {r.status}"
        if r.status == "ok":
            line += f", новых записей {r.stats.items}, ссылок {r.stats.links}, вложений {r.stats.attachments}"
            if r.deadlines is not None and (r.deadlines.added or r.deadlines.moved or r.deadlines.removed):
                d = r.deadlines
                line += f"; сроки: новых {d.added}, перенесено {d.moved}, исчезло {d.removed}"
            if r.files is not None:
                changes = sum(r.files.events.values())
                line += f"; файлы: изменений {changes}, скачано {r.files.downloaded_files}"
        elif r.status == "auth_expired":
            line += f". Выполните {relogin}"
        if r.error:
            line += f". {r.error}"
        typer.secho(line, fg=None if r.status == "ok" and not r.error else typer.colors.YELLOW)


import_app = typer.Typer(help="Импорт данных из файлов, когда API недоступен", no_args_is_help=True)
app.add_typer(import_app, name="import")


@import_app.command("telegram-export")
def import_telegram_export(
    path: Path = typer.Argument(..., help="result.json из экспорта Telegram Desktop или папка с ним"),
    source: str | None = typer.Option(None, help="Имя источника в sources.yaml, если не находится по id чата"),
) -> None:
    """Загрузить экспорт чата из Telegram Desktop (формат JSON) в его источник."""
    from monitor.connectors.telegram_export import api_chat_id, import_export, load_export, load_export_files
    from monitor.db import make_session_factory, upgrade_db
    from monitor.sources_config import load_sources

    settings = get_settings()
    try:
        cfg = load_sources(settings.sources_file)
        chat = load_export(path)
    except (FileNotFoundError, ValueError) as exc:
        _fail(str(exc))
    upgrade_db(settings.database_url)

    with make_session_factory()() as session:
        try:
            src, stats = import_export(session, cfg, chat, source, settings.owner_tg_id)
        except LookupError:
            _fail(
                f"Чат «{chat.name}» не найден в {settings.sources_file}. Добавьте его:\n\n"
                f"  - type: telegram\n"
                f"    name: \"{chat.name}\"\n"
                f"    chat_id: {api_chat_id(chat.id, chat.type)}\n"
                f"    courses: []\n"
            )
        files = asyncio.run(load_export_files(session, settings, src, chat.root))
        session.commit()
    typer.echo(
        f"{src.name}: в экспорте {len(chat.items)} сообщений; новых {stats.items}, "
        f"ссылок {stats.links}, вложений {stats.attachments}"
    )
    if files.statuses:
        names = {"stored": "сохранено", "too_large": "слишком большие", "failed": "ошибка"}
        typer.echo("Файлы из папки экспорта: " + ", ".join(f"{names.get(k, k)} {v}" for k, v in files.statuses.items()))

    src_cfg = next(s for s in cfg.sources if s.type == "telegram" and s.name == src.name)
    if chat.topics and not src_cfg.topics:
        from monitor.sources_config import guess_course

        typer.echo(f"\nВ чате есть темы. Добавьте источнику «{src.name}» в {settings.sources_file}:\n")
        typer.echo("    topics:")
        for topic_id, title in chat.topics.items():
            course = guess_course(title, cfg.courses)
            line = f"      {topic_id}: {course.key}" if course else f"      # {topic_id}: ?"
            typer.echo(f"{line:<24}  # {title}")


@app.command()
def resolve(
    kind: str = typer.Argument(..., metavar="KIND", help="Тип ссылок, например yadisk"),
    recheck: bool = typer.Option(False, "--recheck", help="Перепроверить уже раскрытые ссылки на обновления"),
    days: int = typer.Option(0, "--days", help="Только ссылки из сообщений за столько дней; 0 — все"),
    save: bool = typer.Option(False, "--save", help="Для video: ещё и скачать копии видео, которые попросили на сайте"),
) -> None:
    """Раскрыть ссылки из сообщений: скачать файлы, распаковать архивы, найти обновления.

    Типы: yadisk, elearn, bbb, tolk, video (сведения и субтитры), other (копии страниц и форм).
    """
    from monitor.db import make_session_factory, upgrade_db
    from monitor.resolvers import resolve_links

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    upgrade_db(settings.database_url)
    try:
        since = datetime.now(UTC) - timedelta(days=days) if days > 0 else None
        report = asyncio.run(resolve_links(kind, make_session_factory(), settings, recheck=recheck, since=since))
    except KeyError as exc:
        _fail(str(exc.args[0]))

    if save and kind == "video":
        from monitor.resolvers.video import save_queued

        counts = save_queued(make_session_factory(), settings)
        typer.echo("Копии видео: " + (", ".join(f"{k} {v}" for k, v in counts.items()) or "очередь пуста"))
    if not report.links:
        typer.echo(f"Ссылок типа {kind} для обработки нет")
        return
    names = {"resolved": "раскрыто", "no_access": "нет доступа", "failed": "ошибка", "skipped": "нечего копировать"}
    typer.echo("Ссылки: " + ", ".join(f"{names.get(k, k)} {v}" for k, v in report.links.items()))
    events = {"added": "новых", "updated": "обновлено", "renamed": "переименовано",
              "removed": "удалено", "restored": "вернулось"}
    if report.stats.events:
        typer.echo("Документы: " + ", ".join(f"{events.get(k, k)} {v}" for k, v in report.stats.events.items()))
    else:
        typer.echo("Документы: изменений нет")
    typer.echo(
        f"Скачано файлов: {report.stats.downloaded_files} ({report.stats.downloaded_bytes / 1024 / 1024:.1f} МБ)"
    )
    problems = {k: v for k, v in report.stats.statuses.items() if k != "stored"}
    if problems:
        typer.secho(f"Не скачано или не распаковано: {problems}", fg=typer.colors.YELLOW)
    for err in report.errors:
        typer.secho(err, fg=typer.colors.YELLOW)


secret_app = typer.Typer(help="Ключ шифрования секретов", no_args_is_help=True)
app.add_typer(secret_app, name="secret")


@secret_app.command("init")
def secret_init() -> None:
    """Создать SECRET_KEY в .env, если его ещё нет."""
    from monitor.secrets import init_key

    if init_key(Path(".env")):
        typer.echo("SECRET_KEY создан в .env. Храните .env вместе с БД: без ключа сохранённые токены не прочитать.")
    else:
        typer.echo("SECRET_KEY уже есть в .env, ничего не меняю.")


elearn_app = typer.Typer(help="eLearn УрФУ (Moodle)", no_args_is_help=True)
app.add_typer(elearn_app, name="elearn")


@elearn_app.command("login")
def elearn_login(
    manual: bool = typer.Option(False, "--manual", help="Без окна браузера: вставить адрес moodlemobile:// вручную"),
    password: bool = typer.Option(False, "--password", help="Запасной вход логином и паролем (пароль не сохраняется)"),
    browser: str = typer.Option("auto", "--browser", help="auto, chrome или msedge"),
) -> None:
    """Войти в eLearn через SSO УрФУ. Сохраняется только токен, зашифрованным."""
    import httpx

    from monitor.connectors.elearn import TOKEN_KIND
    from monitor.db import make_session_factory, upgrade_db
    from monitor.elearn import auth
    from monitor.elearn.client import ElearnClient, ElearnError
    from monitor.secrets import check_key, put_secret
    from monitor.sources_config import ensure_owner

    settings = get_settings()
    try:
        check_key(settings)  # без ключа шифрования токен некуда сохранить: проверяем до входа
    except SecretsError as exc:
        _fail(str(exc))
    base = settings.elearn_url.rstrip("/")

    async def get_token() -> str:
        if password:
            username = typer.prompt("Логин eLearn")
            secret = typer.prompt("Пароль (не сохраняется)", hide_input=True)
            async with httpx.AsyncClient(timeout=60) as http:
                return await auth.login_password(http, base, username, secret)
        if manual:
            passport = auth.make_passport()
            typer.echo("Откройте ссылку в браузере и войдите через SSO УрФУ:\n")
            typer.echo(auth.launch_url(base, passport))
            typer.echo("\nПосле входа браузер не сможет открыть адрес moodlemobile://token=...")
            typer.echo("Скопируйте его из консоли (F12 → Console) и вставьте сюда.")
            text = typer.prompt("Адрес moodlemobile://", hide_input=True)
            return auth.parse_token_url(text, base, passport)
        typer.echo("Открываю окно входа. Войдите через SSO УрФУ, окно закроется само.")
        return await auth.login_browser(base, channel=browser)

    async def check(token: str) -> dict:
        async with httpx.AsyncClient(timeout=60) as http:
            return await ElearnClient(http, base, token).call("core_webservice_get_site_info")

    try:
        token = asyncio.run(get_token())
        info = asyncio.run(check(token))
    except (auth.AuthError, ElearnError) as exc:
        _fail(f"Вход не выполнен: {exc}")

    upgrade_db(settings.database_url)
    with make_session_factory()() as session:
        user = ensure_owner(session, settings.owner_tg_id)
        put_secret(session, settings, user.id, TOKEN_KIND, settings.elearn_url, token)
        session.commit()
    typer.echo(f"Вход выполнен: {info.get('fullname')}. Токен сохранён в БД зашифрованным, пароль нигде не хранится.")


@elearn_app.command("logout")
def elearn_logout() -> None:
    """Удалить сохранённый токен eLearn (на стороне УрФУ его отзывают в профиле: «Ключи безопасности»)."""
    from monitor.connectors.elearn import TOKEN_KIND
    from monitor.db import make_session_factory, upgrade_db
    from monitor.secrets import delete_secret
    from monitor.sources_config import ensure_owner

    settings = get_settings()
    upgrade_db(settings.database_url)
    with make_session_factory()() as session:
        user = ensure_owner(session, settings.owner_tg_id)
        removed = delete_secret(session, user.id, TOKEN_KIND, settings.elearn_url)
        session.commit()
    typer.echo("Токен удалён." if removed else "Сохранённого токена не было.")


@elearn_app.command("courses")
def elearn_courses() -> None:
    """Показать, как курсы eLearn сопоставились с курсами из sources.yaml. Ничего не меняет."""
    from monitor.connectors.elearn import ElearnSession, open_client
    from monitor.db import make_session_factory, upgrade_db
    from monitor.sources_config import apply_sources, load_sources

    settings = get_settings()
    try:
        cfg = load_sources(settings.sources_file)
    except FileNotFoundError as exc:
        _fail(str(exc))
    upgrade_db(settings.database_url)

    async def run(session):
        async with open_client(settings, session) as (client, user):
            return await ElearnSession(client, user).matches(session, cfg)

    how_text = {"elearn_id": "по elearn_id", "guess": "угадан", "created": "новый курс"}
    with make_session_factory()() as session:
        apply_sources(session, cfg, settings.owner_tg_id)
        try:
            matches = asyncio.run(run(session))
        except (RuntimeError, SecretsError) as exc:
            _fail(str(exc))
        for m in sorted(matches, key=lambda m: (not m.current, m.ecourse.fullname)):
            status = "синхронизируется" if m.course.status == "active" else m.course.status
            start = m.ecourse.startdate.strftime("%m.%Y") if m.ecourse.startdate else "?"
            typer.echo(f"{m.ecourse.id:>7}  {start}  {m.ecourse.fullname[:60]:<60}  → {m.course.key} ({how_text[m.how]}, {status})")
        session.rollback()  # только показать
    typer.echo("\nПоправить: в sources.yaml у курса указать elearn_id: <id>; не забирать курс: status: ignore.")


lk_app = typer.Typer(help="Личный кабинет студента УрФУ", no_args_is_help=True)
app.add_typer(lk_app, name="lk")


@lk_app.command("login")
def lk_login(browser: str = typer.Option("auto", "--browser", help="auto, chrome или msedge")) -> None:
    """Войти в ЛК через SSO УрФУ в окне браузера. Сохраняются только куки ЛК, зашифрованными."""
    from monitor.browser_login import LoginError
    from monitor.db import make_session_factory, upgrade_db
    from monitor.lk.client import COOKIES_KIND, LK_URL, login_browser
    from monitor.secrets import check_key, put_secret
    from monitor.sources_config import ensure_owner

    settings = get_settings()
    try:
        check_key(settings)
    except SecretsError as exc:
        _fail(str(exc))
    typer.echo("Открываю окно входа в ЛК. Войдите через SSO УрФУ (поставьте «Запомнить меня» для автопродления), окно закроется само.")
    try:
        cookies = asyncio.run(login_browser(browser, settings=settings))
    except LoginError as exc:
        _fail(f"Вход не выполнен: {exc}")
    upgrade_db(settings.database_url)
    with make_session_factory()() as session:
        user = ensure_owner(session, settings.owner_tg_id)
        put_secret(session, settings, user.id, COOKIES_KIND, LK_URL, cookies)
        session.commit()
    typer.echo("Вход в ЛК выполнен. Сессия сохранена в БД зашифрованной, пароль нигде не хранится.")


@lk_app.command("logout")
def lk_logout() -> None:
    """Удалить сохранённую сессию ЛК."""
    from monitor.db import make_session_factory, upgrade_db
    from monitor.lk.client import COOKIES_KIND, LK_URL
    from monitor.secrets import delete_secret
    from monitor.sources_config import ensure_owner

    settings = get_settings()
    upgrade_db(settings.database_url)
    with make_session_factory()() as session:
        removed = delete_secret(session, ensure_owner(session, settings.owner_tg_id).id, COOKIES_KIND, LK_URL)
        session.commit()
    typer.echo("Сессия ЛК удалена." if removed else "Сохранённой сессии не было.")


schedule_app = typer.Typer(help="Расписание пар: из ЛК и ручные правки", no_args_is_help=True)
app.add_typer(schedule_app, name="schedule")


def _local_dt(text: str):
    from datetime import datetime

    from monitor.schedule import LOCAL_TZ

    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=LOCAL_TZ)
    except ValueError:
        _fail(f"Время в формате «2026-11-10 10:15», а не «{text}»")


def _schedule_session():
    from monitor.db import make_session_factory, upgrade_db
    from monitor.sources_config import ensure_owner

    settings = get_settings()
    upgrade_db(settings.database_url)
    session = make_session_factory()()
    return settings, session, ensure_owner(session, settings.owner_tg_id)


@schedule_app.command("sync")
def schedule_sync(
    weeks: int = typer.Option(4, help="Сколько недель вперёд забирать"),
    back: int = typer.Option(1, help="И сколько назад: 16 — весь семестр, чтобы к прошедшим парам привязались записи"),
) -> None:
    """Забрать расписание из ЛК. Ручные правки не затираются."""
    from monitor.connectors.lk_schedule import sync_from_lk
    from monitor.lk.client import SessionExpired

    settings, session, user = _schedule_session()
    with session:
        try:
            stats = asyncio.run(sync_from_lk(session, settings, user, weeks, weeks_back=back))
        except (SecretsError, RuntimeError, SessionExpired) as exc:
            _fail(str(exc))
        session.commit()
    typer.echo(f"Расписание: новых пар {stats.added}, изменено {stats.updated}, исчезло из ЛК {stats.removed}")
    if stats.conflicts:
        typer.secho(f"Конфликтов с вашими правками: {stats.conflicts}. Смотрите: monitor schedule show", fg=typer.colors.YELLOW)


@schedule_app.command("show")
def schedule_show(days: int = typer.Option(14, help="На сколько дней вперёд"), back: int = typer.Option(0, help="И сколько дней назад")) -> None:
    """Итоговое расписание: ЛК + ваши правки."""
    from datetime import UTC, datetime, timedelta

    from monitor.models import Course
    from monitor.schedule import LOCAL_TZ, effective

    settings, session, user = _schedule_session()
    with session:
        now = datetime.now(UTC)
        rows = effective(session, user, now - timedelta(days=back), now + timedelta(days=days))
        marks = {"ok": "", "cancelled": " [ОТМЕНЕНА]", "removed": " [нет в ЛК]", "conflict": " [КОНФЛИКТ]"}
        day = None
        for r in rows:
            start = r["starts_at"].replace(tzinfo=r["starts_at"].tzinfo or UTC).astimezone(LOCAL_TZ)
            end = r["ends_at"].replace(tzinfo=r["ends_at"].tzinfo or UTC).astimezone(LOCAL_TZ) if r["ends_at"] else None
            if start.date() != day:
                day = start.date()
                typer.echo(f"\n{day:%d.%m.%Y, %a}")
            course = session.get(Course, r["course_id"]).short_name if r["course_id"] else None
            edited = " (правка)" if r["overrides"] else ""
            typer.echo(
                f"  #{r['id']:<5} {start:%H:%M}-{end:%H:%M} {r['title']}"
                f"{f' [{course}]' if course else ''} · {r['location'] or '-'} · {r['teacher'] or '-'}"
                f"{' (вручную)' if r['manual'] else ''}{edited}{marks[r['status']]}"
            )
        if not rows:
            typer.echo("Пар нет. Забрать из ЛК: monitor schedule sync")


@schedule_app.command("cancel")
def schedule_cancel(event_id: int, note: str = typer.Option(None, help="Почему")) -> None:
    """Отметить пару отменённой (в ЛК она останется, но у вас — отменена)."""
    from monitor.models import Event
    from monitor.schedule import add_override

    _, session, user = _schedule_session()
    with session:
        event = session.get(Event, event_id)
        if event is None or event.user_id != user.id:
            _fail(f"Пары #{event_id} нет")
        add_override(session, event, "cancel", note=note)
        session.commit()
    typer.echo(f"Пара #{event_id} отменена. Вернуть: monitor schedule undo {event_id}")


@schedule_app.command("move")
def schedule_move(
    event_id: int,
    start: str = typer.Option(None, help="Новое начало: «2026-11-10 10:15»"),
    end: str = typer.Option(None, help="Новый конец"),
    place: str = typer.Option(None, help="Новое место"),
    teacher: str = typer.Option(None, help="Другой преподаватель"),
    note: str = typer.Option(None, help="Почему"),
) -> None:
    """Перенести пару или поменять место и преподавателя."""
    from monitor.models import Event
    from monitor.schedule import add_override

    _, session, user = _schedule_session()
    with session:
        event = session.get(Event, event_id)
        if event is None or event.user_id != user.id:
            _fail(f"Пары #{event_id} нет")
        fields = {}
        if start:
            fields["starts_at"] = _local_dt(start)
            # Без явного конца пара сохраняет длительность
            if not end and event.ends_at:
                fields["ends_at"] = fields["starts_at"] + (event.ends_at - event.starts_at)
        if end:
            fields["ends_at"] = _local_dt(end)
        if place:
            fields["location"] = place
        if teacher:
            fields["teacher"] = teacher
        if not fields:
            _fail("Укажите, что меняем: --start, --end, --place или --teacher")
        add_override(session, event, "edit", fields, note)
        session.commit()
    typer.echo(f"Пара #{event_id} изменена. Отменить правку: monitor schedule undo {event_id}")


@schedule_app.command("add")
def schedule_add(
    title: str,
    start: str = typer.Option(..., help="Начало: «2026-11-10 10:15»"),
    end: str = typer.Option(..., help="Конец"),
    place: str = typer.Option(None),
    teacher: str = typer.Option(None),
    course: str = typer.Option(None, help="Ключ курса из sources.yaml"),
) -> None:
    """Добавить пару, которой нет в ЛК."""
    from sqlalchemy import select

    from monitor.models import Course, Event

    _, session, user = _schedule_session()
    with session:
        course_id = session.scalar(select(Course.id).where(Course.key == course)) if course else None
        event = Event(user_id=user.id, kind="class", title=title, starts_at=_local_dt(start), ends_at=_local_dt(end),
                      location=place, teacher=teacher, course_id=course_id, meta_json={})
        session.add(event)
        session.commit()
        typer.echo(f"Добавлена пара #{event.id}")


@schedule_app.command("undo")
def schedule_undo(event_id: int) -> None:
    """Снять ваши правки с пары (для добавленной вручную — удалить её)."""
    from sqlalchemy import select

    from monitor.models import Event, EventOverride

    _, session, user = _schedule_session()
    with session:
        event = session.get(Event, event_id)
        if event is None or event.user_id != user.id:
            _fail(f"Пары #{event_id} нет")
        if event.source_id is None:
            session.delete(event)
            typer.echo(f"Пара #{event_id}, добавленная вручную, удалена")
        else:
            overrides = list(session.scalars(select(EventOverride).where(
                EventOverride.event_id == event_id, EventOverride.status.in_(("active", "conflict")))))
            for o in overrides:
                o.status = "undone"
            typer.echo(f"Снято правок: {len(overrides)}")
        session.commit()


@app.command()
def normalize(
    limit: int = typer.Option(0, help="Сколько документов разобрать за раз; 0 — все"),
    no_ocr: bool = typer.Option(False, "--no-ocr", help="Без распознавания картинок и сканов"),
) -> None:
    """Достать текст из документов (PDF, DOCX, PPTX, XLSX, HTML, картинки через OCR) для чтения и поиска."""
    import time

    from monitor.db import make_session_factory, upgrade_db
    from monitor.normalize.run import normalize_pending
    from monitor.ocr import find_ocr

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    upgrade_db(settings.database_url)
    ocr = None if no_ocr else find_ocr(settings)
    if ocr is None and not no_ocr:
        typer.secho("Tesseract не найден: картинки и сканы подождут (статус «нужен OCR»)", fg=typer.colors.YELLOW)

    def progress(i: int, total: int) -> None:
        if i % 50 == 0:
            typer.echo(f"  {i}/{total}", err=True)

    started = time.monotonic()
    stats = normalize_pending(make_session_factory(), settings, limit=limit or None, ocr=ocr, progress=progress)
    names = {"ok": "с текстом", "empty": "без текста", "no_ocr": "нужен OCR", "unsupported": "формат не разбирается",
             "not_text": "не текст (видео, SVG, архивы)", "failed": "ошибка"}
    typer.echo(f"Сообщений добавлено в поиск: {stats.items}")
    typer.echo("Документы: " + (", ".join(f"{names.get(k, k)} {v}" for k, v in stats.statuses.items()) or "всё уже разобрано"))
    typer.echo(f"Кусков текста: {stats.chunks}, скопировано у одинаковых файлов: {stats.copied}, "
               f"за {time.monotonic() - started:.0f} с")
    if stats.ocr_calls:
        typer.echo(f"OCR: {stats.ocr_calls} раз, в среднем {stats.ocr_seconds / stats.ocr_calls:.1f} с")
    if stats.stopped_early:
        typer.echo("Остальное — при следующем запуске")


def fmt_duration(seconds: float) -> str:
    seconds = int(seconds or 0)
    h, m = seconds // 3600, seconds % 3600 // 60
    return f"{h} ч {m} мин" if h else f"{m} мин {seconds % 60} с"


@app.command()
def transcribe(
    limit: int = typer.Option(0, help="Сколько записей расшифровать за раз; 0 — все"),
    all_: bool = typer.Option(False, "--all", help="И записи прошлых семестров (по умолчанию за 120 дней)"),
    with_tolk: bool = typer.Option(False, "--with-tolk", help="И записи Толка, если их расшифровку не удалось импортировать"),
) -> None:
    """Расшифровать записи пар на видеокарте (whisper.cpp): свежие первыми. Прервать можно в любой момент."""
    from monitor.db import make_session_factory, upgrade_db
    from monitor.transcribe.engine import find_whisper
    from monitor.transcribe.run import transcribe_pending

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    engine = find_whisper(settings)
    if engine is None:
        _fail(f"whisper.cpp не найден ({settings.whisper_cli}) или нет модели ({settings.whisper_model}). См. docs/ACCESS.md")
    upgrade_db(settings.database_url)
    since = None if all_ else datetime.now(UTC) - timedelta(days=120)

    def progress(folder, transcript) -> None:
        took, seconds = transcript.get("took_s") or 0, transcript.get("seconds") or 0
        speed = f", {seconds / took:.1f}× быстрее записи" if took else ""
        marks = len(transcript.get("markers") or [])
        line = f"{folder.title}: {transcript.get('status')}, {fmt_duration(seconds)} за {fmt_duration(took)}{speed}"
        typer.echo(line + (f", меток «возможно задание» {marks}" if marks else "") +
                   (f". {transcript['error']}" if transcript.get("error") else ""))

    typer.echo(f"Движок: {engine.name}. Ctrl+C — остановить, готовые записи сохранятся.")
    stats = transcribe_pending(make_session_factory(), settings.blobs_dir, engine, limit=limit or None, since=since,
                               external=with_tolk, progress=progress)
    if not stats.statuses:
        typer.echo("Все записи уже расшифрованы")
        return
    typer.echo("Итог: " + ", ".join(f"{k} {v}" for k, v in stats.statuses.items()) +
               f"; {fmt_duration(stats.audio_seconds)} записи за {fmt_duration(stats.work_seconds)}")


@app.command("transcribe-file")
def transcribe_file(
    path: Path = typer.Argument(..., help="Путь к локальному видео или аудио"),
    language: str = typer.Option("ru", "--language", "-l", help="Язык речи: ru, auto или en"),
    fmt: str = typer.Option("txt", "--format", "-f", help="Формат вывода: txt (с таймкодами), plain, srt или md"),
    out: Path | None = typer.Option(None, "--out", "-o", help="Сохранить текст в файл; без него — вывести в консоль"),
    save: bool = typer.Option(False, "--save", help="Сохранить видео и расшифровку в базу Монитора"),
    compress: bool = typer.Option(True, "--compress/--no-compress", help="При --save: сжать тяжёлое видео до 720p"),
    course: str | None = typer.Option(None, "--course", help="Ключ курса из sources.yaml (при --save)"),
    title: str | None = typer.Option(None, "--title", help="Название записи (по умолчанию имя файла)"),
    category: str = typer.Option("pair", "--category", help="Категория: pair, material, consultation, other"),
) -> None:
    """Быстро расшифровать один локальный видео- или аудиофайл на видеокарте."""
    import mimetypes
    import shutil
    import tempfile
    import time
    import uuid

    from sqlalchemy import select

    from monitor.artifacts import VIDEO_CATEGORIES
    from monitor.db import make_session_factory, upgrade_db
    from monitor.models import Artifact, ArtifactEvent, ArtifactVersion, Blob, Course
    from monitor.storage import BlobStore
    from monitor.transcribe.engine import LANGUAGES, find_whisper
    from monitor.transcribe.media import compress_video, needs_compression, probe_media
    from monitor.transcribe.run import call_engine, format_transcript, paragraphs, save_transcript

    if not path.exists():
        _fail(f"Файл не найден: {path}")
    if language not in LANGUAGES:
        _fail(f"Язык должен быть одним из: {', '.join(LANGUAGES)}")
    if fmt not in ("txt", "plain", "srt", "md"):
        _fail("Формат должен быть одним из: txt, plain, srt, md")
    if category not in VIDEO_CATEGORIES:
        _fail(f"Категория должна быть одной из: {', '.join(VIDEO_CATEGORIES)}")

    settings = get_settings()
    engine = find_whisper(settings)
    if engine is None:
        _fail(f"whisper.cpp не найден ({settings.whisper_cli}) или нет модели ({settings.whisper_model}). См. docs/ACCESS.md")

    info = probe_media(path)
    if not info.has_audio:
        _fail("В файле нет звуковой дорожки")

    clean_title = (title or "").strip() or path.stem
    last = {"stage": None, "pct": -1}

    def on_progress(stage: str, pct: int | None) -> None:
        if stage != last["stage"]:
            last["stage"] = stage
            last["pct"] = -1
            names = {"extracting": "Извлекаю звук...", "transcribing": "Расшифровываю..."}
            typer.echo(names.get(stage, stage), err=True)
        if pct is not None and pct >= last["pct"] + 10:
            last["pct"] = pct
            typer.echo(f"  {pct}%", err=True)

    started = time.monotonic()
    segments = call_engine(engine, path, language=language, on_progress=on_progress)
    took = time.monotonic() - started
    paras = paragraphs(segments)
    text = format_transcript(paras, fmt, title=clean_title)

    if save:
        upgrade_db(settings.database_url)
        store = BlobStore(settings.blobs_dir)
        tmp_dir = Path(tempfile.mkdtemp(prefix="cli-upload-", dir=settings.tmp_dir if settings.tmp_dir.exists() else None))
        try:
            src_to_store = path
            move = False
            if compress and info.has_video and needs_compression(info):
                typer.echo("Сжимаю видео до 720p...", err=True)
                out_mp4 = tmp_dir / f"{path.stem}.mp4"
                compress_video(path, out_mp4)
                if out_mp4.exists() and out_mp4.stat().st_size < path.stat().st_size:
                    src_to_store = out_mp4
                    move = True
            sha, target = store.put_file(src_to_store, move=move)
            size = target.stat().st_size
            mime = mimetypes.guess_type(src_to_store.name)[0] or ("video/mp4" if info.has_video else "audio/mpeg")
            with make_session_factory()() as session:
                course_id = session.scalar(select(Course.id).where(Course.key == course)) if course else None
                if course and course_id is None:
                    _fail(f"Курс с ключом «{course}» не найден")
                now = datetime.now(UTC)
                uid = uuid.uuid4().hex
                folder = Artifact(
                    external_key=f"upload:{uid}",
                    kind="folder",
                    title=clean_title,
                    course_id=course_id,
                    status="stored",
                    modified_at=now,
                    meta_json={
                        "recording": {"start": None, "end": None, "duration_s": info.duration_s, "category": category},
                        "upload": {"filename": path.name, "uploaded_at": now.isoformat(), "language": language, "size": size},
                    },
                )
                session.add(folder)
                session.flush()
                blob = session.scalar(select(Blob).where(Blob.sha256 == sha))
                if blob is None:
                    blob = Blob(sha256=sha, size=size, mime=mime, storage_path=str(target))
                    session.add(blob)
                    session.flush()
                child = Artifact(
                    external_key=f"upload:{uid}:media",
                    kind="video" if info.has_video else "audio",
                    title=src_to_store.name,
                    mime=mime,
                    size=size,
                    blob_id=blob.id,
                    parent_id=folder.id,
                    course_id=course_id,
                    status="stored",
                    meta_json={"audio": True},
                )
                session.add(child)
                session.flush()
                session.add(ArtifactVersion(artifact_id=child.id, blob_id=blob.id, sha256=sha, size=size))
                session.add(ArtifactEvent(artifact_id=folder.id, kind="added", details_json={"upload": True}))
                save_transcript(session, folder, segments, "whisper", sha, engine.name, took, language=language)
                session.commit()
                typer.echo(f"Сохранено в Монитор: /recordings/{folder.id}", err=True)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    typer.echo(f"Готово за {fmt_duration(took)}: абзацев {len(paras)}", err=True)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        typer.echo(f"Текст сохранён: {out}", err=True)
    else:
        typer.echo(text)


llm_app = typer.Typer(help="Нейронка: разбор постов и пар, задачи, что скачивать", no_args_is_help=True)
app.add_typer(llm_app, name="llm")

KIND_NAMES = {"assignment": "задание", "deadline": "срок", "material": "материал", "announcement": "объявление",
              "question": "вопрос", "noise": "шум"}


def _show_sample(sample: list[dict] | None) -> None:
    if sample:
        typer.echo("\nПример запроса (первый):\n" + sample[-1]["content"][:3000] + "\n")


def _llm_report(stats, what: str) -> None:
    if not stats.done and not stats.failed:
        typer.echo(f"Нечего разбирать: все {what} уже разобраны")
        return
    line = f"Разобрано: {stats.done}"
    if stats.skipped_noise:
        line += f" (из них без нейронки, шум: {stats.skipped_noise})"
    typer.echo(line + f"; задач найдено: {stats.tasks}" + (f"; видео в очередь копий: {stats.queued}" if stats.queued else ""))
    if stats.kinds:
        typer.echo("Классы: " + ", ".join(f"{KIND_NAMES.get(k, k)} {v}" for k, v in sorted(stats.kinds.items(), key=lambda x: -x[1])))
    if stats.failed:
        typer.secho(f"Ошибок: {stats.failed}. Повторятся при следующем запуске", fg=typer.colors.YELLOW)
        for e in stats.errors[:5]:
            typer.echo(f"  {e}")


def _llm_setup():
    from monitor.db import make_session_factory, upgrade_db
    from monitor.llm import configured

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = get_settings()
    upgrade_db(settings.database_url)
    return settings, make_session_factory(), configured(settings)


@llm_app.command("posts")
def llm_posts(
    limit: int = typer.Option(0, help="Сколько постов разобрать; 0 — все неразобранные"),
    days: int = typer.Option(0, help="Только посты за столько дней; 0 — все"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Показать, сколько уйдёт в нейронку, без вызовов"),
) -> None:
    """Разобрать посты: класс, курс, задания со сроками и шагами, какие видео сохранить."""
    from monitor.processing.run import analyze_posts, dry_run_posts

    settings, factory, ready = _llm_setup()
    since = datetime.now(UTC) - timedelta(days=days) if days else None
    if dry_run or not ready:
        with factory() as session:
            stats, sample = dry_run_posts(session, limit, since)
        _show_sample(sample)
        typer.echo(f"В нейронку уйдёт постов: {stats.done}, шум без нейронки: {stats.skipped_noise}; "
                   f"примерно {stats.tokens_estimate:,} токенов".replace(",", " "))
        if not ready:
            _fail("Нейронка не настроена: впишите LLM_BASE_URL, LLM_API_KEY и LLM_MODEL в .env")
        return

    def progress(i: int, total: int) -> None:
        if i % 25 == 0 or i == total:
            typer.echo(f"  {i}/{total}", err=True)

    _llm_report(asyncio.run(analyze_posts(factory, settings, limit=limit, since=since, progress=progress)), "посты")


@llm_app.command("transcripts")
def llm_transcripts(
    limit: int = typer.Option(0, help="Сколько записей разобрать; 0 — все"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Показать, сколько уйдёт в нейронку, без вызовов"),
) -> None:
    """Найти задания, прозвучавшие на парах: окна вокруг слов-маркеров и конец пары."""
    from monitor.processing.run import analyze_transcripts, dry_run_transcripts

    settings, factory, ready = _llm_setup()
    if dry_run or not ready:
        with factory() as session:
            stats, sample = dry_run_transcripts(session, limit)
        _show_sample(sample)
        typer.echo(f"Записей: {stats.done}; примерно {stats.tokens_estimate:,} токенов".replace(",", " "))
        if not ready:
            _fail("Нейронка не настроена: впишите LLM_BASE_URL, LLM_API_KEY и LLM_MODEL в .env")
        return

    def progress(i: int, total: int) -> None:
        typer.echo(f"  {i}/{total}", err=True)

    _llm_report(asyncio.run(analyze_transcripts(factory, settings, limit=limit, progress=progress)), "записи")


@llm_app.command("docs")
def llm_docs(
    limit: int = typer.Option(0, help="Сколько документов разобрать; 0 — все"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Показать, сколько уйдёт в нейронку, без вызовов"),
) -> None:
    """Найти задания в отдельных документах (PDF / DOCX / PPTX) из папок курсов."""
    from monitor.processing.run import analyze_documents, dry_run_documents

    settings, factory, ready = _llm_setup()
    if dry_run or not ready:
        with factory() as session:
            stats, sample = dry_run_documents(session, limit)
        _show_sample(sample)
        typer.echo(f"Документов: {stats.done}; примерно {stats.tokens_estimate:,} токенов".replace(",", " "))
        if not ready:
            _fail("Нейронка не настроена: выберите модель в Настройке моделей или укажите LLM_API_KEY в .env")
        return

    def progress(i: int, total: int) -> None:
        typer.echo(f"  {i}/{total}", err=True)

    _llm_report(asyncio.run(analyze_documents(factory, settings, limit=limit, progress=progress)), "документы")


@llm_app.command("consolidate")
def llm_consolidate() -> None:
    """Объединить дубли задач, привязать курсы к задачам без курса и отсеять организационный шум."""
    from monitor.processing.consolidate import consolidate_tasks

    settings, factory, ready = _llm_setup()
    if not ready:
        _fail("Нейронка не настроена: выберите модель в Настройке моделей или укажите LLM_API_KEY в .env")
    stats = asyncio.run(consolidate_tasks(factory, settings))
    typer.echo(
        f"Проверено задач: {stats.inspected}; слито дублей: {stats.merged_dropped}; "
        f"проставлен курс: {stats.assigned_courses}; отсеяно шума: {stats.dismissed}"
    )


@llm_app.command("reset")
def llm_reset(
    all_llm: bool = typer.Option(False, "--all-llm", help="Удалить ВСЕ LLM-задачи, включая подтверждённые"),
    keep_cache: bool = typer.Option(False, "--keep-cache", help="Не очищать кэш вызовов llm_runs"),
    no_backup: bool = typer.Option(False, "--no-backup", help="Не создавать резервную копию monitor.db.bak-*"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Без интерактивного подтверждения"),
) -> None:
    """Безопасно сбросить результаты разбора нейронки (сохранив посты, файлы, ручные и подтверждённые задачи)."""
    from monitor.processing.reset import preview_llm_reset, reset_llm_analysis

    settings, factory, _ = _llm_setup()
    with factory() as session:
        prev = preview_llm_reset(session)
        to_remove = prev["unconfirmed_llm_tasks"] + (prev["confirmed_llm_tasks"] if all_llm else 0)
        to_keep = prev["manual_tasks"] + (0 if all_llm else prev["confirmed_llm_tasks"])
        typer.echo(
            f"Сброс разбора нейронки:\n"
            f"  - сохранится задач (ручные + подтверждённые): {to_keep}\n"
            f"  - удалится неподтверждённых задач нейронки: {to_remove}\n"
            f"  - сбросится постов: {prev['analyzed_items']}, записей пар: {prev['analyzed_recordings']}, "
            f"документов: {prev['analyzed_documents']}"
        )
        if not yes and not typer.confirm("Выполнить сброс? (посты, файлы и расшифровки не удаляются)"):
            raise typer.Abort()
        stats = reset_llm_analysis(
            session,
            settings,
            force_all_llm=all_llm,
            clear_cache=not keep_cache,
            make_backup=not no_backup,
        )
        session.commit()
    if stats.backup_path:
        typer.echo(f"Резервная копия БД: {stats.backup_path}")
    typer.echo(
        f"Готово: удалено задач {stats.deleted_tasks}, сохранено (ручных {stats.kept_manual_tasks}, "
        f"подтверждённых {stats.kept_confirmed_tasks}); очищено постов {stats.reset_items}, "
        f"пар {stats.reset_recordings}, вызовов кэша {stats.deleted_llm_runs}"
    )


@llm_app.command("cost")
def llm_cost() -> None:
    """Сколько токенов ушло на нейронку и примерно рублей (цены LLM_PRICE_* в .env)."""
    from monitor.llm import usage

    settings, factory, _ = _llm_setup()
    with factory() as session:
        u = usage(session, settings)
    if not u["tasks"]:
        typer.echo("Нейронку ещё не вызывали")
        return
    names = {
        "post": "посты",
        "transcript": "пары",
        "document": "документы",
        "consolidate": "консолидация",
        "recording_summary": "конспекты",
    }
    for task, t in u["tasks"].items():
        typer.echo(f"{names.get(task, task)}: вызовов {t['calls']}, вход {t['prompt']:,} (из кэша {t['cached']:,}), "
                   f"ответ {t['completion']:,} токенов, ошибок {t['errors']}, ≈{t['rub']} ₽".replace(",", " "))
    typer.echo(f"Всего ≈{u['rub']} ₽")


tolk_app = typer.Typer(help="Контур.Толк: готовые расшифровки записей", no_args_is_help=True)
app.add_typer(tolk_app, name="tolk")


@tolk_app.command("login")
def tolk_login(browser: str = typer.Option("auto", "--browser", help="auto, chrome или msedge")) -> None:
    """Войти в Контур в окне браузера (профиль сохраняется в data/browser/kontur). Вошли — закройте окно."""
    from monitor.browser_login import LoginError
    from monitor.db import make_session_factory, upgrade_db
    from monitor.transcribe.kontur import login, tolk_recordings

    settings = get_settings()
    upgrade_db(settings.database_url)
    with make_session_factory()() as session:
        folders = tolk_recordings(session, only_missing=False)
    if not folders:
        _fail("Записей Толка с расшифровкой нет: сначала monitor resolve tolk")
    typer.echo("Открываю страницу расшифровки. Войдите в Контур, дождитесь текста расшифровки и закройте окно.")
    try:
        asyncio.run(login(settings, folders[0].meta_json["transcription_url"], browser))
    except LoginError as exc:
        _fail(str(exc))
    typer.echo("Готово. Теперь: monitor tolk transcripts")


@tolk_app.command("transcripts")
def tolk_transcripts(browser: str = typer.Option("auto", "--browser", help="auto, chrome или msedge")) -> None:
    """Импортировать готовые расшифровки записей Толка (нужен monitor tolk login)."""
    from monitor.db import make_session_factory, upgrade_db
    from monitor.transcribe.kontur import fetch_transcripts

    settings = get_settings()
    upgrade_db(settings.database_url)
    with make_session_factory()() as session:
        report = asyncio.run(fetch_transcripts(session, settings, browser))
    for title in report.imported:
        typer.echo(f"Импортировано: {title}")
    for title in report.problems:
        typer.secho(f"Нет расшифровки: {title}", fg=typer.colors.YELLOW)
    if report.need_login:
        typer.secho("Контур не отдаёт данные: выполните monitor tolk login", fg=typer.colors.YELLOW)
    if not report.imported and not report.problems:
        typer.echo("Все расшифровки Толка уже импортированы")


@app.command()
def web(port: int = typer.Option(8000, help="Порт"), open_browser: bool = typer.Option(True, "--open/--no-open")) -> None:
    """Запустить сайт (слушает только 127.0.0.1). С PUBLIC_URL в .env группа заходит через туннель, вход через ВК."""
    import threading
    import webbrowser

    import uvicorn

    from monitor.api.app import HOST, WEB_DIST, app as web_app
    from monitor.db import upgrade_db

    settings = get_settings()
    upgrade_db(settings.database_url)
    if not (WEB_DIST / "index.html").exists():
        typer.secho("Фронтенд не собран: cd web && npm install && npm run build. Пока работает только API.",
                    fg=typer.colors.YELLOW)
    url = f"http://{HOST}:{port}"
    if settings.public_url:
        if not (settings.session_secret or settings.secret_key):
            _fail("Для доступа группы нужен ключ подписи входа: monitor secret init (или SESSION_SECRET в .env)")
        typer.echo(f"Сайт для группы: {settings.public_url} (вход через ВКонтакте). Туннель: tailscale funnel --bg {port}")
        typer.echo(f"В приложении ВК доверенный Redirect URL: {settings.public_url.rstrip('/')}/auth/vk/callback")
        url = settings.public_url
    typer.echo(f"Сайт: {url}")
    if open_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run(web_app, host=HOST, port=port, log_level="warning")


agent_app = typer.Typer(help="ИИ-агент: переваривание базы знаний (Wiki) и локальные/облачные модели", no_args_is_help=True)
app.add_typer(agent_app, name="agent")


@agent_app.command("digest")
def agent_digest(
    course: str | None = typer.Option(None, help="Ключ или ID одного курса (пусто — все активные курсы)"),
    provider: str | None = typer.Option(None, help="Провайдер LLM: cloud, lmstudio, ollama или имя из providers.json"),
    model: str | None = typer.Option(None, help="Имя модели (например deepseek-v4-pro или skaz-gm)"),
    force: bool = typer.Option(False, "--force", help="Пересобрать даже уже переваренные лекции и курсы"),
) -> None:
    """«Переварить» курсы, расшифровки лекций и материалы в структурированную Wiki (data/agent/knowledge/)."""
    from monitor.agent.digest import run_digest
    from monitor.db import make_session_factory, upgrade_db

    settings = get_settings()
    upgrade_db(settings.database_url)
    res = asyncio.run(
        run_digest(
            make_session_factory(),
            settings,
            course_key=course,
            provider_id=provider,
            model=model,
            force=force,
        )
    )
    typer.echo(
        f"Готово ({res['model']}): лекций переварено {res['processed_lectures']} (пропущено {res['skipped_lectures']}), "
        f"курсов обновлено {res['processed_courses']}"
    )
    for err in res.get("errors") or []:
        typer.secho(err, fg=typer.colors.YELLOW)


@agent_app.command("embed")
def agent_embed(
    model: str | None = typer.Option(None, help="Модель эмбеддингов (по умолчанию text-embedding-bge-m3)"),
    force: bool = typer.Option(False, "--force", help="Переиндексировать все чанки заново"),
) -> None:
    """Построить локальный векторный индекс по всем чанкам (LM Studio / Ollama) для гибридного поиска."""
    from monitor.agent.embeddings import index_chunks
    from monitor.db import make_session_factory, upgrade_db

    settings = get_settings()
    upgrade_db(settings.database_url)
    res = index_chunks(make_session_factory(), settings, model=model, force=force)
    typer.echo(
        f"Готово ({res['model']}): проиндексировано {res['indexed_now']} (пропущено {res['skipped']}), "
        f"всего в индексе {res['total_indexed']}"
    )


@agent_app.command("providers")
def agent_providers() -> None:
    """Показать обнаруженные облачные и локальные LLM-провайдеры (DeepSeek, LM Studio, Ollama)."""
    from monitor.agent.providers import discover_providers

    specs = asyncio.run(discover_providers(get_settings(), probe=True))
    for s in specs:
        status = "online" if s.online else f"offline ({s.error or '—'})"
        typer.echo(f"{s.id:<12} {s.name:<24} {status:<20} models={', '.join(s.models) or '—'}")


@app.command("cleanup-web")
def cleanup_web(
    reparse: bool = typer.Option(True, "--reparse/--cleanup-only", help="Перепарсить веб-ссылки новым чистым парсером"),
) -> None:
    """Очистить мусорные веб-копии (капчи, экраны входа, JSON, дубли) и перепарсить сайты в упрощённый вид."""
    from monitor.db import make_session_factory, upgrade_db
    from monitor.resolvers.web import cleanup_and_reparse_web

    settings = get_settings()
    upgrade_db(settings.database_url)
    res = asyncio.run(cleanup_and_reparse_web(make_session_factory(), settings, reparse=reparse))
    typer.echo(
        f"Удалено мусора: {res['removed_garbage']}, дублей: {res['removed_dupes']}, "
        f"перенесено в video: {res['reclassified_video']}, пропущено битых: {res['skipped_bad']}, "
        f"сброшено ссылок: {res['reset_links']}"
    )
    if res["resolved"]:
        typer.echo(f"Перепарсинг ссылок: {res['resolved']}")
    if res["normalized"]:
        typer.echo(f"Нормализация текста: {res['normalized']}")


@app.command()
def version() -> None:
    """Показать версию."""
    from importlib.metadata import version as v

    typer.echo(v("monitor"))
