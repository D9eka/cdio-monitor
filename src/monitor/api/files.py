"""Отдача файлов из хранилища с поддержкой HTTP Range: без неё видео пары на сотни мегабайт не перематывается."""

import mimetypes
import re
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.orm import Session

from monitor.api.deps import get_session, settings
from monitor.config import Settings
from monitor.models import Artifact, Blob
from monitor.storage import BlobStore

router = APIRouter()
CHUNK = 1024 * 1024


@router.get("/api/files/{artifact_id}")
def file(
    artifact_id: int,
    request: Request,
    download: bool = False,
    session: Session = Depends(get_session),
    cfg: Settings = Depends(settings),
):
    art = session.get(Artifact, artifact_id)
    blob = session.get(Blob, art.blob_id) if art is not None and art.blob_id else None
    if blob is None:
        raise HTTPException(404, "Файла нет или он ещё не скачан")
    path = BlobStore(cfg.blobs_dir).path_for(blob.sha256)
    if not path.exists():
        raise HTTPException(404, "Файл есть в БД, но отсутствует в хранилище")

    size = path.stat().st_size
    mime = art.mime or blob.mime or mimetypes.guess_type(art.title or "")[0] or "application/octet-stream"
    disposition = "attachment" if download else "inline"
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(art.title or 'file')}",
    }

    rng = request.headers.get("range")
    if not rng:
        return StreamingResponse(_read(path, 0, size - 1), media_type=mime, headers={**headers, "Content-Length": str(size)})

    m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    if m.group(1):
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
    else:  # bytes=-500: последние 500 байт
        start, end = max(0, size - int(m.group(2))), size - 1
    end = min(end, size - 1)
    if start > end or start >= size:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    return StreamingResponse(
        _read(path, start, end),
        status_code=206,
        media_type=mime,
        headers={**headers, "Content-Range": f"bytes {start}-{end}/{size}", "Content-Length": str(end - start + 1)},
    )


def _read(path: Path, start: int, end: int) -> Iterator[bytes]:
    with path.open("rb") as f:
        f.seek(start)
        left = end - start + 1
        while left > 0:
            block = f.read(min(CHUNK, left))
            if not block:
                break
            left -= len(block)
            yield block
