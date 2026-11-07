"""Командная строка: `monitor ...`."""

import asyncio
import logging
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
    from monitor.connectors.telegram_export import api_chat_id, import_export, load_export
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
    typer.echo(
        f"{src.name}: в экспорте {len(chat.items)} сообщений; новых {stats.items}, "
        f"ссылок {stats.links}, вложений {stats.attachments}"
    )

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
) -> None:
    """Раскрыть ссылки из сообщений: скачать файлы, распаковать архивы, найти обновления."""
    from monitor.db import make_session_factory, upgrade_db
    from monitor.resolvers import resolve_links

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    upgrade_db(settings.database_url)
    try:
        report = asyncio.run(resolve_links(kind, make_session_factory(), settings, recheck=recheck))
    except KeyError as exc:
        _fail(str(exc.args[0]))

    if not report.links:
        typer.echo(f"Ссылок типа {kind} для обработки нет")
        return
    names = {"resolved": "раскрыто", "no_access": "нет доступа", "failed": "ошибка"}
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


@app.command()
def version() -> None:
    """Показать версию."""
    from importlib.metadata import version as v

    typer.echo(v("monitor"))
