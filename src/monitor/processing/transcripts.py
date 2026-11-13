"""Разбор пар нейронкой: какие задания прозвучали в речи (концепт 6.7, второй проход).

Окна ±3 минуты вокруг слов-маркеров (transcribe/run.py) и последние 15 минут пары, соседние окна сливаются.
По каждому окну нейронка отвечает, есть ли задание, и даёт таймкод. Найденное — задачи с источником
«пара, таймкод»; на плеере их метки заменяют сырые маркеры. Субтитры сайтов (видео по ссылкам) не разбираем.
"""

from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from monitor.artifacts import is_pair_recording, recording_info
from monitor.llm import Llm, schema_hint
from monitor.models import Artifact, Chunk, Course, Event, Task, User
from monitor.processing.posts import WEEKDAYS, _local, semester_start
from monitor.processing.tasks import TaskOut, apply_task, brief, open_tasks
from monitor.transcribe.run import transcript_of

VERSION = 2  # 2: строже про упражнения на самой паре; записи прошлых семестров не разбираются
TASK = "transcript"
AROUND_S = 180
TAIL_S = 15 * 60


class SpokenTask(TaskOut):
    t: float = Field(description="секунда записи, где задание прозвучало (по меткам [мм:сс])")


class WindowAnalysis(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tasks: list[SpokenTask] = Field(default_factory=list)


SYSTEM = f"""Ты помогаешь студенту магистратуры не пропустить задания, которые преподаватель дал устно на паре.
Тебе дают кусок расшифровки пары с метками времени [мм:сс] или [ч:мм:сс], курс, дату пары и дату следующей пары.
Расшифровка автоматическая, в ней бывают ошибки распознавания.

Ответь строго JSON по схеме:
{schema_hint(WindowAnalysis)}

Правила:
- tasks: только домашняя работа — то, что студент должен сделать после пары и сдать, прислать, показать или к чему
  подготовиться к сроку (эссе, отчёт, доклад, тест, работа к следующей паре, регистрация к дате).
- Не задания: упражнения прямо на паре («запишите сейчас в заметку», «спросите у GPT», «напишите в чат»), советы
  и пожелания без результата («посмотрите при желании», «полезно почитать»), «техническое задание» как термин,
  рассказ о заданиях других групп и прошлых лет. Одно задание, повторённое несколько раз, — одна задача.
- t — секунда, где задание прозвучало; quote — дословная фраза из расшифровки.
- deadline считай от даты пары: «к следующей паре» — дата следующей пары; «через неделю» — +7 дней. Не сказано — null.
- Сомнительное включай с низкой confidence, а не выбрасывай.
- Если задание — одна из известных задач курса, поставь same_as её id.
- Ничего нет — tasks: []. Пиши по-русски, коротко."""


def clock(t: float) -> str:
    t = int(t)
    h, m, s = t // 3600, t % 3600 // 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def windows(markers: list[float], duration: float) -> list[tuple[float, float]]:
    spans = [(max(0.0, t - AROUND_S), t + AROUND_S) for t in markers]
    if duration > 0:
        spans.append((max(0.0, duration - TAIL_S), duration))
    spans.sort()
    merged: list[list[float]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


def pending(session: Session, limit: int = 0) -> list[Artifact]:
    result = []
    for art in session.scalars(select(Artifact).where(Artifact.kind == "folder").order_by(Artifact.id.desc())):
        if not is_pair_recording(art):
            continue
        t = transcript_of(art)
        if t.get("status") != "ok":
            continue
        done = t.get("llm") or {}
        if done.get("v") != VERSION or done.get("sha") != t.get("sha") or done.get("model") != t.get("model"):
            result.append(art)
    return result[:limit] if limit else result


def _segments(session: Session, folder: Artifact) -> list[tuple[float, str]]:
    return [((c.locator or {}).get("t", 0.0), c.text or "") for c in session.scalars(
        select(Chunk).where(Chunk.artifact_id == folder.id).order_by(Chunk.position))]


def build_window(session: Session, folder: Artifact, span: tuple[float, float], segments) -> list[dict]:
    info = recording_info(folder) or {}
    course = session.get(Course, folder.course_id) if folder.course_id else None
    start = datetime.fromisoformat(info["start"]) if info.get("start") else None
    lines = [f"Курс: {course.name} ({course.key}), преп. {course.teacher or '—'}" if course else "Курс: неизвестен"]
    if start:
        d = _local(start)
        lines.append(f"Дата пары: {d:%Y-%m-%d %H:%M} ({WEEKDAYS[d.weekday()]})")
        if course:
            nxt = session.scalar(select(func.min(Event.starts_at)).where(
                Event.course_id == course.id, Event.kind == "class", Event.removed_at.is_(None),
                Event.starts_at > start + timedelta(hours=2)))
            if nxt:
                n = _local(nxt)
                lines.append(f"Следующая пара курса: {n:%Y-%m-%d %H:%M} ({WEEKDAYS[n.weekday()]})")
    if course:
        known = open_tasks(session, _owner(session), course.id)
        if known:
            lines.append("Известные задачи курса:")
            lines += [f"- id {b['id']}: {b['title']}" + (f", срок {b['deadline']}" if b["deadline"] else "")
                      for b in map(brief, known)]
    a, b = span
    lines.append(f"\nРасшифровка с {clock(a)} до {clock(b)}:")
    lines += [f"[{clock(t)}] {text}" for t, text in segments if a <= t <= b]
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "\n".join(lines)}]


