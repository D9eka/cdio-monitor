"""Готовая расшифровка записей Контур.Толка (speechcore.kontur.host).

Данные страница расшифровки получает только у вошедшего в Контур пользователя (с CSRF-токеном).
Поэтому вход — ваш, в окне браузера с постоянным профилем (`monitor tolk login`), а чтение — та же
страница в этом профиле без окна: программа слушает ответы, которые страница сама получает, и
берёт из них расшифровку. Токены и защиту не обходим: если страница данных не получила, их нет.

Формат ответа Контура не документирован, поэтому разбор — по форме данных (список фраз со временем),
а сырой ответ сохраняется в хранилище: если разбор ошибётся, его можно повторить без новой загрузки.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.artifacts import recording_info
from monitor.config import Settings
from monitor.models import Artifact
from monitor.storage import BlobStore
from monitor.transcribe.engine import Segment
from monitor.transcribe.run import mark_transcript, save_transcript, transcript_of

log = logging.getLogger(__name__)

SPEECH_HOST = "speechcore.kontur.host"
TEXT_KEYS = ("text", "phrase", "value", "content", "sentence", "transcript", "words")
START_KEYS = ("start", "startTime", "start_time", "begin", "from", "offset", "startMs", "startOffset", "timeStart")
END_KEYS = ("end", "endTime", "end_time", "finish", "to", "endMs", "endOffset", "timeEnd")


def profile_dir(settings: Settings) -> Path:
    # Профиль браузера с сессией Контура: как пароль, лежит в data/ и в git не попадает
    return settings.data_dir / "browser" / "kontur"


def tolk_recordings(session: Session, only_missing: bool = True) -> list[Artifact]:
    result = []
    for folder in session.scalars(select(Artifact).where(Artifact.kind == "folder", Artifact.removed_at.is_(None))):
        url = (folder.meta_json or {}).get("transcription_url")
        if url and recording_info(folder) is not None:
            if only_missing and transcript_of(folder).get("source") == "kontur" and transcript_of(folder).get("status") == "ok":
                continue
            result.append(folder)
    return result


# --- разбор ответа ---


def parse_kontur(data: Any) -> list[Segment]:
    """Ищет в JSON самый длинный список фраз со временем и превращает его в сегменты."""
    best: list[Segment] = []
    for candidate in _lists(data):
        segments = [s for s in (_segment(x) for x in candidate) if s is not None]
        # Миллисекунды или секунды — решаем по всему списку: время больше 6 часов в секундах не бывает
        if segments and (any(k.endswith("Ms") for x in candidate for k in x) or max(s.start for s in segments) > 6 * 3600):
            segments = [Segment(s.start / 1000, s.end / 1000, s.text) for s in segments]
        if len(segments) > len(best):
            best = segments
    best.sort(key=lambda s: s.start)
    return best


def _lists(node: Any):
    if isinstance(node, list):
        if node and all(isinstance(x, dict) for x in node):
            yield node
        for x in node:
            yield from _lists(x)
    elif isinstance(node, dict):
        for value in node.values():
            yield from _lists(value)


def _segment(x: dict) -> Segment | None:
    text = next((x[k] for k in TEXT_KEYS if isinstance(x.get(k), str) and x[k].strip()), None)
    if text is None and isinstance(x.get("words"), list):  # фраза как список слов
        text = " ".join(str(w.get("text") or w.get("word") or "") for w in x["words"] if isinstance(w, dict)).strip()
    start = next((_seconds(x[k]) for k in START_KEYS if k in x and _seconds(x[k]) is not None), None)
    if not text or start is None:
        return None
    end = next((_seconds(x[k]) for k in END_KEYS if k in x and _seconds(x[k]) is not None), None)
    return Segment(start, end if end is not None and end >= start else start, text.strip())


def _seconds(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        m = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:[.,]\d+)?)", value.strip())
        if m:
            return int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + float(m.group(3).replace(",", "."))
        m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?", value.strip())  # ISO 8601: PT1H2M3.5S
        if m and any(m.groups()):
            return int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + float(m.group(3) or 0)
        try:
            return float(value)
        except ValueError:
            return None
    return None


# --- загрузка через страницу Контура ---


@dataclass
class KonturReport:
    imported: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    need_login: bool = False


async def fetch_transcripts(session: Session, settings: Settings, channel: str = "auto",
                            timeout_s: float = 60) -> KonturReport:
    """Открывает страницы расшифровок в профиле Контура (без окна) и сохраняет то, что они получили."""
    from playwright.async_api import async_playwright

    from monitor.browser_login import launch

    report = KonturReport()
    store = BlobStore(settings.blobs_dir)
    folders = tolk_recordings(session)
    if not folders:
        return report
    async with async_playwright() as p:
        _, context = await launch(p, channel, headless=True, user_data_dir=profile_dir(settings))
        try:
            for folder in folders:
                url = folder.meta_json["transcription_url"]
                page = await context.new_page()
                answers: list[Any] = []

                async def keep(resp, answers=answers):
                    if urlsplit(resp.url).hostname == SPEECH_HOST and "json" in resp.headers.get("content-type", ""):
                        try:
                            answers.append(await resp.json())
                        except Exception:
                            pass

                page.on("response", keep)
                try:
                    await page.goto(url, wait_until="networkidle", timeout=timeout_s * 1000)
                except Exception as exc:
                    log.warning("Контур: %s не открылся: %s", url, exc)
                final_host = urlsplit(page.url).hostname or ""
                await page.close()

                segments = max((parse_kontur(a) for a in answers), key=len, default=[])
                if not segments:
                    if final_host != SPEECH_HOST or not answers:
                        report.need_login = True  # увело на вход или данных не дали
                    mark_transcript(folder, "no_access", "Контур не отдал расшифровку: войдите (monitor tolk login)",
                                    source="kontur")
                    report.problems.append(folder.title or url)
                    session.commit()
                    continue
                raw = json.dumps(answers, ensure_ascii=False).encode("utf-8")
                raw_sha, _ = store.put_bytes(raw)  # сырой ответ: разбор можно повторить без загрузки
                transcript = save_transcript(session, folder, segments, "kontur", None, "Контур.Толк")
                _set_raw(folder, transcript, raw_sha)
                session.commit()
                report.imported.append(folder.title or url)
        finally:
            await context.close()
    return report


def _set_raw(folder: Artifact, transcript: dict, raw_sha: str) -> None:
    meta = folder.meta_json or {}
    rec = meta.get("recording") or {}
    folder.meta_json = {**meta, "recording": {**rec, "transcript": {**transcript, "raw_sha": raw_sha}}}


async def login(settings: Settings, start_url: str, channel: str = "auto") -> None:
    """Окно браузера с постоянным профилем на странице расшифровки: войдите в Контур и закройте окно."""
    from monitor.browser_login import wait_until_closed

    await wait_until_closed(start_url, profile_dir(settings), channel)
