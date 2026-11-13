"""Разбор постов нейронкой: что это за запись, к какому курсу, какие в ней задания и что скачивать.

Один пост — один вызов. Сначала дешёвый фильтр без нейронки отсекает «+», «спасибо», стикеры.
В промпт идёт контекст: курс по маппингу (или список курсов, если чат общий), автор и преподаватель ли он,
на что ответ, вложения и ссылки с названиями наших копий, уже известные задачи курса для склейки.
Разбирается последняя версия поста; ответ хранится в items.analysis_json, задачи — в tasks.
"""

import hashlib
import re
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from monitor.artifacts import recording_info
from monitor.llm import Llm, schema_hint
from monitor.models import Artifact, ArtifactSource, Chunk, Course, Event, Item, Link, Source, Task
from monitor.processing.tasks import LOCAL_TZ, TaskOut, apply_task, brief, open_tasks
from monitor.resolvers import video
from monitor.updates import CourseIndex

VERSION = 2  # 2: семестр в промпте, у постов прошлых семестров нет задач и копий видео
TASK = "post"
MAX_TEXT = 6000
MAX_VIDEO_COPY_S = 2 * 3600  # длиннее не ставим в очередь копий сами: решит человек

KINDS = {"assignment": "задание", "deadline": "срок", "material": "материал", "announcement": "объявление",
         "question": "вопрос", "noise": "шум"}
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]

# «+», «спасибо», «ок», смайлы: короткие реплики без ссылок и цифр
_NOISE = re.compile(r"^(?:[+!.)(\s]|спасибо\w*|благодар\w*|ок(?:ей)?|хорошо|понял\w*|ясно|да|нет|ага|угу|супер|класс"
                    r"|thx|thanks|ok|\W)+$", re.I)


class DownloadOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    url: str
    download: bool = Field(description="нужна ли наша копия: материал текущего курса — да; старое, чужое, реклама — нет")
    reason: str = ""


