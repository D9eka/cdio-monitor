"""Пока автообновление качает файл, база свободна: сайт и другие задачи пишут без «database is locked»."""

import asyncio
import sqlite3

from sqlalchemy import select

from monitor.artifacts import ArtifactSync, Origin, RemoteFile
from monitor.config import Settings
from monitor.db import Base, make_engine, make_session_factory
from monitor.models import Artifact, Source
from monitor.sources_config import ensure_owner


def test_other_writer_not_blocked_during_download(tmp_path):
    db = tmp_path / "lock.db"
    engine = make_engine(f"sqlite:///{db.as_posix()}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    writes = []

    async def download(target):
        # Посреди скачивания пишет «сайт»: без ожидания, сразу ошибка, если запись кем-то занята
        other = sqlite3.connect(db, timeout=0)
        other.execute("PRAGMA busy_timeout=0")
        other.execute("UPDATE users SET role = 'student'")
        other.commit()
        other.close()
        writes.append("ok")
        target.write_bytes(b"content")

    with factory() as s:
        user = ensure_owner(s, None)
        src = Source(user_id=user.id, type="vk", name="ВК")
        s.add(src)
        s.flush()
        sync = ArtifactSync(s, settings)
        folder = sync.folder(RemoteFile("k:folder", "Папка", "/", is_folder=True), Origin(src.id))
        asyncio.run(sync.file(RemoteFile("k:file", "Файл.pdf", "/Файл.pdf"), Origin(src.id), download, parent=folder))
        s.commit()
        assert writes == ["ok"]
        art = s.scalar(select(Artifact).where(Artifact.external_key == "k:file"))
        assert art.status == "stored" and art.parent_id == folder.id
    engine.dispose()
