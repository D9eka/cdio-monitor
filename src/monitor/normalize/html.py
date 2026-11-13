"""HTML (описания заданий, объявления, страницы курса) → обычный текст и список ссылок; очистка разметки для показа."""

import re
from html import unescape
from html.parser import HTMLParser

_BLOCK = {"p", "div", "br", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "blockquote"}
_SKIP = {"script", "style"}


class _Extractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.urls: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP:
            self._skip += 1
        elif tag in _BLOCK:
            self.parts.append("\n")
        elif tag == "li":
            self.parts.append("\n- ")  # пункты списка подряд, без пустых строк между ними
        attrs_map = dict(attrs)
        # Картинки в тексте задания тоже ссылки: так резолвер скачает их и пост покажет их у нас
        href = attrs_map.get("href") if tag == "a" else attrs_map.get("src") if tag == "img" else None
        # В eLearn встречается href с двумя адресами через пробел: делим
        for part in (href or "").split():
            if part.startswith(("http://", "https://")):
                self.urls.append(part)

    def handle_endtag(self, tag):
        if tag in _SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in ("ul", "ol"):
            self.parts.append("\n\n")  # после списка абзац
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str | None) -> tuple[str, list[str]]:
    """Текст без разметки (абзацы сохраняются) и ссылки из <a href> в порядке появления."""
    if not html:
        return "", []
    parser = _Extractor()
    parser.feed(html)
    parser.close()
    text = unescape("".join(parser.parts)).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, list(dict.fromkeys(parser.urls))


# Что остаётся от разметки поста при показе на сайте: оформление текста, ссылки, картинки, таблицы.
# Скрипты, стили, формы и обработчики событий вырезаются, адреса — только http(s) и наши относительные
ALLOWED_TAGS = {
    "p", "br", "div", "span", "h1", "h2", "h3", "h4", "h5", "h6", "b", "strong", "i", "em", "u", "s", "del", "ins",
    "sub", "sup", "mark", "small", "a", "ul", "ol", "li", "blockquote", "pre", "code", "hr", "img",
    "table", "thead", "tbody", "tfoot", "tr", "td", "th", "caption", "figure", "figcaption", "details", "summary",
}
ALLOWED_ATTRS = {"a": {"href", "title"}, "img": {"src", "alt", "title"}, "td": {"colspan", "rowspan"}, "th": {"colspan", "rowspan"}}


def sanitize_html(html: str | None) -> str | None:
    """Безопасная для показа разметка поста; пустая — None."""
    if not html or not html.strip():
        return None
    import nh3

    clean = nh3.clean(html, tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRS, url_schemes={"http", "https", "mailto"},
                      link_rel="noopener noreferrer")
    return clean.strip() or None