class PostAnalysis(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["assignment", "deadline", "material", "announcement", "question", "noise"]
    course: str | None = Field(None, description="ключ курса из списка, если пост явно про него; иначе null")
    summary: str = Field("", description="одна строка: о чём пост")
    tasks: list[TaskOut] = Field(default_factory=list)
    downloads: list[DownloadOut] = Field(default_factory=list)


SYSTEM = f"""Ты помогаешь студенту магистратуры не пропустить задания. Тебе дают один пост из учебного чата или
со страницы курса (eLearn) и контекст: курсы, автора, дату, вложения, ссылки, уже известные задачи.

Ответь строго JSON по схеме:
{schema_hint(PostAnalysis)}

Правила:
- kind: assignment — студентам надо что-то сделать или сдать; deadline — только сообщают или переносят срок уже
  известного задания; material — лекции, файлы, ссылки для изучения; announcement — организационное: пары, переносы,
  аудитории; question — вопрос в чат без задания; noise — болтовня, реклама, поздравления.
- tasks: только задания самому студенту или всей группе. Не задания: личные просьбы одному человеку, вопросы студентов,
  пересказ чужих заданий из прошлых лет. Сомнительное включай с низкой confidence, а не выбрасывай.
- Если задание — это одна из известных задач (то же самое, срок перенесли, уточнили), поставь same_as её id.
  Сообщение «срок перенесли на …» — это та же задача с новым сроком.
- Пост из прошлого семестра (раньше начала текущего) — задания прошлых потоков: tasks [] и для видео download=false,
  если в самом посте нет признаков, что это нужно сейчас (срок в текущем семестре).
- deadline считай от даты поста: «к пятнице» — ближайшая пятница после поста; «к следующей паре» — дата следующей
  пары курса, если она дана. Время не сказано — 23:59. Срок не сказан — null.
- course: ключ курса только если пост явно о нём (название, сокращение, преподаватель, тема). Не угадывай.
- downloads: только по ссылкам с пометкой (video) — нужна ли наша копия видео. Материал к курсу этого семестра — да.
  Записи прошлых лет, развлекательное, реклама — нет. Остальные ссылки в downloads не включай.
- Пиши по-русски, коротко."""


def is_noise(item: Item) -> bool:
    text = (item.text or "").strip()
    if item.links:
        return False
    if not text:
        return not _has_attachments(item)
    return len(text) < 40 and not re.search(r"\d", text) and bool(_NOISE.match(text))


def _has_attachments(item: Item) -> bool:
    from sqlalchemy.orm import object_session

    session = object_session(item)
    return session is not None and session.scalar(
        select(ArtifactSource.id).where(ArtifactSource.item_id == item.id).limit(1)) is not None


def text_hash(item: Item) -> str:
    raw = (item.text or "") + "\n" + "\n".join(sorted(link.url for link in item.links))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def pending(session: Session, limit: int = 0, since: datetime | None = None) -> list[Item]:
    """Последние версии постов, которые ещё не разобраны или изменились; новые первыми не важно — по времени."""
    q = select(Item)  # посты любого источника: Telegram, eLearn, ВК и те, что появятся
    if since is not None:
        q = q.where(Item.created_at >= since)
    # Архивные и игнорируемые курсы не разбираем: их задания не нужны в напоминаниях (концепт 6.10)
    hidden = {c.id for c in session.scalars(select(Course)) if c.current_status != "active"}
    items = [i for i in session.scalars(q.order_by(Item.created_at, Item.id)) if i.course_id not in hidden]
    latest: dict[tuple, Item] = {}
    for it in items:
        latest[(it.source_id, it.revision_key or f"id:{it.id}")] = it
    result = []
    for it in latest.values():
        a = it.analysis_json or {}
        if a.get("v") != VERSION or a.get("hash") != text_hash(it):
            result.append(it)
    result.sort(key=lambda i: (i.created_at, i.id))
    return result[:limit] if limit else result


def semester_start(now: datetime) -> datetime:
    """Начало текущего семестра: 1 сентября или 1 февраля. Меняется дважды в год, поэтому кэш промптов живёт."""
    local = _local(now)
    if local.month >= 9:
        year, month = local.year, 9
    elif local.month >= 2:
        year, month = local.year, 2
    else:
        year, month = local.year - 1, 9
    return datetime(year, month, 1, tzinfo=LOCAL_TZ).astimezone(UTC)


def is_current(item: Item, official: Event | None, now: datetime | None = None) -> bool:
    """Пост этого семестра или задание со сроком в этом семестре (курс eLearn переходит из года в год)."""
    start = semester_start(now or datetime.now(UTC))
    if official is not None and _aware(official.starts_at) >= start:
        return True
    return _aware(item.created_at) >= start


def _aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def mapped_course(item: Item) -> int | None:
    """Курс по маппингу канала. Курс, который угадала нейронка, в промпт не идёт: иначе вход меняется после разбора."""
    guessed = (item.analysis_json or {}).get("course_id")
    return None if guessed is not None and guessed == item.course_id else item.course_id


def _local(dt: datetime) -> datetime:
    return (dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt).astimezone(LOCAL_TZ)


def _when(dt: datetime) -> str:
    d = _local(dt)
    return f"{d:%Y-%m-%d %H:%M} ({WEEKDAYS[d.weekday()]})"


def build_messages(session: Session, item: Item, courses: list[Course], index: CourseIndex) -> list[dict]:
    source = session.get(Source, item.source_id)
    course_id = mapped_course(item)
    course = session.get(Course, course_id) if course_id else None
    where = {"elearn": "eLearn, страница курса", "telegram": f"Telegram, чат {source.name}",
             "vk": f"ВКонтакте, группа {source.name}"}.get(source.type, f"{source.type}: {source.name}")
    lines = [f"Источник: {where}",
             f"Дата поста: {_when(item.created_at)}",
             f"Текущий семестр начался: {semester_start(datetime.now(UTC)):%Y-%m-%d}"]
    teacher = index.teacher_course(item.author)
    who = item.author or "неизвестно"
    if teacher:
        who += f" — преподаватель курса {index.courses[teacher].key}"
    lines.append(f"Автор: {who}")
    if course:
        lines.append(f"Курс поста (по каналу, точно): {course.key} — {course.name}")
    lines.append("Курсы: " + "; ".join(
        f"{c.key} = {c.name}" + (f" ({c.short_name})" if c.short_name else "") + (f", преп. {c.teacher}" if c.teacher else "")
        for c in courses))
    if course:
        nxt = session.scalar(select(func.min(Event.starts_at)).where(
            Event.course_id == course.id, Event.kind == "class", Event.removed_at.is_(None),
            Event.starts_at > item.created_at))
        if nxt:
            lines.append(f"Следующая пара этого курса после поста: {_when(nxt)}")
    if item.reply_to_external_id:
        parent = session.scalar(select(Item).where(Item.source_id == item.source_id,
                                                   Item.external_id == item.reply_to_external_id))
        if parent and parent.text:
            lines.append(f"Ответ на сообщение ({parent.author}): {parent.text[:600]}")
    lines.append("\nТекст поста:\n" + ((item.text or "").strip()[:MAX_TEXT] or "(без текста)"))

    files = list(session.scalars(select(Artifact).join(ArtifactSource).where(
        ArtifactSource.item_id == item.id, Artifact.kind != "folder").limit(5)))
    if files:
        lines.append("\nВложения:")
        for f in files:
            text = " ".join(c.text or "" for c in session.scalars(
                select(Chunk).where(Chunk.artifact_id == f.id).order_by(Chunk.position).limit(3)))
            lines.append(f"- {f.title}" + (f": {text[:800]}" if text.strip() else ""))
    if item.links:
        lines.append("\nСсылки:")
        for link in item.links:
            lines.append(f"- {link.url} ({link.kind}" + _link_note(session, link) + ")")
    known = open_tasks(session, source.user_id, course_id, exclude=_previous_tasks(session, item))
    if known:
        lines.append("\nИзвестные задачи" + (" этого курса" if course else "") + ":")
        lines += [f"- id {t['id']}: {t['title']}" + (f", срок {t['deadline']}" if t["deadline"] else "")
                  for t in map(brief, known)]
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "\n".join(lines)}]


