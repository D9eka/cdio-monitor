"""Загрузка видео/аудио, сжатие, живая очередь расшифровки, экспорт текста, вкладка «Кратко» и CLI."""

from datetime import UTC, datetime, timedelta
from fractions import Fraction
import json
from pathlib import Path
from types import SimpleNamespace
import warnings
import wave

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from monitor import auth
from monitor.api import deps
from monitor.api.app import app
from monitor.cli import app as cli_app
from monitor.config import Settings
from monitor.db import Base, make_engine, make_session_factory
from monitor.llm import Llm
from monitor.models import Artifact, Blob, Event, Group, Membership, User
from monitor.schedule import ensure_source
from monitor.sources_config import SourcesFile, apply_sources, ensure_owner
from monitor.storage import BlobStore
from monitor.transcribe.engine import Segment
from monitor.transcribe.queue import TranscribeQueue

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

SAMPLE_SEGMENTS = [
    Segment(0.0, 4.5, "Добрый день, сегодня обсуждаем архитектуру."),
    Segment(5.0, 12.0, "Домашнее задание: подготовить схему к пятнице."),
    Segment(65.0, 72.0, "Переходим к вопросам и итогам."),
]


class FakeEngine:
    name = "fake whisper"

    def __init__(self, segments=None):
        self.segments = segments or SAMPLE_SEGMENTS
        self.calls: list[tuple[Path, str | None]] = []

    def transcribe(self, media: Path, *, language=None, on_progress=None):
        self.calls.append((media, language))
        if on_progress:
            on_progress("extracting", None)
            on_progress("transcribing", 50)
            on_progress("transcribing", 100)
        return self.segments


class FakeOpenAI:
    """Подменённый OpenAI-клиент для проверки вкладки «Кратко» и кэша llm_runs."""

    def __init__(self):
        self.calls = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.calls += 1
        payload = {
            "overview": "Обсудили архитектуру системы и разобрали домашнее задание.",
            "chapters": [
                {"t": 0.0, "title": "Введение и архитектура"},
                {"t": 65.0, "title": "Вопросы и итоги"},
            ],
            "key_points": ["Подготовить схему архитектуры к пятнице"],
            "terms": ["архитектура", "схема"],
        }
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))],
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50, prompt_cache_hit_tokens=0),
        )


def make_wav_bytes(seconds: float = 0.4) -> bytes:
    import io

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * seconds))
    return buf.getvalue()


def make_mp4_bytes(path: Path) -> bytes:
    import av
    import numpy as np

    with av.open(str(path), "w", format="mp4") as out:
        vs = out.add_stream("libx264", rate=10)
        vs.width, vs.height, vs.pix_fmt = 640, 360, "yuv420p"
        aus = out.add_stream("aac", rate=16000)
        aus.layout = "mono"
        for i in range(4):
            vf = av.VideoFrame.from_ndarray(np.full((360, 640, 3), 80, dtype=np.uint8), format="rgb24")
            vf.pts = i
            vf.time_base = Fraction(1, 10)
            for pkt in vs.encode(vf):
                out.mux(pkt)
        for _ in range(3):
            af = av.AudioFrame.from_ndarray(np.zeros((1, 1024), dtype=np.float32), format="fltp", layout="mono")
            af.sample_rate = 16000
            for pkt in aus.encode(af):
                out.mux(pkt)
        for pkt in vs.encode(None):
            out.mux(pkt)
        for pkt in aus.encode(None):
            out.mux(pkt)
    return path.read_bytes()