def plan(session: Session, folder: Artifact) -> list[list[dict]]:
    """Сообщения для каждого окна записи (для dry-run и самого разбора)."""
    t = transcript_of(folder)
    segments = _segments(session, folder)
    duration = float(t.get("seconds") or (segments[-1][0] if segments else 0))
    spans = windows([m["t"] for m in t.get("markers") or []], duration)
    return [build_window(session, folder, span, segments) for span in spans]


async def analyze(session: Session, llm: Llm, folder: Artifact) -> dict:
    t = transcript_of(folder)
    info = recording_info(folder) or {}
    start = datetime.fromisoformat(info["start"]) if info.get("start") else None
    if start is not None and start < semester_start(datetime.now(UTC)):
        # Запись прошлого семестра: её задания уже не наши, нейронку не зовём
        _save_llm(folder, t, [], skipped="прошлый семестр")
        session.flush()
        return {"windows": 0, "tasks": 0}
    user_id = _owner(session)
    previous = list((t.get("llm") or {}).get("tasks") or [])
    found: list[dict] = []
    windows_ = plan(session, folder)
    for messages in windows_:
        result = await llm.ask(session, TASK, VERSION, messages, WindowAnalysis)
        allowed = {x.id for x in open_tasks(session, user_id, folder.course_id)}
        for out in result.tasks:
            # Повторный разбор: та же метка (±1 мин) — та же задача
            same = next((p for p in previous if abs(p["t"] - out.t) < 60 and session.get(Task, p["task_id"])), None)
            task = apply_task(session, out, user_id=user_id, course_id=folder.course_id, allowed_same=allowed,
                              reuse=session.get(Task, same["task_id"]) if same else None,
                              artifact_id=folder.id, locator={"t": round(out.t, 1)})
            found.append({"t": round(out.t, 1), "title": out.title, "task_id": task.id,
                          "confidence": out.confidence, "quote": out.quote[:300]})
        session.commit()  # до следующего вызова нейронки база свободна
    found.sort(key=lambda f: f["t"])
    _save_llm(folder, t, found)
    session.flush()
    return {"windows": len(windows_), "tasks": len(found)}


def _save_llm(folder: Artifact, t: dict, found: list[dict], skipped: str | None = None) -> None:
    info = dict(recording_info(folder))
    llm = {"v": VERSION, "sha": t.get("sha"), "model": t.get("model"), "tasks": found, "at": datetime.now(UTC).isoformat()}
    if skipped:
        llm["skipped"] = skipped
    info["transcript"] = {**t, "llm": llm}
    folder.meta_json = {**(folder.meta_json or {}), "recording": info}


def _owner(session: Session) -> int:
    """Записи пар не принадлежат пользователю напрямую: на этапе одного студента это владелец базы."""
    return session.scalar(select(User.id).order_by(User.id).limit(1))