def _link_note(session: Session, link: Link) -> str:
    art = _link_artifact(session, link)
    if art is None:
        return ""
    note = f", у нас: «{art.title}»"
    info = recording_info(art)
    if info and info.get("duration_s"):
        note += f", {info['duration_s'] // 60} мин"
    return note


def _link_artifact(session: Session, link: Link) -> Artifact | None:
    return session.scalar(select(Artifact).join(ArtifactSource).where(ArtifactSource.link_id == link.id)
                          .order_by(Artifact.parent_id.is_not(None), Artifact.id).limit(1))


async def analyze(session: Session, llm: Llm, item: Item, courses: list[Course], index: CourseIndex) -> dict:
    """Разбирает пост и применяет ответ. Возвращает, что получилось: kind, сколько задач, сколько видео в очередь."""
    source = session.get(Source, item.source_id)
    if is_noise(item):
        result = PostAnalysis(kind="noise", summary="")
        used_llm = False
    else:
        result = await llm.ask(session, TASK, VERSION, build_messages(session, item, courses, index), PostAnalysis)
        used_llm = True
    return apply(session, item, source, result, courses, used_llm)


def apply(session: Session, item: Item, source: Source, result: PostAnalysis, courses: list[Course],
          used_llm: bool = True) -> dict:
    by_key = {c.key: c for c in courses}
    # Склеивать можно с теми задачами, что были в промпте: до того, как курс угадан
    course_id = mapped_course(item)
    allowed = {t.id for t in open_tasks(session, source.user_id, course_id, exclude=_previous_tasks(session, item))}
    analysis = {"v": VERSION, "hash": text_hash(item), "kind": result.kind, "summary": result.summary,
                "llm": used_llm, "at": datetime.now(UTC).isoformat()}
    if course_id is None:
        # Курс угадывает нейронка только там, где маппинг его не дал; передумала — курс снимается
        guessed = by_key.get(result.course)
        item.course_id = guessed.id if guessed else None
        analysis["course_id"] = item.course_id

    previous = _previous_tasks(session, item)
    official = _official_deadline(session, item)
    current = is_current(item, official)
    analysis["current"] = current
    task_ids = []
    # Прошлый семестр: задачи прошлых потоков не заводим, даже если нейронка их нашла
    if result.kind != "noise" and current:
        for i, out in enumerate(result.tasks):
            reuse = session.get(Task, previous[i]) if i < len(previous) else None
            task = apply_task(session, out, user_id=source.user_id, course_id=item.course_id, allowed_same=allowed,
                              reuse=reuse, item_id=item.id,
                              official_deadline=official.starts_at if official and len(result.tasks) == 1 else None)
            if official and len(result.tasks) == 1:
                official.task_id = task.id
            task_ids.append(task.id)
    analysis["tasks"] = task_ids

    queued = 0
    downloads = []
    for d in result.downloads:
        entry = d.model_dump()
        link = next((l for l in item.links if l.url == d.url or l.url.rstrip("/") == d.url.rstrip("/")), None)
        art = _link_artifact(session, link) if link and link.kind == "video" else None
        if d.download and art is not None and video.is_external_video(art) and current:
            info = recording_info(art)
            if info and (info.get("duration_s") or 0) > MAX_VIDEO_COPY_S:
                entry["skipped"] = "длиннее 2 часов"
            else:
                before = ((art.meta_json or {}).get("save") or {}).get("status")
                video.queue_copy(session, art, by="llm", reason=d.reason or None)
                queued += before is None
        downloads.append(entry)
    analysis["downloads"] = downloads
    item.analysis_json = analysis
    session.flush()
    return {"kind": result.kind, "tasks": len(task_ids), "queued": queued, "llm": used_llm}


def _previous_tasks(session: Session, item: Item) -> list[int]:
    """Задачи прошлого разбора этого поста или его прежней версии: их обновляем, а не плодим новые."""
    own = (item.analysis_json or {}).get("tasks")
    if own:
        return own
    if not item.revision_key:
        return []
    older = session.scalars(select(Item).where(Item.source_id == item.source_id, Item.revision_key == item.revision_key,
                                               Item.id != item.id).order_by(Item.created_at.desc(), Item.id.desc()))
    for o in older:
        if (o.analysis_json or {}).get("tasks"):
            return o.analysis_json["tasks"]
    return []


def _official_deadline(session: Session, item: Item) -> Event | None:
    """Срок задания из самого источника (eLearn), если он есть: он главнее срока, который поняла нейронка."""
    for e in session.scalars(select(Event).where(Event.source_id == item.source_id, Event.kind == "deadline",
                                                 Event.removed_at.is_(None))):
        if (e.meta_json or {}).get("item_id") == item.id:
            return e
    return None
