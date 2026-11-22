"""Расшифровка записей: абзацы, метки, очередь, повторы, ошибки, поиск, импорт Контура, разбор whisper-cli."""

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from monitor.config import Settings
from monitor.db import make_session_factory
from monitor.models import Artifact, Blob, Chunk
from monitor.search import search
from monitor.storage import BlobStore
from monitor.transcribe.engine import Segment, parse_whisper_json
from monitor.transcribe.kontur import parse_kontur
from monitor.transcribe.run import find_markers, paragraphs, pending, transcribe_pending, transcript_of

LECTURE = [
    Segment(0.0, 4.0, "Добрый день, начинаем."),
    Segment(4.5, 9.0, "Сегодня про V-модель."),
    Segment(15.0, 20.0, "После паузы новый абзац."),
    Segment(3373.0, 3380.0, "Задание к следующей паре: эссе Кулемину до 16 октября."),
    Segment(3390.0, 3395.0, "Эссе сдать в eLearn."),  # в пределах минуты: та же метка
]


class FakeEngine:
    name = "fake whisper"

    def __init__(self, segments=None, fail_on=None):
        self.segments = segments if segments is not None else LECTURE
        self.fail_on = fail_on
        self.calls = []

    def transcribe(self, media):
        self.calls.append(media)
        if self.fail_on and self.fail_on in str(media):
            raise RuntimeError("сломалось")
        return self.segments


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, data_dir=tmp_path / "data")


@pytest.fixture
def factory(engine):
    return make_session_factory(engine)


def recording(factory, settings, title, start, video: bytes | None = b"video", meta=None) -> int:
    store = BlobStore(settings.blobs_dir)
    with factory() as s:
        folder = Artifact(kind="folder", title=title, status="stored",
                          meta_json={"recording": {"start": start, "end": None, "duration_s": 5400}, **(meta or {})})
        s.add(folder)
        s.flush()
        if video is not None:
            sha, path = store.put_bytes(video)
            blob = s.scalar(select(Blob).where(Blob.sha256 == sha)) or Blob(sha256=sha, size=len(video), storage_path=str(path))
            s.add(blob)
            s.flush()
            s.add(Artifact(kind="video", title="video-0.m4v", status="stored", blob_id=blob.id, parent_id=folder.id, meta_json={}))
        s.commit()
        return folder.id


def folder(factory, fid) -> Artifact:
    with factory() as s:
        return s.get(Artifact, fid)


def test_paragraphs_by_pause_and_length():
    paras = paragraphs(LECTURE)
    assert [(p.start, p.text) for p in paras][:2] == [(0.0, "Добрый день, начинаем. Сегодня про V-модель."),
                                                      (15.0, "После паузы новый абзац.")]
    long = [Segment(i * 5.0, i * 5.0 + 4.9, f"фраза {i}") for i in range(20)]  # без пауз
    assert all(p.end - p.start <= 30 for p in paragraphs(long))


def test_markers_once_per_minute():
    marks = find_markers(LECTURE)
    assert [(m["t"], m["word"]) for m in marks] == [(3373.0, "задание")]


def test_transcribe_saves_chunks_and_skips_done(factory, settings):
    fid = recording(factory, settings, "Пара ПСИ", "2026-11-07T07:00:00+00:00")
    engine = FakeEngine()
    stats = transcribe_pending(factory, settings.blobs_dir, engine)
    assert stats.statuses == {"ok": 1} and len(engine.calls) == 1
    t = transcript_of(folder(factory, fid))
    assert (t["source"], t["model"], t["chunks"], len(t["markers"])) == ("whisper", "fake whisper", 4, 1)
    with factory() as s:
        chunks = list(s.scalars(select(Chunk).where(Chunk.artifact_id == fid).order_by(Chunk.position)))
    assert [c.locator for c in chunks[-2:]] == [{"t": 3373.0, "end": 3380.0}, {"t": 3390.0, "end": 3395.0}]

    assert transcribe_pending(factory, settings.blobs_dir, engine).statuses == {}  # повтор ничего не делает


