"""HTML (описания заданий, объявления, страницы курса) → обычный текст и список ссылок."""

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
        href = dict(attrs).get("href") if tag == "a" else None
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
