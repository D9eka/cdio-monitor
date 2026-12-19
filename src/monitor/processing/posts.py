"""Разбор постов нейронкой (VERSION = 3): класс записи, курс, задания с явными источниками (чат/файл/ссылка) и копии видео.

Один содержательный пост текущего семестра — один вызов.
В промпт идёт контекст: курс по маппингу (или список курсов), автор и преподаватель ли он,
соседние сообщения чата (±2 ч) для точного определения предмета и склейки сроков,
вложения и скачанные по ссылкам документы с маркерами [doc:ID], уже известные задачи курса (+ задачи без курса).
"""

import hashlib
import re
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from monitor.artifacts import is_pair_recording, recording_info
from monitor.llm import Llm, schema_hint
from monitor.models import Artifact, ArtifactSource, Chunk, Course, Event, Item, Link, Source, Task
from monitor.processing.tasks import (
    LOCAL_TZ,
    TaskOut,
    add_task_source,
    apply_task,
    brief,
    brief_line,
    is_bare_deadline_task,
    open_tasks,
)
from monitor.resolvers import video
from monitor.updates import CourseIndex

VERSION = 3  # 3: окно соседних сообщений чата, тексты файлов по ссылкам [doc:ID], анти-шум и привязка PDF/DOCX источников
TASK = "post"
MAX_TEXT = 6000
MAX_VIDEO_COPY_S = 2 * 3600  # длиннее не ставим в очередь копий сами: решит человек
NEIGHBOR_WINDOW = timedelta(hours=2)

KINDS = {"assignment": "задание", "deadline": "срок", "material": "материал", "announcement": "объявление",
         "question": "вопрос", "noise": "шум"}
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]

# «+», «спасибо», «ок», смайлы: короткие реплики без ссылок и цифр
_NOISE = re.compile(r"^(?:[+!.)(\s]|спасибо\w*|благодар\w*|ок(?:ей)?|хорошо|понял\w*|ясно|да|нет|ага|угу|супер|класс"
                    r"|принял\w*|добрый\s+день|здравствуйте|всем\s+привет|thx|thanks|ok|\W)+$", re.I)

# Признаки задания, сдачи или переноса срока в коротких репликах студенческого чата
_TASK_SIGNAL_RE = re.compile(
    r"(?:задани|дз\b|домашк|сдать|сдаём|сдаем|сдач|дедлайн|срок|край\s+\d{1,2}\b|отчет|отчёт|лаборатор|лаб[уыае]\b|"
    r"эссе|тест|коллоквиум|презентац|таблиц|диаграмм|bpmn|белбин|belbin|ипр\b|экзамен|зачет|зачёт|вебинар|шаблон|"
    r"кейс|прислать|пришлите|отправить|отправьте|загрузить|пройти|выполнить|подготовить|оформить|реферат|доклад|"
    r"билет|защит|анкет|опрос|форм[ауе]|регистрац|перенос|перенесли|продлили|до\s+\d{1,2}\b|"
    r"надо\s+(?:было\s+)?(?:выбрать|сделать|написать|дать|составить|решить|построить)|"
    r"к\s+(?:понедельник|вторник|сред|четверг|пятниц|суббот|воскресень|следующ|паре))",
    re.I,
)


class DownloadOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    url: str
    download: bool = Field(description="нужна ли наша копия: материал текущего курса — да; старое, чужое, реклама — нет")
    reason: str = ""