def test_new_video_is_transcribed_again(factory, settings):
    fid = recording(factory, settings, "Пара", "2026-11-07T07:00:00+00:00")
    transcribe_pending(factory, settings.blobs_dir, FakeEngine())
    sha, path = BlobStore(settings.blobs_dir).put_bytes(b"other video")
    with factory() as s:
        blob = Blob(sha256=sha, size=11, storage_path=str(path))
        s.add(blob)
        s.flush()
        s.scalar(select(Artifact).where(Artifact.parent_id == fid)).blob_id = blob.id
        s.commit()
    assert transcribe_pending(factory, settings.blobs_dir, FakeEngine([Segment(0, 2, "Новый текст")])).statuses == {"ok": 1}
    assert transcript_of(folder(factory, fid))["chunks"] == 1


def test_order_since_no_video_and_failures(factory, settings):
    old = recording(factory, settings, "Старая", "2025-03-01T07:00:00+00:00", b"old")
    broken = recording(factory, settings, "Битая", "2026-10-01T07:00:00+00:00", b"broken")
    fresh = recording(factory, settings, "Свежая", "2026-11-07T07:00:00+00:00", b"fresh")
    novideo = recording(factory, settings, "Без видео", "2026-11-01T07:00:00+00:00", None)
    tolk = recording(factory, settings, "Толк", "2026-11-02T07:00:00+00:00", b"tolk", {"transcription_url": "https://x"})

    since = datetime(2026, 9, 1, tzinfo=UTC)
    with factory() as s:
        assert pending(s, since) == [fresh, novideo, broken]  # свежие первыми, старая и Толк не берутся
        assert tolk in pending(s, since, external=True)

    with factory() as s:
        broken_sha = s.get(Blob, s.scalar(select(Artifact).where(Artifact.parent_id == broken)).blob_id).sha256
    stats = transcribe_pending(factory, settings.blobs_dir, FakeEngine(fail_on=broken_sha), since=since)
    assert stats.statuses == {"ok": 1, "no_video": 1, "failed": 1}
    assert transcript_of(folder(factory, broken))["error"].startswith("RuntimeError")
    assert transcript_of(folder(factory, old)) == {}


def test_transcript_is_searchable_with_time(factory, settings):
    fid = recording(factory, settings, "Пара ПСИ", "2026-11-07T07:00:00+00:00")
    transcribe_pending(factory, settings.blobs_dir, FakeEngine())
    with factory() as s:
        [hit] = search(s, "эссе Кулемину")
    assert (hit.type, hit.id, hit.locator["t"], hit.extra["recording_id"]) == ("transcript", fid, 3373.0, fid)


def test_parse_whisper_cli_json():
    raw = json.dumps({"transcription": [
        {"timestamps": {"from": "00:00:00,000", "to": "00:00:03,500"}, "offsets": {"from": 0, "to": 3500}, "text": " Привет"},
        {"offsets": {"from": 3500, "to": 4000}, "text": "  "},
        {"offsets": {"from": 61000, "to": 65250}, "text": " Задание"},
    ]})
    assert parse_whisper_json(raw) == [Segment(0.0, 3.5, "Привет"), Segment(61.0, 65.25, "Задание")]


@pytest.mark.parametrize(
    "data",
    [
        {"result": {"phrases": [{"start": 0.5, "end": 2.0, "text": "Начинаем"}, {"start": 61, "end": 65, "text": "Задание"}]}},
        {"items": [{"startMs": 500, "endMs": 2000, "text": "Начинаем"}, {"startMs": 61000, "endMs": 65000, "text": "Задание"}]},
        [{"begin": "00:00:00.5", "finish": "00:00:02", "words": [{"word": "Начинаем"}]},
         {"begin": "00:01:01", "finish": "00:01:05", "words": [{"word": "Задание"}]}],
        {"segments": [{"offset": 500, "end": 2000, "text": "Начинаем"}, {"offset": 61000, "end": 65000, "text": "Задание"},
                      {"offset": 7200000, "end": 7201000, "text": "Конец пары"}]},  # миллисекунды без подсказки в ключах
    ],
)
def test_parse_kontur_shapes(data):
    segments = parse_kontur(data)
    assert [s.text for s in segments][:2] == ["Начинаем", "Задание"]
    assert segments[0].start == 0.5 and segments[1].start == 61.0