@pytest.fixture
def env(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'api.db').as_posix()}")
    Base.metadata.create_all(engine)
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", secret_key="test-secret-key")
    factory = make_session_factory(engine)
    with factory() as s:
        cfg = {
            "program": {"code": "cdio", "name": "CDIO"},
            "courses": [{"key": "pss", "name": "Проектирование сложных систем", "short_name": "ПСС"}],
            "sources": [],
        }
        apply_sources(s, SourcesFile.model_validate(cfg))
        user = ensure_owner(s, None)
        course_id = s.scalar(select(Artifact.course_id))
        from monitor.models import Course

        course_id = s.scalar(select(Course.id))
        src = ensure_source(s, user)
        past = datetime.now(UTC) - timedelta(days=1)
        ev = Event(
            user_id=user.id, source_id=src.id, external_id="ev1", kind="class",
            title="Лекция по ПСС", starts_at=past, ends_at=past + timedelta(minutes=90),
            location="Ф214", course_id=course_id, meta_json={},
        )
        s.add(ev)
        s.flush()
        event_id = ev.id

        # Обычная запись BBB (не upload) для проверки запрета удаления
        store = BlobStore(settings.blobs_dir)
        sha, bpath = store.put_bytes(make_wav_bytes())
        blob = Blob(sha256=sha, size=len(make_wav_bytes()), mime="audio/wav", storage_path=str(bpath))
        s.add(blob)
        s.flush()
        bbb = Artifact(external_key="bbb:h:1", kind="folder", title="Пара BBB", status="stored", course_id=course_id,
                       meta_json={"recording": {"start": past.isoformat(), "end": None, "duration_s": 100}})
        s.add(bbb)
        s.flush()
        s.add(Artifact(external_key="bbb:h:1:v", kind="video", title="video-0.m4v", status="stored",
                       blob_id=blob.id, parent_id=bbb.id, course_id=course_id, meta_json={"audio": True}))
        bbb_id = bbb.id
        s.commit()

    fake_engine = FakeEngine()
    fake_queue = TranscribeQueue(engine_factory=lambda _: fake_engine)
    fake_openai = FakeOpenAI()

    def session_override():
        with factory() as session:
            yield session

    app.dependency_overrides[deps.get_session] = session_override
    app.dependency_overrides[deps.settings] = lambda: settings
    app.state.transcribe_queue = fake_queue
    app.state.llm_factory = lambda cfg: Llm(cfg, client=fake_openai)

    yield SimpleNamespace(
        client=TestClient(app),
        factory=factory,
        settings=settings,
        course_id=course_id,
        event_id=event_id,
        bbb_id=bbb_id,
        engine=fake_engine,
        queue=fake_queue,
        openai=fake_openai,
        tmp_path=tmp_path,
    )

    app.dependency_overrides.clear()
    app.state.transcribe_queue = None
    app.state.llm_factory = None
    engine.dispose()


def test_upload_audio_binds_pair_transcribes_exports_and_summarizes(env):
    resp = env.client.post(
        "/api/recordings/upload",
        files={"file": ("seminar.wav", make_wav_bytes(), "audio/wav")},
        data={
            "title": "Семинар 5",
            "course_id": str(env.course_id),
            "event_id": str(env.event_id),
            "category": "pair",
            "language": "auto",
            "compress": "false",
            "transcribe_now": "true",
        },
    )
    assert resp.status_code == 200
    rid = resp.json()["id"]
    env.queue.wait_idle()

    rec = env.client.get(f"/api/recordings/{rid}").json()
    assert rec["title"] == "Семинар 5"
    assert rec["category"] == "pair"
    assert rec["event_id"] == env.event_id
    assert rec["pair"]["id"] == env.event_id
    assert rec["videos"][0]["kind"] == "audio"
    assert rec["transcript"]["status"] == "ok"
    assert rec["transcript"]["language"] == "auto"
    assert env.engine.calls[-1][1] == "auto"

    # Прямая привязка к паре должна подхватиться в расписании курса
    course = env.client.get(f"/api/courses/{env.course_id}").json()
    pair = next(p for p in course["pairs"] if p["id"] == env.event_id)
    assert pair["recording"]["id"] == rid

    # Экспорт текста во всех форматах
    srt = env.client.get(f"/api/recordings/{rid}/transcript?format=srt")
    assert srt.status_code == 200 and "00:00:00,000 -->" in srt.text
    plain = env.client.get(f"/api/recordings/{rid}/transcript?format=plain")
    assert plain.status_code == 200 and "[00:00]" not in plain.text and "архитектуру" in plain.text

    # Вкладка «Кратко» через LLM + кэш
    s1 = env.client.post(f"/api/recordings/{rid}/summarize")
    assert s1.status_code == 200
    summary = s1.json()["summary"]
    assert summary["overview"] and len(summary["chapters"]) == 2
    assert env.openai.calls == 1

    # Повторный запрос использует кэш
    s2 = env.client.post(f"/api/recordings/{rid}/summarize")
    assert s2.status_code == 200 and env.openai.calls == 1
    assert env.client.get(f"/api/recordings/{rid}").json()["summary"]["overview"] == summary["overview"]


