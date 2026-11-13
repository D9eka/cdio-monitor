"""Видео по ссылке (YouTube, RuTube, VK Видео…): карточка сразу, само видео — по просьбе.

Раскрытие ссылки берёт у yt-dlp только сведения: название, автор, дата, длительность, описание,
превью и субтитры сайта. Видео становится записью (meta.recording без времени начала, чтобы не
привязаться к паре расписания) и открывается в нашем плеере. Субтитры сайта сохраняются как
расшифровка с пометкой source="site_subtitles": доверия им меньше, наш Whisper заменит их,
когда будет скачана копия.

Копия видео скачивается только по просьбе (кнопка на сайте, позже решение LLM): queue_copy ставит
в очередь, save_queued качает по одному. Только публичное: закрытое и платное не качается.
"""

import asyncio
import hashlib
import json
import logging
import re
import shutil
import tempfile
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from monitor.artifacts import ArtifactSync, Origin, Recording, RemoteFile, local_copy, recording_info
from monitor.config import Settings
from monitor.http import Forbidden, HttpSource
from monitor.models import Artifact, ArtifactSource
from monitor.resolvers.base import NoAccess, NotARecording
from monitor.transcribe.engine import Segment
from monitor.transcribe.run import save_transcript, transcript_of

log = logging.getLogger(__name__)

SOURCE = "site_subtitles"  # расшифровка с сайта видео: временная, Whisper её заменит
MAX_HEIGHT = 720

Extract = Callable[[str], dict]  # сведения yt-dlp без скачивания
Download = Callable[[str, Path, int], Path]  # (адрес, папка, лимит байт) → скачанный файл


def ytdlp_info(url: str) -> dict:
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True, "logger": _Quiet(),
            "socket_timeout": 30}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.sanitize_info(ydl.extract_info(url, download=False))
    except yt_dlp.utils.DownloadError as exc:
        raise _error(exc) from exc


def ytdlp_download(url: str, folder: Path, max_bytes: int) -> Path:
    """Скачивает видео не выше 720p, сначала один файл с картинкой и звуком (ffmpeg не нужен)."""
    import yt_dlp

    opts = {
        "quiet": True, "no_warnings": True, "noplaylist": True, "max_filesize": max_bytes,
        "format": f"best[height<={MAX_HEIGHT}][ext=mp4]/best[height<={MAX_HEIGHT}]/best",
        "outtmpl": str(folder / "video.%(ext)s"), "logger": _Quiet(), "socket_timeout": 60,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            return Path(ydl.prepare_filename(info))
    except yt_dlp.utils.DownloadError as exc:
        raise _error(exc) from exc


def _error(exc: Exception) -> Exception:
    """Сеть подвела (таймаут) — обычная ошибка, следующий прогон повторит; иначе видео закрыто или удалено."""
    text = _short(exc)
    if re.search(r"timed out|TransportError|Connection|Temporary failure", text, re.I):
        return RuntimeError(text)
    return NoAccess(text)


class _Quiet:
    """yt-dlp пишет в наш журнал, а не в консоль."""

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        log.debug("yt-dlp: %s", msg)

    def error(self, msg):
        log.debug("yt-dlp: %s", msg)


def _short(exc: Exception) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).replace("ERROR: ", "")[:300]


# --- раскрытие ссылки ---


@asynccontextmanager
async def open_resolver(settings, session, transport=None, retry_delay: float = 2.0, extract: Extract | None = None):
    if extract is None:
        from monitor.connectors.vk import video_info, vk_token

        token = vk_token(session, settings)

        def extract(url: str) -> dict:
            # Видео ВК — сначала через API по ключу ВК: само VK Видео из этой сети часто не отвечает
            return (token and video_info(url, token)) or ytdlp_info(url)
    async with httpx.AsyncClient(transport=transport, timeout=60, follow_redirects=True) as http:
        src = HttpSource(http, retry_delay=retry_delay)

        async def resolve(sync: ArtifactSync, url: str, origin: Origin) -> None:
            info = await asyncio.to_thread(extract, url)
            if info.get("_type") == "playlist":
                entries = [e for e in info.get("entries") or [] if e]
                if not entries:
                    raise NotARecording("плейлист без видео")
                info = entries[0]
            await describe(sync, src, info, url, origin)

        yield resolve