class PostAnalysis(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["assignment", "deadline", "material", "announcement", "question", "noise"]
    course: str | None = Field(None, description="ключ курса из списка, если пост или соседний контекст явно про него; иначе null")
    summary: str = Field("", description="одна строка: о чём пост")
    tasks: list[TaskOut] = Field(default_factory=list)
    downloads: list[DownloadOut] = Field(default_factory=list)


SYSTEM = f"""Ты помогаешь студенту магистратуры вести чистый список реальных учебных заданий.
Тебе дают один пост из учебного чата или со страницы курса (eLearn) и контекст: курсы, автора, дату,
соседние сообщения чата, вложенные/скачанные документы [doc:ID], ссылки и уже известные задачи.

Ответь строго JSON по схеме:
{schema_hint(PostAnalysis)}

Правила качества (строго):
- kind:
  - assignment — студентам дано конкретное учебное задание (эссе, отчёт, лаба, тест, презентация, диаграмма, билеты);
  - deadline — только сообщают или переносят срок уже известного задания;
  - material — лекции, записи пар, таймкоды видео, презентации и ссылки для чтения/изучения;
  - announcement — организационное: расписание, ссылки на созвон, аудитории, баллы в БРС, встречи;
  - question — вопрос студента в чат без постановки задания;
  - noise — болтовня, реакции, поздравления, реклама.
- ОДНО составное задание в одном посте или файле (даже из 2–5 пунктов/вопросов) = ОДНА задача в tasks,
  а подпункты перечисли внутри поля steps (не дроби один пост с одним ДЗ на несколько карточек tasks!).
- Разные задачи в одном посте создавай ТОЛЬКО если это явно независимые работы (например «Задание 1: тест Белбина» и «Задание 2: таблица ИПР» в разных файлах).
- КАТЕГОРИЧЕСКИ НЕ ЯВЛЯЮТСЯ ЗАДАНИЯМИ (tasks: []):
  1) оглавления и списки таймкодов видеозаписей лекций (даже если там обсуждается тема задания);
  2) организационные действия без сдаваемой работы: «прийти на пару/встречу», «проверить свои баллы», «скачать/посмотреть видео или мастер-класс для кругозора», «подключиться к созвону»;
  3) вопросы и обсуждения студентов между собой («а когда сдавать?», «кто сделал 3 пункт?»), личные просьбы одному человеку;
  4) голые фразы о сроке без названия самого задания («сдать задания до 23 декабря»): если в известных задачах есть то задание, поставь kind="deadline" и укажи его id в same_as; если непонятно, к какой задаче срок — верни tasks: [] (никогда не создавай задачу с пустым названием вроде «Сдать задания до 23 декабря»!).
- Соседние сообщения чата даны ТОЛЬКО для понимания курса и контекста: НЕ извлекай задачи из соседних сообщений, разбирай только основной «Текст поста» и его документы [doc:ID].
- Если задание сформулировано внутри прикреплённого документа [doc:ID] (PDF, DOCX, PPTX, веб-материал), обязательно укажи этот целочисленный ID в поле source_files задачи.
- title делай конкретным и понятным без открытия поста (плохо: «Выполнить задание 1», хорошо: «Тест Белбина и определение командных ролей»).
- Если это повтор, уточнение или перенос срока одной из «Известных задач» — обязательно поставь same_as равным её id.
- Пост из прошлого семестра (раньше начала текущего) без срока в текущем семестре: tasks [] и download=false.
- deadline считай от даты поста: «к пятнице» — ближайшая пятница после поста; «к следующей паре» — дата следующей пары курса. Время не указано — 23:59. Срок не назван — null.
- course: ключ курса из списка, если пост или соседние сообщения ветки явно указывают предмет/преподавателя.
- downloads: только по ссылкам с пометкой (video) — нужна ли локальная копия видео для текущего курса.
- Пиши по-русски, чётко и без воды."""


def is_noise(item: Item) -> bool:
    text = (item.text or "").strip()
    if item.links:
        return False
    if not text:
        return not _has_attachments(item)
    return len(text) < 45 and not re.search(r"\d", text) and bool(_NOISE.match(text))


def is_local_chat_chatter(item: Item, source: Source | None, index: CourseIndex) -> bool:
    """Короткая студенческая переписка в Telegram без ссылок, файлов и признаков задания: не гоняем локальную GPU."""
    if source is None or source.type != "telegram":
        return False
    if item.links or _has_attachments(item):
        return False
    if index.teacher_course(item.author) is not None:
        return False
    text = (item.text or "").strip()
    if len(text) >= 150:
        return False
    return not bool(_TASK_SIGNAL_RE.search(text))


def _has_attachments(item: Item) -> bool:
    from sqlalchemy.orm import object_session

    session = object_session(item)
    return session is not None and session.scalar(
        select(ArtifactSource.id).where(ArtifactSource.item_id == item.id).limit(1)) is not None


def _base_text_hash(item: Item) -> str:
    raw = (item.text or "") + "\n" + "\n".join(sorted(link.url for link in item.links))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def text_hash(item: Item) -> str:
    from sqlalchemy.orm import object_session

    parts = [(item.text or ""), "\n".join(sorted(link.url for link in item.links))]
    session = object_session(item)
    if session is not None:
        doc_tags = sorted(f"{a.id}:{a.blob_id or ''}:{a.status}" for a in _post_documents(session, item))
        if doc_tags:
            parts.append("\n".join(doc_tags))
    raw = "\n".join(parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _hash_matches(item: Item, saved_hash: str | None) -> bool:
    if not saved_hash:
        return False
    return saved_hash == text_hash(item) or saved_hash == _base_text_hash(item)


def pending(session: Session, limit: int = 0, since: datetime | None = None) -> list[Item]:
    """Последние версии постов, которые ещё не разобраны или изменились; по времени."""
    q = select(Item)
    if since is not None:
        q = q.where(Item.created_at >= since)
    hidden = {c.id for c in session.scalars(select(Course)) if c.current_status != "active"}
    items = [i for i in session.scalars(q.order_by(Item.created_at, Item.id)) if i.course_id not in hidden]
    latest: dict[tuple, Item] = {}
    for it in items:
        latest[(it.source_id, it.revision_key or f"id:{it.id}")] = it
    result = []
    for it in latest.values():
        a = it.analysis_json or {}
        if a.get("v") != VERSION or not _hash_matches(it, a.get("hash")):
            result.append(it)
    result.sort(key=lambda i: (i.created_at, i.id))
    return result[:limit] if limit else result


def semester_start(now: datetime) -> datetime:
    """Начало текущего семестра: 1 сентября или 1 февраля."""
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


def _post_documents(session: Session, item: Item) -> list[Artifact]:
    """Прямые вложения поста + документы/страницы, скачанные по ссылкам из этого поста (без папок и записей пар)."""
    direct = list(
        session.scalars(
            select(Artifact)
            .join(ArtifactSource)
            .where(ArtifactSource.item_id == item.id, Artifact.kind != "folder")
            .order_by(Artifact.id)
            .limit(6)
        )
    )
    seen = {a.id for a in direct}
    for link in item.links:
        art = _link_artifact(session, link)
        if art is not None and art.id not in seen and art.kind != "folder" and not is_pair_recording(art):
            direct.append(art)
            seen.add(art.id)
    return direct[:8]


def _neighbor_messages(session: Session, item: Item, source: Source | None) -> list[Item]:
    """До 3 предыдущих и 2 следующих сообщений того же чата/ветки в окне ±2 ч для понимания контекста."""
    if source is None or source.type not in ("telegram", "vk"):
        return []
    low = item.created_at - NEIGHBOR_WINDOW
    high = item.created_at + NEIGHBOR_WINDOW
    q = select(Item).where(
        Item.source_id == item.source_id,
        Item.id != item.id,
        Item.created_at >= low,
        Item.created_at <= high,
    )
    if item.thread_id is not None:
        q = q.where(Item.thread_id == item.thread_id)
    else:
        q = q.where(Item.thread_id.is_(None))
    around = [n for n in session.scalars(q.order_by(Item.created_at, Item.id)) if (n.text or "").strip()]
    before = [n for n in around if (n.created_at, n.id) < (item.created_at, item.id)][-3:]
    after = [n for n in around if (n.created_at, n.id) > (item.created_at, item.id)][:2]
    return before + after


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
    parent_id = None
    if item.reply_to_external_id:
        parent = session.scalar(select(Item).where(Item.source_id == item.source_id,
                                                   Item.external_id == item.reply_to_external_id))
        if parent and parent.text:
            parent_id = parent.id
            lines.append(f"Ответ на сообщение ({parent.author}): {parent.text[:600]}")

    neighbors = [n for n in _neighbor_messages(session, item, source) if n.id != parent_id]
    if neighbors:
        lines.append("\nСоседние сообщения в этом чате (±2 ч, только для контекста предмета и темы):")
        for n in neighbors:
            t_str = _local(n.created_at).strftime("%H:%M")
            who_n = n.author or "участник"
            snippet = " ".join((n.text or "").split())[:260]
            lines.append(f"- [{t_str}] {who_n}: {snippet}")

    lines.append("\nТекст поста:\n" + ((item.text or "").strip()[:MAX_TEXT] or "(без текста)"))

    files = _post_documents(session, item)
    if files:
        lines.append("\nПрикреплённые документы и материалы по ссылкам:")
        for f in files:
            chunks = list(
                session.scalars(select(Chunk).where(Chunk.artifact_id == f.id).order_by(Chunk.position).limit(4))
            )
            text = " ".join((c.text or "").strip() for c in chunks if (c.text or "").strip())
            lines.append(f"- [doc:{f.id}] «{f.title or 'документ'}»" + (f": {text[:1100]}" if text else ""))
    if item.links:
        lines.append("\nСсылки:")
        for link in item.links:
            lines.append(f"- {link.url} ({link.kind}" + _link_note(session, link) + ")")
    known = open_tasks(session, source.user_id, course_id, exclude=_previous_tasks(session, item))
    if known:
        lines.append("\nИзвестные задачи" + (" этого курса и без курса" if course else "") + ":")
        lines += [brief_line(brief(t)) for t in known]
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "\n".join(lines)}]


