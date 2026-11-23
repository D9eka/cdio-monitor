"""Копия внешней страницы по ссылке из поста: упрощённая статья (Reader Mode), форма, таблица или файл.

- URL канонизируется (без #фрагментов и UTM/ysclid-трекеров), дубли по редиректам и меткам не плодятся.
- Капчи (SmartCaptcha, Cloudflare), JS-проверки и экраны входа (УрФУ, Google, ВК) отсекаются как `NoAccess`,
  не засоряя материалы, поиск и эмбеддинги.
- HTML очищается от cookie-баннеров, прелоадеров, MediaWiki-навигации, битых ссылок и сырых JSON-дампов
  до чистой «упрощённой страницы» (Reader Mode).
- Яндекс.Формы и Google Формы получают реальный заголовок формы вместо «Яндекс Формы».
- Публичные Google Таблицы скачиваются напрямую как чистый XLSX (без 60 КБ пустых столбцов A..Z).
- Прямые файлы (PDF, DOCX, PPTX) скачиваются до 100 МБ (а не 5 МБ, как HTML).
"""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import re
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from html import escape, unescape
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from monitor.artifacts import ArtifactSync, Origin, RemoteFile
from monitor.http import Forbidden, HttpError, HttpSource
from monitor.links import canonical_url, classify, has_valid_host
from monitor.models import Artifact, ArtifactSource, Blob, Chunk, Link
from monitor.normalize.html import sanitize_html
from monitor.resolvers.base import NoAccess, NotARecording
from monitor.storage import BlobStore

# trafilatura сам пишет в консоль про пустые страницы; мы сообщаем об этом своим статусом ссылки
logging.getLogger("trafilatura").setLevel(logging.CRITICAL)

MAX_BYTES = 5 * 1024 * 1024  # лимит для HTML-страниц
MAX_FILE_BYTES_CAP = 100 * 1024 * 1024  # лимит для прямых файлов (PDF, DOCX, XLSX)
MIN_TEXT = 200  # меньше — страницу строит JavaScript, снимаем в браузере
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"

# Отказы сети до ответа сайта (имя исключения httpx в начале текста HttpError)
NETWORK_ERRORS = ("ConnectTimeout", "ConnectError", "PoolTimeout")

# Нечего копировать: комнаты встреч, приглашения, админки форм, стены соцсетей
NOTHING = [
    (re.compile(r"(^|\.)telemost\.yandex\.ru$"), "комната встречи"),
    (re.compile(r"(^|\.)zoom\.us$"), "комната встречи"),
    (re.compile(r"(^|\.)meet\.google\.com$"), "комната встречи"),
    (re.compile(r"^meet\."), "комната встречи"),
    (re.compile(r"(^|\.)max\.ru$"), "приглашение в чат MAX"),
    (re.compile(r"^t\.me$"), "ссылка на Telegram"),
    (re.compile(r"(^|\.)chat\.whatsapp\.com$"), "приглашение в чат"),
]
FORM_HOSTS = re.compile(r"(^|\.)forms\.yandex\.ru$|^forms\.gle$")  # и docs.google.com/forms — см. is_form
GSHEET_RE = re.compile(r"^https?://docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]+)", re.I)

# Снимок страницы в браузере: (html, видимый текст) или (html, видимый текст, final_url)
Render = Callable[[str], Awaitable[tuple[str, str] | tuple[str, str, str]]]