async def describe(sync: ArtifactSync, src: HttpSource, info: dict, url: str, origin: Origin) -> Artifact:
    site = info.get("extractor_key") or info.get("extractor") or "video"
    key = f"video:{site.lower()}:{info['id']}"
    published = _date(info.get("upload_date"))
    folder = sync.folder(RemoteFile(key, info.get("title") or url, "/", is_folder=True, modified_at=published), origin)
    page = info.get("webpage_url") or url
    meta = folder.meta_json or {}
    folder.meta_json = {
        **meta,
        # Без времени начала: видео с сайта не должно привязаться к паре расписания
        "recording": {**(meta.get("recording") or {}), **Recording(None, None, _int(info.get("duration"))).as_meta()},
        "external_video": {"site": site, "url": page, "uploader": info.get("uploader") or info.get("channel"),
                           "published": published.isoformat() if published else None,
                           "description": (info.get("description") or "")[:5000], "language": info.get("language")},
        "playback": page,
    }

    thumb = info.get("thumbnail")
    if thumb:
        async def get_thumb(target: Path) -> None:
            await src.download(thumb, target)

        await sync.file(RemoteFile(f"{key}:thumbnail", "превью.jpg", "/thumbnail", mime="image/jpeg",
                                   meta={"thumbnail": True}), origin, get_thumb, parent=folder)

    current = transcript_of(folder)
    if current.get("source") in (None, SOURCE) or current.get("status") != "ok":
        picked = pick_subtitles(info)
        if picked:
            sub_url, ext, auto = picked
            sync.checkpoint()  # субтитры — ещё один запрос в сеть
            try:
                raw = await src.get_text(sub_url)
            except Forbidden:
                raw = ""
            segments = parse_json3(raw) if ext == "json3" else parse_vtt(raw)
            if segments:
                kind = "автоматические" if auto else "авторские"
                save_transcript(sync.session, folder, segments, SOURCE, None, f"субтитры {site} ({kind})")
    return folder


def pick_subtitles(info: dict) -> tuple[str, str, bool] | None:
    """(адрес, формат, автоматические ли): авторские русские, иначе любые авторские,
    иначе автоматические на языке самого видео (не машинный перевод)."""
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    lang = (info.get("language") or "").split("-")[0]
    for subs, is_auto, keys in (
        (manual, False, [k for k in manual if k.startswith("ru")] + [k for k in manual if not k.startswith("live")]),
        (auto, True, [k for k in auto if k.endswith("-orig")] + ([lang] if lang in auto else [])),
    ):
        for key in keys:
            formats = {f.get("ext"): f.get("url") for f in subs.get(key) or [] if f.get("url")}
            for ext in ("json3", "vtt"):
                if formats.get(ext):
                    return formats[ext], ext, is_auto
    return None


