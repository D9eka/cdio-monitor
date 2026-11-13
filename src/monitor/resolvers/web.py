"""Копия внешней страницы по ссылке из поста: статья, страница мероприятия, форма, файл по прямой ссылке.

- HTML → основное содержимое (trafilatura): заголовок, текст с разметкой, сайт, дата. Сохраняется как
  документ `web:<адрес>` с очищенной разметкой; разбор текста (normalize) кладёт его в поиск.
- Страницу почти без текста (её строит JavaScript: формы, сайты мероприятий) снимаем в браузере
  без окна уже отрисованной.
- Формы копируются снимком вопросов: формы закрывают, а снимок остаётся. Заполнять — в оригинале.
- Не HTML (PDF, DOCX, картинка по прямой ссылке) — обычный файл, дальше как все файлы.
- Комнаты встреч и приглашения в чаты не копируются: содержимого у них нет.
"""

import hashlib
import logging
import mimetypes
import re
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

import httpx

from monitor.artifacts import ArtifactSync, Origin, RemoteFile
from monitor.http import Forbidden, HttpError, HttpSource
from monitor.normalize.html import sanitize_html
from monitor.resolvers.base import NoAccess, NotARecording

# trafilatura сам пишет в консоль про пустые страницы; мы сообщаем об этом своим статусом ссылки
logging.getLogger("trafilatura").setLevel(logging.CRITICAL)

MAX_BYTES = 5 * 1024 * 1024
MIN_TEXT = 200  # меньше — страницу строит JavaScript, снимаем в браузере
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"

# Отказы сети до ответа сайта (имя исключения httpx в начале текста HttpError)
NETWORK_ERRORS = ("ConnectTimeout", "ConnectError", "PoolTimeout")

# Нечего копировать: комнаты встреч и приглашения в чаты
NOTHING = [
    (re.compile(r"(^|\.)telemost\.yandex\.ru$"), "комната встречи"),
    (re.compile(r"(^|\.)zoom\.us$"), "комната встречи"),
    (re.compile(r"(^|\.)meet\.google\.com$"), "комната встречи"),
    (re.compile(r"(^|\.)max\.ru$"), "приглашение в чат MAX"),
    (re.compile(r"^t\.me$"), "ссылка на Telegram"),
    (re.compile(r"(^|\.)chat\.whatsapp\.com$"), "приглашение в чат"),
]
FORM_HOSTS = re.compile(r"(^|\.)forms\.yandex\.ru$|^forms\.gle$")  # и docs.google.com/forms — см. is_form

# Снимок страницы в браузере: (html, видимый текст)
Render = Callable[[str], Awaitable[tuple[str, str]]]


def nothing_to_copy(url: str) -> str | None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host == "vk.com" and parts.path.startswith(("/join", "/call")):
        return "приглашение VK"
    return next((reason for pattern, reason in NOTHING if pattern.search(host)), None)


def is_form(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return bool(FORM_HOSTS.search(host)) or (host == "docs.google.com" and parts.path.startswith("/forms"))


def article(html: str, url: str) -> dict:
    """Основное содержимое страницы: {title, html, text, site, published, description}."""
    import trafilatura

    body = trafilatura.extract(html, url=url, output_format="html", include_links=True, include_images=True,
                               include_tables=True, favor_recall=True) or ""
    text = trafilatura.extract(html, url=url, include_tables=True, favor_recall=True) or ""
    meta = trafilatura.extract_metadata(html, default_url=url)
    title = (meta.title if meta else None) or _title_tag(html) or url
    return {"title": title.strip(), "html": body, "text": text,
            "site": (meta.sitename if meta else None) or urlsplit(url).hostname,
            "published": meta.date if meta else None, "description": meta.description if meta else None}


def form_snapshot(title: str, visible_text: str) -> str:
    """Снимок формы: видимый текст отрисованной формы по строкам (вопросы, варианты ответа)."""
    lines = [line.strip() for line in visible_text.splitlines() if line.strip()]
    return f"<h2>{escape(title)}</h2>" + "".join(f"<p>{escape(line)}</p>" for line in lines)


def _title_tag(html: str) -> str | None:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else None


@asynccontextmanager
async def open_resolver(settings, session, transport=None, retry_delay: float = 2.0, render: Render | None = None):
    browser = _Browser() if render is None and transport is None else None
    render = render or (browser.render if browser else None)
    async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(30, connect=10, read=60), follow_redirects=True,
                                 headers={"User-Agent": USER_AGENT, "Accept-Language": "ru,en;q=0.8"}) as http:
        src = HttpSource(http, retries=1, retry_delay=retry_delay)

        async def resolve(sync: ArtifactSync, url: str, origin: Origin) -> None:
            reason = nothing_to_copy(url)
            if reason:
                raise NotARecording(f"нечего копировать: {reason}")
            request_error = None
            try:
                resp = await src.request("GET", url)
            except httpx.InvalidURL as exc:
                raise NotARecording(f"адрес с ошибкой: {exc}") from exc
            except Forbidden as exc:
                raise NoAccess(f"страница закрыта или удалена ({exc})") from exc
            except HttpError as exc:
                # Соединение не установилось (таймаут, рукопожатие): браузер тоже не достучится, не ждём его.
                # Обычная ошибка: следующий прогон повторит
                if render is None or str(exc).startswith(NETWORK_ERRORS):
                    raise RuntimeError(f"сайт не ответил: {exc}") from exc
                resp, request_error = None, str(exc)  # сайт не отдаёт страницу скрипту: попробуем как браузер
            if resp is not None and len(resp.content) > MAX_BYTES:
                raise NoAccess(f"слишком большой ответ: {len(resp.content) // 1024 // 1024} МБ")
            ctype = (resp.headers.get("content-type", "") if resp is not None else "text/html").split(";")[0].strip().lower()
            if resp is not None and ctype not in ("text/html", "application/xhtml+xml"):
                await _file(sync, url, origin, resp, ctype)
                return
            await _page(sync, url, origin, resp.text if resp is not None else "", render, request_error)

        try:
            yield resolve
        finally:
            if browser:
                await browser.close()