def test_upload_video_edit_retranscribe_and_delete(env):
    mp4 = make_mp4_bytes(env.tmp_path / "clip.mp4")
    resp = env.client.post(
        "/api/recordings/upload",
        files={"file": ("clip.mp4", mp4, "video/mp4")},
        data={"course_id": str(env.course_id), "category": "material", "compress": "true", "transcribe_now": "false"},
    )
    assert resp.status_code == 200
    rid = resp.json()["id"]
    env.queue.wait_idle()

    # Категория material попадает в videos курса, а не в recordings
    course = env.client.get(f"/api/courses/{env.course_id}").json()
    assert any(v["id"] == rid for v in course["videos"])
    assert not any(r["id"] == rid for r in course["recordings"])

    # Редактируем название и переносим в категорию pair
    patch = env.client.patch(f"/api/recordings/{rid}", json={"title": "Переименовано", "category": "pair"})
    assert patch.status_code == 200
    course2 = env.client.get(f"/api/courses/{env.course_id}").json()
    assert any(r["id"] == rid and r["title"] == "Переименовано" for r in course2["recordings"])

    # Ручной запуск расшифровки с языком en
    tr = env.client.post(f"/api/recordings/{rid}/transcribe", json={"language": "en"})
    assert tr.status_code == 200
    env.queue.wait_idle()
    assert env.client.get(f"/api/recordings/{rid}").json()["transcript"]["language"] == "en"

    # Удалить можно только загруженное вручную видео
    assert env.client.delete(f"/api/recordings/{env.bbb_id}").status_code == 400
    assert env.client.delete(f"/api/recordings/{rid}").status_code == 200
    assert env.client.get(f"/api/recordings/{rid}").status_code == 404


def test_student_cannot_upload_or_transcribe_in_public_mode(env):
    pub = Settings(
        _env_file=None,
        data_dir=env.settings.data_dir,
        secret_key="test-secret-key",
        public_url="https://pc.tail.ts.net",
    )
    app.dependency_overrides[deps.settings] = lambda: pub
    with env.factory() as s:
        owner = auth.owner(s)
        grp = auth.ensure_group(s, owner)
        student = User(vk_id=999, name="Студент")
        s.add(student)
        s.flush()
        s.add(Membership(group_id=grp.id, user_id=student.id, role="student"))
        s.commit()
        cookie = auth.session_token(pub, student)

    headers = {"Origin": "https://pc.tail.ts.net"}
    env.client.cookies.set(auth.SESSION_COOKIE, cookie)
    r1 = env.client.post(
        "/api/recordings/upload",
        files={"file": ("a.wav", make_wav_bytes(), "audio/wav")},
        headers=headers,
    )
    assert r1.status_code == 403
    assert env.client.post(f"/api/recordings/{env.bbb_id}/transcribe", headers=headers).status_code == 403
    assert env.client.post(f"/api/recordings/{env.bbb_id}/summarize", headers=headers).status_code == 403
    assert env.client.patch(f"/api/recordings/{env.bbb_id}", json={"title": "x"}, headers=headers).status_code == 403


def test_cli_transcribe_file(tmp_path, monkeypatch):
    import monitor.cli as cli_mod
    import monitor.transcribe.engine as eng_mod

    wav = tmp_path / "talk.wav"
    wav.write_bytes(make_wav_bytes())
    out_file = tmp_path / "out.srt"

    monkeypatch.setattr(cli_mod, "get_settings", lambda: Settings(_env_file=None, data_dir=tmp_path / "data"))
    monkeypatch.setattr(eng_mod, "find_whisper", lambda _: FakeEngine())

    runner = CliRunner()
    res = runner.invoke(cli_app, ["transcribe-file", str(wav), "--format", "srt", "--out", str(out_file), "-l", "auto"])
    assert res.exit_code == 0, res.output
    assert out_file.exists() and "00:00:00,000 -->" in out_file.read_text(encoding="utf-8")
