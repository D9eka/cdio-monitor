"""Командная строка: `monitor ...`."""

import asyncio
import logging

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


@app.command()
def version() -> None:
    """Показать версию."""
    from importlib.metadata import version as v

    typer.echo(v("monitor"))