def _link_note(session: Session, link: Link) -> str:
    art = _link_artifact(session, link)
    if art is None:
        return ""
    note = f", у нас: «{art.title}»"
    if art.kind != "folder" and not is_pair_recording(art):
        note += f" [doc:{art.id}]"
    info = recording_info(art)
    if info and info.get("duration_s"):
        note += f", {info['duration_s'] // 60} мин"
    return note


def _link_artifact(session: Session, link: Link) -> Artifact | None:
    return session.scalar(select(Artifact).join(ArtifactSource).where(ArtifactSource.link_id == link.id)
                          .order_by(Artifact.parent_id.is_not(None), Artifact.id).limit(1))


async def analyze(session: Session, llm: Llm, item: Item, courses: list[Course], index: CourseIndex) -> dict:
    """Разбирает пост и применяет ответ. Возвращает kind, сколько задач и сколько видео поставлено в очередь."""
    source = session.get(Source, item.source_id)
    official = _official_deadline(session, item)
    if is_noise(item):
        result = PostAnalysis(kind="noise", summary="")
        used_llm = False
    elif llm.is_local and not is_current(item, official):
        # Архивные записи прошлых семестров не создают ни задач, ни копий видео: не тратим локальную GPU впустую
        fallback_kind = "material" if (item.links or _has_attachments(item)) else "announcement"
        result = PostAnalysis(kind=fallback_kind, summary="")
        used_llm = False
    elif llm.is_local and is_local_chat_chatter(item, source, index):
        result = PostAnalysis(kind="noise", summary="")
        used_llm = False
    else:
        result = await llm.ask(session, TASK, VERSION, build_messages(session, item, courses, index), PostAnalysis)
        used_llm = True
    return apply(session, item, source, result, courses, used_llm)