async def _file(sync: ArtifactSync, url: str, origin: Origin, resp: httpx.Response, ctype: str) -> None:
    """Файл по прямой ссылке: имя из Content-Disposition или из адреса."""
    disposition = resp.headers.get("content-disposition", "")
    m = re.search(r"filename\*=UTF-8''([^;]+)|filename=\"?([^\";]+)", disposition)
    name = unquote(m.group(1) or m.group(2)) if m else unquote(PurePosixPath(urlsplit(url).path).name) or "файл"
    if "." not in name:
        name += mimetypes.guess_extension(ctype) or ""
    data = resp.content

    async def save(target: Path) -> None:
        target.write_bytes(data)

    rf = RemoteFile(f"web:{url}", name, url, mime=ctype or None, size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                    meta={"web": {"url": url, "kind": "file"}})
    await sync.file(rf, origin, save)


async def _page(sync: ArtifactSync, url: str, origin: Origin, html: str, render: Render | None,
                request_error: str | None = None) -> None:
    form = is_form(url)
    page = article(html, url) if html else None
    rendered = False
    if (form or page is None or len(page["text"]) < MIN_TEXT) and render is not None:
        try:
            html2, visible = await render(url)
        except Exception as exc:
            if page is None:
                # Сайт не ответил ни скрипту, ни браузеру: это сеть (таймаут, рукопожатие), а не закрытый доступ.
                # Обычная ошибка: следующий прогон повторит
                raise RuntimeError(f"сайт не ответил. Запрос: {request_error or 'пустой ответ'}; браузер: {type(exc).__name__}: {exc}"[:500]) from exc
        else:
            rendered = True
            page2 = article(html2, url)
            if form:
                page2["html"] = form_snapshot(page2["title"], visible)
                page2["text"] = visible
            elif len(page2["text"]) < MIN_TEXT and len(visible) > len(page2["text"]):
                page2["html"] = "".join(f"<p>{escape(line.strip())}</p>" for line in visible.splitlines() if line.strip())
                page2["text"] = visible
            page = page2 if page is None or len(page2["text"]) >= len(page["text"]) else page
    if page is None or not page["text"].strip():
        raise NoAccess("на странице нет текста")

    content = (sanitize_html(page["html"]) or f"<p>{escape(page['text'])}</p>").encode("utf-8")

    async def save(target: Path) -> None:
        target.write_bytes(content)

    meta = {"web": {"url": url, "kind": "form" if form else "page", "site": page["site"], "title": page["title"],
                    "published": page["published"], "description": page["description"], "rendered": rendered}}
    rf = RemoteFile(f"web:{url}", page["title"][:300], url, mime="text/html", size=len(content),
                    sha256=hashlib.sha256(content).hexdigest(), meta=meta)
    art = await sync.file(rf, origin, save)
    # Сведения о странице обновляем и у уже известной копии (заголовок, дата могли измениться)
    art.meta_json = {**(art.meta_json or {}), **meta}


class _Browser:
    """Браузер без окна на весь прогон: открывается при первой странице, которой он нужен."""

    def __init__(self):
        self._pw = None
        self._browser = None
        self._context = None

    async def render(self, url: str) -> tuple[str, str]:
        if self._context is None:
            from playwright.async_api import async_playwright

            from monitor.browser_login import launch

            self._pw = await async_playwright().start()
            self._browser, self._context = await launch(self._pw, headless=True)
        page = await self._context.new_page()
        try:
            await page.goto(url, wait_until="networkidle", timeout=45_000)
            return await page.content(), await page.inner_text("body")
        finally:
            await page.close()

    async def close(self) -> None:
        if self._context is not None:
            await (self._browser.close() if self._browser else self._context.close())
        if self._pw is not None:
            await self._pw.stop()