def parse_json3(raw: str) -> list[Segment]:
    """Субтитры YouTube json3: события с началом и длительностью в миллисекундах."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    segments = []
    for ev in data.get("events") or []:
        text = "".join(s.get("utf8", "") for s in ev.get("segs") or []).replace("\n", " ").strip()
        if text:
            start = ev.get("tStartMs", 0) / 1000
            segments.append(Segment(start, start + ev.get("dDurationMs", 0) / 1000, text))
    return segments


_CUE = re.compile(r"(\d+:)?(\d{1,2}):(\d{2})[.,](\d{3})\s+-->\s+(\d+:)?(\d{1,2}):(\d{2})[.,](\d{3})")


def parse_vtt(raw: str) -> list[Segment]:
    """WebVTT и SRT. Автоматические субтитры повторяют прошлую строку в следующей реплике — повторы убираются."""
    segments: list[Segment] = []
    seen: list[str] = []
    for block in re.split(r"\n\s*\n", raw.replace("\r\n", "\n")):
        lines = block.strip().split("\n")
        idx = next((i for i, line in enumerate(lines) if _CUE.search(line)), None)
        if idx is None:
            continue
        m = _CUE.search(lines[idx])
        start = _seconds(m.group(1), m.group(2), m.group(3), m.group(4))
        end = _seconds(m.group(5), m.group(6), m.group(7), m.group(8))
        new = []
        for line in lines[idx + 1:]:
            text = re.sub(r"<[^>]+>", "", line).strip()
            if text and text not in seen[-3:]:
                new.append(text)
                seen.append(text)
        if new:
            segments.append(Segment(start, end, " ".join(new)))
    return segments


def _seconds(h: str | None, m: str, s: str, ms: str) -> float:
    return int((h or "0:")[:-1] or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000


def _date(value: str | None) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y%m%d").replace(tzinfo=UTC) if value else None
    except ValueError:
        return None


def _int(value) -> int | None:
    return int(value) if isinstance(value, int | float) else None


# --- копия видео по просьбе ---


def is_external_video(art: Artifact) -> bool:
    return "external_video" in (art.meta_json or {}) and recording_info(art) is not None


def queue_copy(session: Session, folder: Artifact, by: str = "user", reason: str | None = None) -> dict:
    """Попросить копию видео: с сайта (by="user") или нейронка, когда решила, что видео нужно курсу (by="llm")."""
    if not is_external_video(folder):
        raise ValueError("это не видео по ссылке")
    save = (folder.meta_json or {}).get("save") or {}
    if save.get("status") in ("queued", "saving", "done"):
        return save
    save = {"status": "queued", "requested_at": datetime.now(UTC).isoformat(), "by": by}
    if reason:
        save["reason"] = reason
    folder.meta_json = {**(folder.meta_json or {}), "save": save}
    return save


def save_queued(session_factory: sessionmaker[Session], settings: Settings, limit: int | None = None,
                download: Download | None = None) -> dict[str, int]:
    """Скачивает видео из очереди по одному: свой временный каталог, перепаковка в mp4, документ-ребёнок записи."""
    download = download or ytdlp_download
    counts: dict[str, int] = {}
    with session_factory() as session:
        queued = [a.id for a in session.scalars(select(Artifact).where(Artifact.kind == "folder"))
                  if ((a.meta_json or {}).get("save") or {}).get("status") == "queued"]
    for i, folder_id in enumerate(queued):
        if limit is not None and i >= limit:
            break
        with session_factory() as session:
            folder = session.get(Artifact, folder_id)
            _set_save(folder, status="saving")
            session.commit()
            try:
                art = asyncio.run(_save_one(session, settings, folder, download))
                _set_save(folder, status="done", saved_at=datetime.now(UTC).isoformat(), video_id=art.id)
                status = "done"
            except Exception as exc:
                session.rollback()
                folder = session.get(Artifact, folder_id)
                log.warning("Копия видео %s не скачалась: %s", folder.title, exc)
                _set_save(folder, status="failed", error=f"{type(exc).__name__}: {exc}"[:500])
                status = "failed"
            session.commit()
            counts[status] = counts.get(status, 0) + 1
    return counts


async def _save_one(session: Session, settings: Settings, folder: Artifact, download: Download) -> Artifact:
    url = folder.meta_json["external_video"]["url"]
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="video-", dir=settings.tmp_dir))
    try:
        path = await asyncio.to_thread(download, url, tmp, settings.download_max_mb * 1024 * 1024)
        if needs_remux(path):
            path = remux_to_mp4(path, tmp / "video-remux.mp4")
        mime = "video/webm" if path.suffix == ".webm" else "video/mp4"
        sha = hashlib.sha256(path.read_bytes()).hexdigest() if path.stat().st_size < 64 * 1024 * 1024 else None
        place = session.scalar(select(ArtifactSource).where(ArtifactSource.artifact_id == folder.id).limit(1))
        origin = Origin(source_id=place.source_id, item_id=place.item_id, link_id=place.link_id, course_id=folder.course_id)
        sync = ArtifactSync(session, settings)
        art = await sync.file(RemoteFile(f"{folder.external_key}:video", f"video{path.suffix}", "/video", mime=mime,
                                         size=path.stat().st_size, sha256=sha, meta={"audio": True}),
                              origin, local_copy(path), parent=folder)
        if art.blob_id is None:
            raise RuntimeError(f"видео не сохранилось: {art.status}")
        return art
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def needs_remux(path: Path) -> bool:
    """HLS приходит потоком MPEG-TS (иногда даже с расширением .mp4): браузер его не играет."""
    import av

    if path.suffix.lower() in (".ts", ".m3u8"):
        return True
    try:
        with av.open(str(path)) as container:
            return "mpegts" in container.format.name
    except Exception:
        return False


def remux_to_mp4(src: Path, dst: Path) -> Path:
    """Перепаковка в mp4 без перекодирования: те же картинка и звук, контейнер, который играет браузер."""
    import av

    with av.open(str(src)) as inp, av.open(str(dst), "w", format="mp4") as out:
        mapping = {}
        for stream in inp.streams:
            if stream.type in ("video", "audio"):
                mapping[stream.index] = out.add_stream_from_template(stream)
        for packet in inp.demux(*[inp.streams[i] for i in mapping]):
            if packet.dts is None:
                continue
            packet.stream = mapping[packet.stream.index]
            out.mux(packet)
    return dst


def _set_save(folder: Artifact, **values) -> None:
    meta = folder.meta_json or {}
    folder.meta_json = {**meta, "save": {**(meta.get("save") or {}), **values}}
