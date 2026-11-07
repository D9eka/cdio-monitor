"""Командная строка: `monitor ...`."""

import asyncio
import logging
from pathlib import Path

import typer

from monitor.config import get_settings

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
    except RuntimeError as exc:
        _fail(str(exc))

    if not reports:
        typer.echo(f"В {settings.sources_file} нет источников типа {source_type}")
        return
    for r in reports:
        line = f"{r.name}: {r.status}"
        if r.status == "ok":
            line += f", новых сообщений {r.stats.items}, ссылок {r.stats.links}, вложений {r.stats.attachments}"
        elif r.status == "auth_expired":
            line += " — выполните monitor login"
        if r.error:
            line += f" — {r.error}"
        typer.secho(line, fg=None if r.status == "ok" else typer.colors.YELLOW)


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


@app.command()
def version() -> None:
    """Показать версию."""
    from importlib.metadata import version as v

    typer.echo(v("monitor"))