# Маркеры страниц-заглушек (капча, JS-проверка, экран входа, плеер Google Drive)
CAPTCHA_MARKERS = (
    "подтвердите, что запросы отправляли вы",
    "вы не робот",
    "а не робот",
    "запросы с вашего устройства похожи на автоматические",
    "проверка браузера перед переходом",
    "у вас отключено исполнение javascript",
    "включите javascript и обновите страницу",
    "выполнение проверки безопасности",
    "сервис безопасности для защиты от вредоносных ботов",
    "you don't have permission to access",
    "errors.edgesuite.net",
    "verify you are human",
    "checking if the site connection is secure",
    "enable javascript and cookies to continue",
    "attention required! | cloudflare",
)
LOGIN_HOSTS = ("keys.urfu.ru", "accounts.google.com", "login.vk.com", "id.vk.com", "passport.yandex.ru")
LOGIN_MARKERS = (
    "выполнить вход, используя учетную запись организации",
    "восстановление пароля для сотрудника/студента",
    "переход в google диск",
    "наведите камеру устройства на qr",
    "вход вконтакте",
)
NOISE_LINES_RE = re.compile(
    r"^(?:"
    r"jump to navigation|jump to search|перейти к содержимому|к содержимому|"
    r"код для прелоадера:?|подождём чуть-чуть\.+|"
    r"на этом сайте используются cookies?.*|cookies? нужны для обеспечения работы сайта.*|"
    r"debug:\s*fill\s+fie.*"
    r")$",
    re.I,
)
FORM_NOISE_EXACT = {
    "яндекс формы",
    "yandex forms",
    "войти",
    "подробнее…",
    "подробнее...",
    "отправить",
    "отправить запрос",
    "очистить форму",
    "*",
    "обязательный вопрос",
    "обязательное поле",
    "войдите в аккаунт google",
}
FORM_NOISE_PREFIXES = (
    "чтобы сохранить изменения, войдите в аккаунт google",
    "никогда не используйте формы google для передачи паролей",
    "компания google не имеет никакого отношения",
    "условия использования",
    "политика конфиденциальности",
)
BAD_IMG_RE = re.compile(r"(?:main_bg\.|background|preloader|spinner|pixel\.gif|1x1|blank\.gif|counter|mc\.yandex)", re.I)


def nothing_to_copy(url: str) -> str | None:
    if not has_valid_host(url):
        return "неполный адрес без домена"
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path.lower()
    if host in ("vk.com", "vk.ru", "m.vk.com", "m.vk.ru"):
        if path.startswith(("/join", "/call")):
            return "приглашение VK"
        if path.startswith("/doc"):
            return None  # прямой файл-документ ВК (например PDF) — скачиваем!
        return "страница соцсети ВК"
    if host.endswith("forms.yandex.ru") and path.startswith("/admin"):
        return "админка формы (требуется вход)"
    return next((reason for pattern, reason in NOTHING if pattern.search(host)), None)


