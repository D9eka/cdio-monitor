"""Краткий конспект и таймкоды глав для записи видео/пары (вкладка «Кратко» на сайте).

Использует существующий monitor.llm.Llm с кэшированием в llm_runs (повторный вызов бесплатный).
Результат сохраняется в meta.recording.summary: {v, sha, model, overview, chapters, key_points, terms, at}.
"""

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.artifacts import recording_info
from monitor.llm import Llm, schema_hint
from monitor.models import Artifact, Chunk, Course
from monitor.processing.transcripts import clock
from monitor.transcribe.run import transcript_of

VERSION = 1
TASK = "recording_summary"
MAX_CHARS = 75_000  # с запасом помещается в контекст современных LLM (64k-128k токенов)


class Chapter(BaseModel):
    model_config = ConfigDict(extra="ignore")

    t: float = Field(description="секунда начала главы по меткам [мм:сс] или [ч:мм:сс] из расшифровки")
    title: str = Field(description="короткое понятное название темы главы, до 80 символов")


class RecordingSummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    overview: str = Field(description="краткое содержание записи в 3-5 предложениях по-русски")
    chapters: list[Chapter] = Field(
        default_factory=list,
        description="оглавление записи в стиле таймкодов YouTube (обычно 5-15 крупных смысловых глав по порядку времени)",
    )
    key_points: list[str] = Field(
        default_factory=list,
        description="главные тезисы, выводы и практические договоренности (5-10 коротких пунктов)",
    )
    terms: list[str] = Field(
        default_factory=list,
        description="ключевые термины, технологии, концепции или имена, прозвучавшие в записи (до 12 штук)",
    )


SYSTEM = f"""Ты помогаешь студенту быстро разобраться в содержании видео или учебной пары.
Тебе дают расшифровку записи с метками времени [мм:сс] или [ч:мм:сс] (возможны мелкие ошибки автоматического распознавания).

Ответь строго JSON по схеме:
{schema_hint(RecordingSummary)}

Правила:
- overview: 3-5 связных предложений о чём запись и к чему пришли. Без воды («в этом видео рассказывается...»).
- chapters: смысловое оглавление по возрастанию t (в секундах). Не дроби слишком мелко: обычно 5-15 глав, первая около начала речи. Если это доклад или блок дискуссии — объединяй в одну понятную главу.
- key_points: конкретные тезисы, цифры, аргументы, выводы, организационные договорённости.
- terms: только реально значимые понятия и термины из речи (исправляй очевидные опечатки распознавания, например «системная инженерия», «контекст-инжиниринг»).
- Пиши по-русски, коротко и по делу."""


def _build_text(segments: list[tuple[float, str]]) -> str:
    lines = [f"[{clock(t)}] {text}" for t, text in segments if text.strip()]
    joined = "\n".join(lines)
    if len(joined) <= MAX_CHARS:
        return joined
    # Для сверхдлинных записей (3+ часа) равномерно сокращаем каждый абзац, сохраняя хронологию и таймкоды
    budget = max(80, MAX_CHARS // max(1, len(lines)) - 12)
    return "\n".join(f"[{clock(t)}] {text[:budget]}" for t, text in segments if text.strip())


def summary_of(folder: Artifact) -> dict | None:
    return (recording_info(folder) or {}).get("summary")


def format_chapters(chapters: list[dict]) -> str:
    """Формат таймкодов YouTube: одна строка на главу (00:00 Название)."""
    return "\n".join(f"{clock(float(c.get('t', 0)))} {c.get('title', '').strip()}" for c in chapters if c.get("title"))


async def summarize_recording(session: Session, llm: Llm, folder: Artifact, *, force: bool = False) -> dict:
    """Строит конспект и таймкоды глав для записи; при наличии свежего результата возвращает его без вызова LLM."""
    t = transcript_of(folder)
    if t.get("status") != "ok":
        raise ValueError("Сначала нужна готовая расшифровка записи")
    existing = summary_of(folder)
    if (
        not force
        and existing
        and existing.get("v") == VERSION
        and existing.get("sha") == t.get("sha")
        and existing.get("model") == llm.model
    ):
        return existing

    chunks = list(session.scalars(select(Chunk).where(Chunk.artifact_id == folder.id).order_by(Chunk.position)))
    segments = [((c.locator or {}).get("t", 0.0), c.text or "") for c in chunks]
    if not segments:
        raise ValueError("Текст расшифровки пуст")

    course = session.get(Course, folder.course_id) if folder.course_id else None
    header = [f"Название записи: {folder.title or 'Без названия'}"]
    if course is not None:
        header.append(f"Курс: {course.name} ({course.short_name or course.key}), преп. {course.teacher or 'не указан'}")
    header.append("\nРасшифровка:\n" + _build_text(segments))
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "\n".join(header)}]

    # Закрываем транзакцию до сетевого вызова LLM, чтобы SQLite не блокировалась
    if session.in_transaction():
        session.commit()

    # Если force=True и хотим сгенерировать заново — кэш llm_runs обойдётся только при смене версии,
    # иначе вернём свежий/кэшированный результат (экономит деньги при повторном клике)
    res = await llm.ask(session, TASK, VERSION, messages, RecordingSummary)
    chapters = sorted(
        [{"t": round(max(0.0, c.t), 1), "title": c.title.strip()} for c in res.chapters if c.title.strip()],
        key=lambda x: x["t"],
    )
    summary = {
        "v": VERSION,
        "sha": t.get("sha"),
        "model": llm.model,
        "overview": res.overview.strip(),
        "chapters": chapters,
        "key_points": [p.strip() for p in res.key_points if p.strip()],
        "terms": [x.strip() for x in res.terms if x.strip()],
        "at": datetime.now(UTC).isoformat(),
    }
    folder = session.get(Artifact, folder.id)
    info = dict(recording_info(folder) or {})
    info["summary"] = summary
    folder.meta_json = {**(folder.meta_json or {}), "recording": info}
    session.commit()
    return summary