def best_document_locator(
    session: Session,
    artifact_id: int,
    *,
    quote: str | None = None,
    title: str | None = None,
) -> dict | None:
    """Находит локатор (страницу/слайд/лист) того чанка документа, где реально сформулировано задание."""
    chunks = list(session.scalars(select(Chunk).where(Chunk.artifact_id == artifact_id).order_by(Chunk.position)))
    if not chunks:
        return None
    quote_norm = " ".join((quote or "").lower().split())
    if len(quote_norm) >= 12:
        probe = quote_norm[:80]
        for ch in chunks:
            ch_norm = " ".join((ch.text or "").lower().split())
            if probe in ch_norm:
                return dict(ch.locator or {})
    terms = {w for w in re.findall(r"[а-яёa-z0-9]{4,}", f"{quote or ''} {title or ''}".lower())}
    if terms:
        best_chunk = None
        best_score = 0
        for ch in chunks:
            ch_words = set(re.findall(r"[а-яёa-z0-9]{4,}", (ch.text or "").lower()))
            score = len(terms & ch_words)
            if score > best_score:
                best_score = score
                best_chunk = ch
        if best_chunk is not None and best_score > 0:
            return dict(best_chunk.locator or {})
    return dict(chunks[0].locator or {}) if chunks[0].locator else None