def test_parse_kontur_picks_longest_list():
    data = {"speakers": [{"start": 0, "name": "Кулемин"}],
            "phrases": [{"start": 1, "text": "раз"}, {"start": 2, "text": "два"}, {"start": 3, "text": "три"}]}
    assert [s.text for s in parse_kontur(data)] == ["раз", "два", "три"]


def test_silent_screen_share_is_skipped(factory, settings, monkeypatch):
    """У BBB звук в камере (webcams), демонстрация экрана (deskshare) беззвучная: её брать нельзя."""
    import hashlib

    import monitor.transcribe.run as run

    store = BlobStore(settings.blobs_dir)
    with factory() as s:
        folder_art = Artifact(kind="folder", title="Пара", status="stored",
                              meta_json={"recording": {"start": "2026-11-07T07:00:00+00:00"}})
        s.add(folder_art)
        s.flush()
        for title, data in (("deskshare.mp4", b"screen"), ("webcams.mp4", b"camera")):
            sha, path = store.put_bytes(data)
            blob = Blob(sha256=sha, size=len(data), storage_path=str(path))
            s.add(blob)
            s.flush()
            s.add(Artifact(kind="video", title=title, status="stored", blob_id=blob.id, parent_id=folder_art.id, meta_json={}))
        s.commit()
        fid = folder_art.id
    camera = store.path_for(hashlib.sha256(b"camera").hexdigest())
    monkeypatch.setattr(run, "has_audio", lambda path: path == camera)

    engine = FakeEngine()
    assert transcribe_pending(factory, settings.blobs_dir, engine).statuses == {"ok": 1}
    assert engine.calls == [camera]
    with factory() as s:
        videos = {a.title: a.meta_json.get("audio") for a in s.scalars(select(Artifact).where(Artifact.parent_id == fid))}
    assert videos == {"webcams.mp4": True, "deskshare.mp4": None}  # демонстрацию даже не пришлось открывать


def test_marker_needs_whole_word():
    assert find_markers([Segment(0, 5, "Пишем техзадание на модуль")]) == []
    assert [m["word"] for m in find_markers([Segment(0, 5, "Домашнее задание: эссе")])] == ["домашнее"]


def test_parse_progress():
    from monitor.transcribe.engine import parse_progress

    assert parse_progress("whisper_print_progress_callback: progress =  42%") == 42
    assert parse_progress("progress = 100%") == 100
    assert parse_progress("whisper_init_state: ok") is None


def test_format_transcript():
    from monitor.transcribe.run import format_transcript

    segs = [Segment(0.0, 4.5, "Первый абзац."), Segment(65.2, 70.0, "Второй абзац.")]
    assert format_transcript(segs, "plain") == "Первый абзац.\n\nВторой абзац."
    assert "[00:00] Первый абзац." in format_transcript(segs, "txt")
    assert "[01:05] Второй абзац." in format_transcript(segs, "txt")
    srt = format_transcript(segs, "srt")
    assert "1\n00:00:00,000 --> 00:00:04,500\nПервый абзац." in srt
    assert "2\n00:01:05,200 --> 00:01:10,000\nВторой абзац." in srt
    md = format_transcript(segs, "md", title="Лекция 1")
    assert md.startswith("# Лекция 1") and "**[01:05]** Второй абзац." in md