def is_form(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return bool(FORM_HOSTS.search(host)) or (host == "docs.google.com" and parts.path.startswith("/forms"))


def google_sheet_export_url(url: str) -> str | None:
    m = GSHEET_RE.match(url.strip())
    if not m:
        return None
    return f"https://docs.google.com/spreadsheets/d/{m.group(1)}/export?format=xlsx"


def detect_garbage_page(title: str, text: str, final_url: str = "") -> str | None:
    """Распознаёт страницы-заглушки (капча, логин, JS-проверка, плеер Google Drive) — их не сохраняем."""
    low = f"{title}\n{text[:2500]}".lower()
    host = (urlsplit(final_url).hostname or "").lower() if final_url else ""

    if any(m in low for m in CAPTCHA_MARKERS):
        return "сайт защищён проверкой от ботов (капча / JS-проверка)"
    if host in LOGIN_HOSTS or any(m in low for m in LOGIN_MARKERS):
        return "требуется вход на сайт"
    if host in ("vk.com", "vk.ru", "m.vk.com", "m.vk.ru") and len(text.strip()) < 900:
        if "файл недоступен" in low or (title.strip().lower() == "ошибка" and "информация о контенте" in low):
            return "файл недоступен на сервере"
    if "drive.google.com" in host and len(text.strip()) < 900:
        if "картинка в картинке" in low or "нет предварительного просмотра" in low or "телефон или электронный адрес" in low:
            return "файл на Google Диске (откройте в оригинале)"
    if "javascript is disabled" in low and len(text.strip()) < 600:
        return "страница требует JavaScript"
    return None


def _looks_like_json_dump(text: str) -> bool:
    s = text.strip()
    if len(s) < 60:
        return False
    if '{"pages":' in s or '{"initialState":' in s or '"serpid":' in s or '"__NEXT_DATA__"' in s:
        return True
    if len(s) >= 100 and s.startswith(("{", "[")) and s.count('":') >= 4:
        return True
    if s.count('":') >= 10 and (s.count("{") + s.count("}")) >= 6:
        return True
    return False


def clean_source_html(html: str) -> str:
    """Грубая предочистка сырого HTML до trafilatura: скрипты, стили, cookie-баннеры, MediaWiki-навигация."""
    if not html:
        return ""
    s = html.lstrip("\ufeff")
    s = re.sub(r"<!--.*?-->", " ", s, flags=re.S)
    s = re.sub(r"<(script|style|noscript|template|svg)\b[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    # Убираем известные блоки cookie-баннеров и MediaWiki jump/edit
    s = re.sub(
        r"<(div|section|aside)\b[^>]*(?:cookie|preloader|mw-jump-link|mw-editsection)[^>]*>.*?</\1>",
        " ",
        s,
        flags=re.S | re.I,
    )
    return s


def simplify_article_html(html: str, base_url: str = "") -> str:
    """Превращает извлечённый HTML в чистую «упрощённую страницу» (Reader Mode) без мусора и битых ссылок."""
    if not html:
        return ""
    s = (
        html.replace("\ufeff", "")
        .replace("\x97", "—")
        .replace("\x96", "–")
        .replace("\x93", "«")
        .replace("\x94", "»")
        .replace("\x91", "‘")
        .replace("\x92", "’")
        .replace("\x85", "…")
    )

    # 1. Разворачиваем пустые ссылки <a href="">...</a> (частый баг MediaWiki/sebokwiki)
    s = re.sub(r'<a\b[^>]*href=["\']\s*["\'][^>]*>(.*?)</a>', r"\1", s, flags=re.S | re.I)

    # 2. Резолвим относительные href/src в абсолютные и вырезаем декоративные фоновые картинки
    if base_url:
        def _fix_url(m: re.Match) -> str:
            attr, q, val = m.group(1), m.group(2), m.group(3).strip()
            if not val or val.startswith(("http://", "https://", "mailto:", "#")):
                return m.group(0)
            return f"{attr}={q}{escape(urljoin(base_url, val), quote=True)}{q}"

        s = re.sub(r'\b(href|src)=(["\'])([^"\']+)\2', _fix_url, s, flags=re.I)

    def _drop_bad_img(m: re.Match) -> str:
        tag = m.group(0)
        if BAD_IMG_RE.search(tag) or re.search(r'alt=["\']\s*фон\s*["\']', tag, re.I):
            return ""
        return tag

    s = re.sub(r"<img\b[^>]*>", _drop_bad_img, s, flags=re.I)

    # 3. Убираем абзацы с мусором (JSON-дампы, cookie-баннеры, прелоадеры, Jump to navigation)
    def _clean_p(m: re.Match) -> str:
        inner = m.group(1)
        plain = re.sub(r"<[^>]+>", " ", unescape(inner))
        plain = re.sub(r"\s+", " ", plain).strip()
        if not plain:
            return "" if "<img" not in inner.lower() else m.group(0)
        if NOISE_LINES_RE.match(plain) or _looks_like_json_dump(plain):
            return ""
        return m.group(0)

    s = re.sub(r"<p\b[^>]*>(.*?)</p>", _clean_p, s, flags=re.S | re.I)

    # 4. Убираем пустые обёртки и прогоняем через безопасный санитайзер
    clean = sanitize_html(s) or ""
    clean = re.sub(r"<p>\s*</p>", "", clean)
    return clean.strip()


def _html_to_plain(html: str) -> str:
    txt = re.sub(r"<(br|/?p|/?div|/?h[1-6]|/?li|/?tr)\b[^>]*>", "\n", html, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = unescape(txt).replace("\ufeff", "").replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in txt.splitlines()]
    lines = [l for l in lines if l and not NOISE_LINES_RE.match(l) and not _looks_like_json_dump(l)]
    return "\n".join(lines).strip()


def article(html: str, url: str) -> dict:
    """Основное содержимое страницы (упрощённый вид): {title, html, text, site, published, description}."""
    import trafilatura

    pre = clean_source_html(html)
    body = trafilatura.extract(
        pre, url=url, output_format="html", include_links=True, include_images=True,
        include_tables=True, favor_recall=True,
    ) or ""
    body = simplify_article_html(body, url)
    text = _html_to_plain(body) if body else ""
    if not text:
        raw_text = trafilatura.extract(pre, url=url, include_tables=True, favor_recall=True) or ""
        lines = [l.strip() for l in raw_text.replace("\ufeff", "").splitlines()
                 if l.strip() and not NOISE_LINES_RE.match(l.strip()) and not _looks_like_json_dump(l.strip())]
        text = "\n".join(lines)
    meta = trafilatura.extract_metadata(pre, default_url=url)
    title = (meta.title if meta else None) or _title_tag(html) or url
    title = title.replace("\ufeff", "").strip()
    return {
        "title": title,
        "html": body,
        "text": text,
        "site": (meta.sitename if meta else None) or urlsplit(url).hostname,
        "published": meta.date if meta else None,
        "description": meta.description if meta else None,
    }


def _clean_form_lines(visible_text: str) -> list[str]:
    out: list[str] = []
    for raw in visible_text.replace("\ufeff", "").splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if not line:
            continue
        low = line.lower()
        if low in FORM_NOISE_EXACT or any(low.startswith(p) for p in FORM_NOISE_PREFIXES):
            continue
        if out and out[-1] == line:
            continue
        out.append(line)
    return out


def form_snapshot(title: str, visible_text: str) -> str:
    """Снимок формы: видимый текст отрисованной формы без интерфейсного шума (Войти / Яндекс Формы)."""
    clean_title, html, _ = build_form_snapshot(title, visible_text)
    return html


def build_form_snapshot(title: str, visible_text: str) -> tuple[str, str, str]:
    """Возвращает (осмысленный заголовок формы, упрощённый HTML, чистый текст)."""
    lines = _clean_form_lines(visible_text)
    clean_title = (title or "").replace("\ufeff", "").strip()
    generic = clean_title.lower() in ("", "яндекс формы", "yandex forms", "google формы", "google forms", "форма")
    if generic and lines:
        clean_title = lines[0][:180]
    body_lines = lines[1:] if (lines and lines[0].lower() == clean_title.lower()) else lines
    html = f"<h2>{escape(clean_title or 'Форма')}</h2>" + "".join(f"<p>{escape(line)}</p>" for line in body_lines)
    plain = "\n".join([clean_title, *body_lines]).strip()
    return clean_title or "Форма", html, plain


def _title_tag(html: str) -> str | None:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    return unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else None


@asynccontextmanager
async def open_resolver(settings, session, transport=None, retry_delay: float = 2.0, render: Render | None = None):
    browser = _Browser() if render is None and transport is None else None
    render = render or (browser.render if browser else None)
    max_file_bytes = min(int(getattr(settings, "download_max_mb", 100) or 100) * 1024 * 1024, MAX_FILE_BYTES_CAP)
    async with httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(30, connect=10, read=60),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Accept-Language": "ru,en;q=0.8"},
    ) as http:
        src = HttpSource(http, retries=1, retry_delay=retry_delay)

        async def resolve(sync: ArtifactSync, url: str, origin: Origin) -> None:
            reason = nothing_to_copy(url)
            if reason:
                raise NotARecording(f"нечего копировать: {reason}")
            canon = canonical_url(url)

            # Публичные Google Таблицы скачиваем напрямую как чистый XLSX вместо 60 КБ пустой HTML-сетки
            gsheet_xlsx = google_sheet_export_url(canon)
            if gsheet_xlsx:
                try:
                    g_resp = await src.request("GET", gsheet_xlsx)
                    g_ctype = g_resp.headers.get("content-type", "").split(";")[0].strip().lower()
                    if "spreadsheet" in g_ctype or "excel" in g_ctype or "octet-stream" in g_ctype:
                        if len(g_resp.content) <= max_file_bytes:
                            await _file(sync, canon, origin, g_resp, g_ctype, default_name="Таблица.xlsx")
                            return
                except Exception:
                    pass  # закрытая таблица — пойдём обычным путём (где сработает детектор логина)

            request_error = None
            resp = None
            try:
                resp = await src.request("GET", canon)
            except httpx.InvalidURL as exc:
                raise NotARecording(f"адрес с ошибкой: {exc}") from exc
            except Forbidden as exc:
                # На 403 пробуем браузер (если включён) — некоторые сайты (INCOSE/MITRE) режут только curl/httpx
                if render is not None and "403" in str(exc):
                    request_error = str(exc)
                else:
                    raise NoAccess(f"страница закрыта или удалена ({exc})") from exc
            except HttpError as exc:
                if render is None or str(exc).startswith(NETWORK_ERRORS):
                    raise RuntimeError(f"сайт не ответил: {exc}") from exc
                resp, request_error = None, str(exc)

            if resp is not None and getattr(resp, "url", None):
                resp_canon = canonical_url(str(resp.url))
                final_url = resp_canon if unquote(resp_canon) != unquote(canon) else canon
            else:
                final_url = canon
            ctype = (resp.headers.get("content-type", "") if resp is not None else "text/html").split(";")[0].strip().lower()
            is_html = ctype in ("text/html", "application/xhtml+xml", "")

            if resp is not None:
                limit = MAX_BYTES if is_html else max_file_bytes
                if len(resp.content) > limit:
                    raise NoAccess(f"слишком большой ответ: {len(resp.content) // 1024 // 1024} МБ")
                if not is_html:
                    await _file(sync, final_url, origin, resp, ctype)
                    return

            await _page(sync, final_url, origin, resp.text if resp is not None else "", render, request_error)

        try:
            yield resolve
        finally:
            if browser:
                await browser.close()


async def _file(
    sync: ArtifactSync,
    url: str,
    origin: Origin,
    resp: httpx.Response,
    ctype: str,
    *,
    default_name: str = "файл",
) -> None:
    """Файл по прямой ссылке: имя из Content-Disposition или из адреса."""
    disposition = resp.headers.get("content-disposition", "")
    m = re.search(r"filename\*=UTF-8''([^;]+)|filename=\"?([^\";]+)", disposition)
    name = unquote(m.group(1) or m.group(2)) if m else unquote(PurePosixPath(urlsplit(url).path).name) or default_name
    if "." not in name:
        name += mimetypes.guess_extension(ctype) or ""
    data = resp.content

    async def save(target: Path) -> None:
        target.write_bytes(data)

    rf = RemoteFile(
        f"web:{url}", name, url, mime=ctype or None, size=len(data),
        sha256=hashlib.sha256(data).hexdigest(), meta={"web": {"url": url, "kind": "file"}},
    )
    await sync.file(rf, origin, save)


async def _page(
    sync: ArtifactSync,
    url: str,
    origin: Origin,
    html: str,
    render: Render | None,
    request_error: str | None = None,
) -> None:
    form = is_form(url)
    page = article(html, url) if html else None
    rendered = False
    final_url = url
    need_browser = form or page is None or len(page["text"]) < MIN_TEXT or bool(
        page and detect_garbage_page(page["title"], page["text"], url)
    )
    if need_browser and render is not None:
        try:
            res = await render(url)
            if len(res) == 3:
                html2, visible, rendered_url = res  # type: ignore[misc]
                if rendered_url:
                    final_url = canonical_url(rendered_url)
            else:
                html2, visible = res  # type: ignore[misc]
        except Exception as exc:
            if page is None:
                if request_error and "403" in request_error:
                    raise NoAccess(f"страница закрыта ({request_error})") from exc
                raise RuntimeError(
                    f"сайт не ответил. Запрос: {request_error or 'пустой ответ'}; браузер: {type(exc).__name__}: {exc}"[:500]
                ) from exc
        else:
            rendered = True
            page2 = article(html2, final_url)
            if form:
                f_title, f_html, f_text = build_form_snapshot(page2["title"], visible)
                page2["title"] = f_title
                page2["html"] = f_html
                page2["text"] = f_text
            elif len(page2["text"]) < MIN_TEXT and len(visible) > len(page2["text"]):
                clean_lines = [
                    line.strip()
                    for line in visible.replace("\ufeff", "").splitlines()
                    if line.strip() and not NOISE_LINES_RE.match(line.strip()) and not _looks_like_json_dump(line.strip())
                ]
                page2["html"] = "".join(f"<p>{escape(line)}</p>" for line in clean_lines)
                page2["text"] = "\n".join(clean_lines)
            if page is None or detect_garbage_page(page["title"], page["text"], url) or len(page2["text"]) >= len(page["text"]):
                page = page2

    if page is None or not page["text"].strip():
        raise NoAccess("на странице нет текста")

    garbage = detect_garbage_page(page["title"], page["text"], final_url)
    if garbage:
        raise NoAccess(garbage)

    body_html = simplify_article_html(page["html"], final_url) if not form else (sanitize_html(page["html"]) or "")
    content = (body_html or f"<p>{escape(page['text'])}</p>").encode("utf-8")

    async def save(target: Path) -> None:
        target.write_bytes(content)

    # Для ключа используем канонический URL (сохраняем совместимость для форм и обычных страниц)
    key_url = canonical_url(url if form else final_url)
    meta = {
        "web": {
            "url": key_url,
            "kind": "form" if form else "page",
            "site": page["site"],
            "title": page["title"],
            "published": page["published"],
            "description": page["description"],
            "rendered": rendered,
        }
    }
    rf = RemoteFile(
        f"web:{key_url}", page["title"][:300], key_url, mime="text/html", size=len(content),
        sha256=hashlib.sha256(content).hexdigest(), meta=meta,
    )
    art = await sync.file(rf, origin, save)
    art.meta_json = {**(art.meta_json or {}), **meta}


class _Browser:
    """Браузер без окна на весь прогон: открывается при первой странице, которой он нужен."""

    def __init__(self):
        self._pw = None
        self._browser = None
        self._context = None

    async def render(self, url: str) -> tuple[str, str, str]:
        if self._context is None:
            from playwright.async_api import async_playwright

            from monitor.browser_login import launch

            self._pw = await async_playwright().start()
            self._browser, self._context = await launch(self._pw, headless=True)
        page = await self._context.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            try:
                await page.wait_for_load_state("networkidle", timeout=8_000)
            except Exception:
                pass  # SPA с аналитикой/трекерами может не замолкать — даём короткую паузу и снимаем
            await page.wait_for_timeout(1200)
            return await page.content(), await page.inner_text("body"), page.url
        finally:
            await page.close()

    async def close(self) -> None:
        if self._context is not None:
            await (self._browser.close() if self._browser else self._context.close())
        if self._pw is not None:
            await self._pw.stop()


def _dedup_url_key(url: str) -> str:
    """Ключ дедупликации без схемы (http/https), без www. и без хвостового слеша."""
    c = canonical_url(url)
    p = urlsplit(c)
    host = (p.hostname or "").lower().removeprefix("www.")
    path = p.path.rstrip("/")
    return f"{host}{path}?{p.query}" if p.query else f"{host}{path}"


def _clean_active_web_artifacts(s: Session, store: BlobStore) -> tuple[int, int]:
    """Удаляет мусорные веб-артефакты и склеивает дубли (по URL, блобу и идентичному тексту), сохраняя свежие."""
    removed_garbage = 0
    removed_dupes = 0
    now = datetime.now(UTC)

    # Идём от новых к старым: свежеперепарсенный чистый артефакт имеет приоритет над старым
    web_arts = [
        a
        for a in s.scalars(select(Artifact).where(Artifact.removed_at.is_(None)).order_by(Artifact.id.desc()))
        if (a.meta_json or {}).get("web")
    ]
    seen_url: dict[str, Artifact] = {}
    seen_blob: dict[int, Artifact] = {}
    seen_text: dict[str, Artifact] = {}

    def _merge_dupe(dupe: Artifact, keeper: Artifact) -> None:
        nonlocal removed_dupes
        existing = {
            (src.source_id, src.item_id, src.link_id)
            for src in s.scalars(select(ArtifactSource).where(ArtifactSource.artifact_id == keeper.id))
        }
        for src in s.scalars(select(ArtifactSource).where(ArtifactSource.artifact_id == dupe.id)):
            sig = (src.source_id, src.item_id, src.link_id)
            if sig not in existing:
                src.artifact_id = keeper.id
                existing.add(sig)
        s.execute(delete(Chunk).where(Chunk.artifact_id == dupe.id))
        dupe.removed_at = now
        removed_dupes += 1

    for a in web_arts:
        w = (a.meta_json or {}).get("web") or {}
        url = str(w.get("url") or a.url or "")
        kind = w.get("kind")

        if kind == "file":
            ukey = _dedup_url_key(url)
            if ukey in seen_url:
                _merge_dupe(a, seen_url[ukey])
            else:
                seen_url[ukey] = a
            continue

        chunks = list(s.scalars(select(Chunk).where(Chunk.artifact_id == a.id).order_by(Chunk.position)))
        full_text = "\n".join((c.text or "") for c in chunks)
        blob = s.get(Blob, a.blob_id) if a.blob_id else None
        html_raw = ""
        if blob is not None:
            p = store.path_for(blob.sha256)
            if p.exists():
                html_raw = p.read_text(encoding="utf-8", errors="replace")

        title_l = (a.title or "").strip().lower()
        is_garbage = (
            bool(nothing_to_copy(url))
            or classify(url) != "other"
            or title_l in ("яндекс формы", "yandex forms")
            or bool(detect_garbage_page(a.title or "", full_text or html_raw, url))
            or _looks_like_json_dump(full_text[:2000])
            or _looks_like_json_dump(html_raw[:2000])
            or bool(google_sheet_export_url(url))  # старую 60 КБ HTML-таблицу заменим чистым XLSX
        )
        if is_garbage:
            s.execute(delete(Chunk).where(Chunk.artifact_id == a.id))
            a.removed_at = now
            removed_garbage += 1
            continue

        ukey = _dedup_url_key(url)
        if ukey in seen_url:
            _merge_dupe(a, seen_url[ukey])
            continue
        if a.blob_id is not None and a.blob_id in seen_blob:
            _merge_dupe(a, seen_blob[a.blob_id])
            continue
        norm_txt = re.sub(r"\s+", " ", full_text).strip().lower()
        txt_hash = hashlib.sha256(norm_txt.encode("utf-8")).hexdigest() if len(norm_txt) >= 180 else ""
        if txt_hash and txt_hash in seen_text:
            _merge_dupe(a, seen_text[txt_hash])
            continue

        seen_url[ukey] = a
        if a.blob_id is not None:
            seen_blob[a.blob_id] = a
        if txt_hash:
            seen_text[txt_hash] = a

        canon = canonical_url(url)
        new_key = f"web:{canon}"
        if a.external_key != new_key:
            conflict = s.scalar(select(Artifact).where(Artifact.external_key == new_key, Artifact.id != a.id))
            if conflict is None:
                a.external_key = new_key
                a.url = canon

    return removed_garbage, removed_dupes


async def cleanup_and_reparse_web(
    session_factory: sessionmaker[Session],
    settings,
    *,
    reparse: bool = True,
) -> dict[str, Any]:
    """Очищает старые мусорные веб-артефакты и дубли, переклассифицирует видео-ссылки и перепарсивает веб-страницы."""
    from monitor.normalize.run import normalize_pending
    from monitor.resolvers import resolve_links

    store = BlobStore(settings.blobs_dir)
    removed_garbage = 0
    removed_dupes = 0
    reclassified_video = 0
    skipped_bad = 0
    reset_links = 0

    with session_factory() as s:
        # 1. Переклассифицируем видео ВК / Яндекс.Видео и отсекаем битые хосты без домена
        for link in s.scalars(select(Link).where(Link.kind == "other")):
            new_kind = classify(link.url)
            if new_kind != "other":
                link.kind = new_kind
                link.status = "new"
                link.error = None
                reclassified_video += 1
                continue
            reason = nothing_to_copy(link.url)
            if reason:
                link.status = "skipped"
                link.error = f"нечего копировать: {reason}"
                skipped_bad += 1
                continue
            # Сбрасываем старые проблемные и все веб-ссылки для чистого перепарсинга (включая старые PDF > 5 МБ)
            if reparse and link.status in ("resolved", "no_access", "failed", "skipped"):
                link.status = "new"
                link.error = None
                reset_links += 1

        # 2. Первичная очистка мусора и дублей
        g1, d1 = _clean_active_web_artifacts(s, store)
        removed_garbage += g1
        removed_dupes += d1
        s.commit()

    resolve_report = None
    norm_stats = None
    if reparse:
        resolve_report = await resolve_links("other", session_factory, settings)
        norm_stats = normalize_pending(session_factory, settings)
        # 3. Пост-очистка и дедупликация редиректов / одинаковых SPA-страниц после перепарсинга
        with session_factory() as s:
            g2, d2 = _clean_active_web_artifacts(s, store)
            removed_garbage += g2
            removed_dupes += d2
            s.commit()

    return {
        "removed_garbage": removed_garbage,
        "removed_dupes": removed_dupes,
        "reclassified_video": reclassified_video,
        "skipped_bad": skipped_bad,
        "reset_links": reset_links,
        "resolved": resolve_report.links if resolve_report else {},
        "normalized": norm_stats.statuses if norm_stats else {},
    }
