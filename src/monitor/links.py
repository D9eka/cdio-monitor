"""Извлечение URL из текста и классификация по типу источника."""

import re
from collections.abc import Iterable
from urllib.parse import urlsplit

# URL со схемой или «голый» домен из известных (disk.yandex.ru/d/... без https://)
_URL_RE = re.compile(
    r"""(?:https?://|www\.)[^\s<>"'«»›]+"""
    r"""|\b(?:disk\.yandex\.(?:ru|com|kz)|yadi\.sk|disk\.360\.yandex\.ru|elearn\.urfu\.ru"""
    r"""|[\w-]+\.ktalk\.ru|youtu\.be|(?:www\.)?youtube\.com|rutube\.ru|vkvideo\.ru)/[^\s<>"'«»›]*""",
    re.IGNORECASE,
)

_TRAILING = ".,;:!?…—–-"
_PAIRS = {")": "(", "]": "[", "}": "{"}

YADISK_HOSTS = ("disk.yandex.ru", "disk.yandex.com", "disk.yandex.kz", "yadi.sk", "disk.360.yandex.ru")
ELEARN_HOSTS = ("elearn.urfu.ru",)
TOLK_SUFFIXES = (".ktalk.ru",)
VIDEO_HOSTS = (
    "youtube.com",
    "youtu.be",
    "rutube.ru",
    "vkvideo.ru",
    "plvideo.ru",
)
VIDEO_EXTENSIONS = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v")


def _trim(url: str) -> str:
    """Убирает хвостовую пунктуацию и непарные закрывающие скобки: «(см. https://x.ru/a)»."""
    while url:
        last = url[-1]
        if last in _TRAILING:
            url = url[:-1]
        elif last in _PAIRS and url.count(last) > url.count(_PAIRS[last]):
            url = url[:-1]
        else:
            break
    return url


def _normalize(url: str) -> str:
    if not re.match(r"https?://", url, re.IGNORECASE):
        url = "https://" + url
    return url


def extract_urls(text: str | None, extra: Iterable[str] = ()) -> list[str]:
    """Все URL из текста и дополнительного списка: без дублей, в порядке появления."""
    found: list[str] = []
    for m in _URL_RE.finditer(text or ""):
        found.append(_trim(m.group(0)))
    for value in extra:
        found.extend(_trim(v) for v in value.split())  # одно значение может нести несколько адресов

    seen: set[str] = set()
    result: list[str] = []
    for raw in found:
        if not raw:
            continue
        url = _normalize(raw.strip())
        if url not in seen:
            seen.add(url)
            result.append(url)
    return result


def _host_matches(host: str, domains: Iterable[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def classify(url: str) -> str:
    """kind ссылки: yadisk, elearn, bbb, tolk, video, other."""
    parts = urlsplit(_normalize(url))
    host = (parts.hostname or "").lower()
    path = parts.path.lower()

    if _host_matches(host, YADISK_HOSTS):
        return "yadisk"
    if _host_matches(host, ELEARN_HOSTS):
        return "elearn"
    if "bbb" in host.split(".")[0] or "bigbluebutton" in host or path.startswith(
        ("/playback/presentation", "/bigbluebutton/")
    ):
        return "bbb"
    if host.endswith(TOLK_SUFFIXES):
        return "tolk"
    if _host_matches(host, VIDEO_HOSTS):
        return "video"
    if _host_matches(host, ("vk.com", "vk.ru")) and ("/video" in path or "/clip" in path):
        return "video"
    if path.endswith(VIDEO_EXTENSIONS):
        return "video"
    return "other"
