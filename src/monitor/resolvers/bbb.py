"""BigBlueButton: записи пар по ссылкам на просмотр. Записи публичные, вход не нужен.

Ссылки двух видов ведут на одну запись: /playback/presentation/2.3/<recordId> и
/playback/video/<recordId>/. Запись становится папкой-документом с метаданными встречи,
внутри полное видео со слайдами и слайды с их текстом и временем показа.
"""

import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

import httpx

from monitor.artifacts import ArtifactSync, Origin, Recording, RemoteFile
from monitor.http import Forbidden, HttpSource
from monitor.resolvers.base import NoAccess, NotARecording

RECORD_ID = re.compile(r"[0-9a-f]{40}-\d{13}")
ROOM_PATHS = ("/rooms/", "/b/", "/html5client", "/bigbluebutton/api/join")
# Полное видео со слайдами; если его нет, то камера со звуком и демонстрация экрана
FULL_VIDEO = ("playback/video/{r}/video-0.m4v", "video/mp4")
PARTS = (
    ("presentation/{r}/video/webcams.mp4", "video/mp4"),
    ("presentation/{r}/video/webcams.webm", "video/webm"),
    ("presentation/{r}/deskshare/deskshare.mp4", "video/mp4"),
    ("presentation/{r}/deskshare/deskshare.webm", "video/webm"),
)


def parse_link(url: str) -> tuple[str, str]:
    """(хост, recordId). Ссылка на комнату встречи — NotARecording."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    found = RECORD_ID.search(parts.path) or RECORD_ID.search(" ".join(sum(parse_qs(parts.query).values(), [])))
    if found:
        return host, found.group(0)
    if parts.path.startswith(ROOM_PATHS) or parts.path.rstrip("/") == "":
        raise NotARecording("ссылка на комнату встречи, а не на запись")
    raise NotARecording("в ссылке нет идентификатора записи BBB")


def parse_metadata(xml: str) -> dict:
    root = ElementTree.fromstring(xml)
    meeting = root.find("meeting")
    start = int(root.findtext("start_time") or 0)
    end = int(root.findtext("end_time") or 0)
    return {
        "name": (meeting.get("name") if meeting is not None else None) or root.findtext("meta/meetingName") or "",
        "published": (root.findtext("published") or "true").strip().lower() == "true",
        "start": datetime.fromtimestamp(start / 1000, UTC) if start else None,
        "end": datetime.fromtimestamp(end / 1000, UTC) if end else None,
        "duration_s": round((end - start) / 1000) if start and end else None,
        "participants": int(root.findtext("participants") or 0) or None,
    }


def parse_slides(svg: str) -> list[dict]:
    """Слайды из shapes.svg: путь картинки, путь текста и все интервалы показа на записи (в секундах)."""
    slides: dict[str, dict] = {}
    for tag in re.findall(r"<image\b[^>]*>", svg):
        attrs = dict(re.findall(r'([\w:]+)="([^"]*)"', tag))
        href = attrs.get("xlink:href") or attrs.get("href")
        if not href or "deskshare" in href:
            continue
        slide = slides.setdefault(href, {"href": href, "text": attrs.get("text"), "shown": []})
        if attrs.get("in") is not None:
            slide["shown"].append([float(attrs["in"]), float(attrs.get("out") or attrs["in"])])
    return list(slides.values())


@asynccontextmanager
async def open_resolver(settings, session, transport=None, retry_delay: float = 2.0):
    # Видео на сотни мегабайт: долгий таймаут чтения, обрыв повторяется
    async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(60, read=300)) as http:
        src = HttpSource(http, retry_delay=retry_delay)

        async def resolve(sync: ArtifactSync, url: str, origin: Origin) -> None:
            host, rid = parse_link(url)
            base = f"https://{host}"
            try:
                meta = parse_metadata(await src.get_text(f"{base}/presentation/{rid}/metadata.xml"))
            except Forbidden as exc:
                raise NoAccess("запись удалена или закрыта") from exc
            if not meta["published"]:
                raise NoAccess("запись снята с публикации")

            folder = RemoteFile(
                external_key=f"bbb:{host}:{rid}",
                title=meta["name"] or rid,
                path="/",
                is_folder=True,
                modified_at=meta["end"],
                meta={
                    "start": meta["start"].isoformat() if meta["start"] else None,
                    "end": meta["end"].isoformat() if meta["end"] else None,
                    "duration_s": meta["duration_s"],
                    "participants": meta["participants"],
                    "playback": f"{base}/playback/presentation/2.3/{rid}",
                },
            )
            files = await _videos(src, base, host, rid, meta["end"])
            files += await _slides(src, base, host, rid, meta["end"])
            await sync.bundle(folder, files, origin,
                              recording=Recording(meta["start"], meta["end"], meta["duration_s"]))

        yield resolve


async def _videos(src: HttpSource, base: str, host: str, rid: str, modified) -> list:
    found = []
    for pattern, mime in (FULL_VIDEO, *PARTS):
        path = pattern.format(r=rid)
        exists, size = await _probe(src, f"{base}/{path}")
        if not exists:
            continue
        name = Path(path).name
        found.append((RemoteFile(f"bbb:{host}:{rid}:{name}", name, f"/{name}", mime=mime, size=size,
                                 modified_at=modified), _download(src, f"{base}/{path}")))
        if pattern == FULL_VIDEO[0]:
            break  # полное видео уже содержит и камеру, и слайды
    return found


async def _slides(src: HttpSource, base: str, host: str, rid: str, modified) -> list:
    try:
        svg = await src.get_text(f"{base}/presentation/{rid}/shapes.svg")
    except Forbidden:
        return []
    files = []
    for n, slide in enumerate(parse_slides(svg), start=1):
        ext = Path(slide["href"]).suffix or ".svg"
        meta = {"slide": n, "shown": slide["shown"]}
        files.append((RemoteFile(f"bbb:{host}:{rid}:{slide['href']}", f"Слайд {n}{ext}", f"/slides/{n}{ext}",
                                 modified_at=modified, meta=meta), _download(src, f"{base}/presentation/{rid}/{slide['href']}")))
        if slide["text"]:
            # Текст слайда маленький: берём сразу и пропускаем, если его нет
            try:
                text = await src.get_text(f"{base}/presentation/{rid}/{slide['text']}")
            except Forbidden:
                continue
            if text.strip():
                files.append((RemoteFile(f"bbb:{host}:{rid}:{slide['text']}", f"Слайд {n}.txt", f"/slides/{n}.txt",
                                         mime="text/plain", modified_at=modified, meta=meta), _write(text)))
    return files


async def _probe(src: HttpSource, url: str) -> tuple[bool, int | None]:
    """(файл есть, размер). Страница HTML вместо видео значит, что файла нет."""
    try:
        resp = await src.request("HEAD", url, follow_redirects=True)
    except Forbidden:
        return False, None
    if resp.headers.get("content-type", "").startswith("text/html"):
        return False, None
    length = resp.headers.get("content-length")
    return True, int(length) if length else None


def _download(src: HttpSource, url: str):
    async def download(target: Path) -> None:
        await src.download(url, target)

    return download


def _write(text: str):
    async def write(target: Path) -> None:
        target.write_text(text, encoding="utf-8")

    return write