def _match_task_documents(session: Session, item: Item, out: TaskOut, docs: list[Artifact]) -> list[tuple[Artifact, dict | None]]:
    """Определяет, из каких именно документов поста (PDF/DOCX/PPTX/веб-страница) взято задание."""
    doc_candidates = [d for d in docs if d.kind in ("document", "web") or (d.mime or "").startswith("application/")]
    if not doc_candidates:
        return []
    by_id = {d.id: d for d in doc_candidates}
    chosen: list[Artifact] = [by_id[fid] for fid in out.source_files if fid in by_id]

    if not chosen:
        quote_norm = " ".join((out.quote or "").lower().split())[:80]
        title_words = {w for w in re.findall(r"[а-яёa-z0-9]{4,}", (out.title or "").lower())}
        for d in doc_candidates:
            chunks = list(
                session.scalars(select(Chunk).where(Chunk.artifact_id == d.id).order_by(Chunk.position).limit(6))
            )
            full_text = " ".join(" ".join((c.text or "").lower().split()) for c in chunks if c.text)
            if quote_norm and len(quote_norm) >= 18 and quote_norm in full_text:
                chosen.append(d)
                continue
            d_words = {w for w in re.findall(r"[а-яёa-z0-9]{4,}", (d.title or "").lower())}
            if title_words and (title_words & d_words):
                chosen.append(d)
        # Если в посте почти нет своего текста, а прикреплён ровно один документ — задание очевидно в нём
        if not chosen and len(doc_candidates) == 1 and len((item.text or "").strip()) < 220:
            chosen.append(doc_candidates[0])

    matched: list[tuple[Artifact, dict | None]] = []
    seen_ids: set[int] = set()
    for d in chosen:
        if d.id in seen_ids:
            continue
        seen_ids.add(d.id)
        loc = best_document_locator(session, d.id, quote=out.quote, title=out.title) or {}
        loc["via_item_id"] = item.id
        matched.append((d, loc))
    return matched


def apply(session: Session, item: Item, source: Source, result: PostAnalysis, courses: list[Course],
          used_llm: bool = True) -> dict:
    by_key = {c.key: c for c in courses}
    course_id = mapped_course(item)
    allowed = {t.id for t in open_tasks(session, source.user_id, course_id, exclude=_previous_tasks(session, item))}
    analysis = {"v": VERSION, "hash": text_hash(item), "kind": result.kind, "summary": result.summary,
                "llm": used_llm, "at": datetime.now(UTC).isoformat()}
    if course_id is None:
        guessed = by_key.get(result.course)
        item.course_id = guessed.id if guessed else None
        analysis["course_id"] = item.course_id

    previous = _previous_tasks(session, item)
    official = _official_deadline(session, item)
    current = is_current(item, official)
    analysis["current"] = current
    task_ids = []
    docs = _post_documents(session, item) if current else []
    if result.kind != "noise" and current:
        valid_tasks = [
            out for out in result.tasks
            if not (is_bare_deadline_task(out) and out.same_as not in allowed and official is None)
        ]
        for i, out in enumerate(valid_tasks):
            reuse = session.get(Task, previous[i]) if i < len(previous) else None
            task = apply_task(
                session,
                out,
                user_id=source.user_id,
                course_id=item.course_id,
                allowed_same=allowed,
                reuse=reuse,
                item_id=item.id,
                official_deadline=official.starts_at if official and len(valid_tasks) == 1 else None,
            )
            for doc_art, doc_loc in _match_task_documents(session, item, out, docs):
                add_task_source(
                    session,
                    task,
                    artifact_id=doc_art.id,
                    locator=doc_loc,
                    quote=out.quote or doc_art.title,
                )
            if official and len(valid_tasks) == 1:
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