def test_transcribe_one_supports_audio_and_language(factory, settings):
    from monitor.transcribe.run import transcribe_one

    store = BlobStore(settings.blobs_dir)
    sha, path = store.put_bytes(b"audio bytes")
    with factory() as s:
        folder_art = Artifact(kind="folder", title="Голосовая заметка", status="stored",
                              meta_json={"recording": {"start": None, "end": None, "duration_s": None, "category": "other"}})
        s.add(folder_art)
        s.flush()
        blob = Blob(sha256=sha, size=11, mime="audio/wav", storage_path=str(path))
        s.add(blob)
        s.flush()
        s.add(Artifact(kind="audio", title="note.wav", status="stored", blob_id=blob.id, parent_id=folder_art.id,
                       meta_json={"audio": True}))
        s.commit()
        fid = folder_art.id

    seen = {}

    class LangEngine:
        name = "fake lang"

        def transcribe(self, media, *, language=None, on_progress=None):
            seen["language"] = language
            if on_progress:
                on_progress("extracting", None)
                on_progress("transcribing", 50)
                on_progress("transcribing", 100)
            return [Segment(0.0, 12.0, "Hello world test.")]

    events = []
    tr = transcribe_one(factory, settings.blobs_dir, fid, LangEngine(), language="en",
                        on_progress=lambda st, pct: events.append((st, pct)))
    assert tr["status"] == "ok" and tr["language"] == "en"
    assert seen["language"] == "en"
    assert events == [("extracting", None), ("transcribing", 50), ("transcribing", 100)]
    assert folder(factory, fid).meta_json["recording"]["duration_s"] == 12


def test_probe_and_compress_video(tmp_path):
    from fractions import Fraction
    import av
    import numpy as np

    from monitor.transcribe.media import compress_video, needs_compression, probe_media

    src = tmp_path / "big.mp4"
    # Короткое тестовое видео 1920x1080 со звуком (0.5 с)
    with av.open(str(src), "w", format="mp4") as out:
        vs = out.add_stream("libx264", rate=10)
        vs.width, vs.height, vs.pix_fmt = 1920, 1080, "yuv420p"
        aus = out.add_stream("aac", rate=16000)
        aus.layout = "mono"
        for i in range(5):
            vf = av.VideoFrame.from_ndarray(np.full((1080, 1920, 3), i * 40, dtype=np.uint8), format="rgb24")
            vf.pts = i
            vf.time_base = Fraction(1, 10)
            for pkt in vs.encode(vf):
                out.mux(pkt)
        for _ in range(4):
            af = av.AudioFrame.from_ndarray(np.zeros((1, 1024), dtype=np.float32), format="fltp", layout="mono")
            af.sample_rate = 16000
            for pkt in aus.encode(af):
                out.mux(pkt)
        for pkt in vs.encode(None):
            out.mux(pkt)
        for pkt in aus.encode(None):
            out.mux(pkt)

    info = probe_media(src)
    assert info.has_video and info.has_audio and info.height == 1080
    assert needs_compression(info) is True

    dst = tmp_path / "small.mp4"
    progress = []
    compress_video(src, dst, max_height=720, on_progress=progress.append, encoders=("libx264",))
    out_info = probe_media(dst)
    assert out_info.has_video and out_info.has_audio and out_info.height == 720 and out_info.width == 1280
    assert progress and progress[-1] == 100


def test_find_whisper_backend_selection(tmp_path, monkeypatch):
    import monitor.transcribe.engine as eng

    cli = tmp_path / "whisper-cli.exe"
    model = tmp_path / "ggml-test.bin"
    cli.write_bytes(b"x")
    model.write_bytes(b"y")

    # При whisper_backend="whisper_cpp" всегда возвращается WhisperCpp
    s_cpp = Settings(_env_file=None, data_dir=tmp_path, whisper_backend="whisper_cpp", whisper_cli=cli, whisper_model=model)
    assert isinstance(eng.find_whisper(s_cpp), eng.WhisperCpp)

    # При auto и отсутствии CUDA — откат на WhisperCpp
    monkeypatch.setattr(eng, "cuda_available", lambda: False)
    s_auto = Settings(_env_file=None, data_dir=tmp_path, whisper_backend="auto", whisper_cli=cli, whisper_model=model)
    assert isinstance(eng.find_whisper(s_auto), eng.WhisperCpp)

    # При auto и доступной CUDA + модуле faster_whisper — выбирается FasterWhisper
    monkeypatch.setattr(eng, "cuda_available", lambda: True)
    fake_fw = eng.FasterWhisper("Systran/faster-whisper-large-v3-turbo", tmp_path / "ct2")
    monkeypatch.setattr(eng, "_find_faster_whisper", lambda cfg: fake_fw)
    assert eng.find_whisper(s_auto) is fake_fw


