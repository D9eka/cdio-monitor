"""Курсы eLearn → наши курсы и источники. Новый семестр подхватывается без ручной настройки.

Порядок сопоставления: elearn_id из sources.yaml, затем угадывание по названию и сокращению
(только для курсов текущего семестра: прошлогодний курс с тем же названием не должен прилипнуть
к текущему), иначе курс создаётся из данных eLearn со статусом по датам (раздел 6.10).
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.ingest import reassign_courses
from monitor.models import Course, CourseSource, Program, Source, User
from monitor.sources_config import SourcesFile, guess_course

SOURCE_TYPE = "elearn"


@dataclass
class ElearnCourse:
    id: int
    shortname: str
    fullname: str
    startdate: datetime | None
    enddate: datetime | None
    # Последнее изменение или срок заданий курса: главный признак, что курс идёт сейчас
    last_activity: datetime | None = None

    @classmethod
    def from_api(cls, d: dict[str, Any], last_activity: datetime | None = None) -> "ElearnCourse":
        return cls(
            id=int(d["id"]),
            shortname=" ".join((d.get("shortname") or "").split()),
            fullname=" ".join((d.get("fullname") or d.get("displayname") or "").split()),
            startdate=_ts(d.get("startdate")),
            enddate=_ts(d.get("enddate")),
            last_activity=last_activity,
        )


@dataclass
class CourseMatch:
    ecourse: ElearnCourse
    course: Course
    how: str  # elearn_id / guess / created
    current: bool


def is_current(c: ElearnCourse, now: datetime) -> bool:
    """Курс текущего семестра. Ошибётся — поправляется статусом в sources.yaml.

    Даты начала в eLearn УрФУ ничего не говорят: курсы переиспользуются годами (ПСС создан в 2020
    и идёт сейчас). Поэтому главный признак — свежая активность заданий, даты только запасной.
    """
    if c.startdate and c.startdate > now + timedelta(days=30):
        return False  # ещё не начался
    if c.enddate and c.enddate < now - timedelta(days=14):
        return False  # закончился
    if c.last_activity and c.last_activity >= now - timedelta(days=120):
        return True
    return c.startdate is not None and c.startdate >= now - timedelta(days=200)


def last_activity(assignments_response: dict[str, Any]) -> dict[int, datetime]:
    """Курс → самое позднее из времени изменения и сроков его заданий."""
    result: dict[int, datetime] = {}
    for course in assignments_response.get("courses") or []:
        stamps = [
            a.get(field) or 0
            for a in course.get("assignments") or []
            for field in ("timemodified", "duedate", "allowsubmissionsfromdate")
        ]
        if any(stamps):
            result[int(course["id"])] = _ts(max(stamps))
    return result


def match_courses(
    session: Session, cfg: SourcesFile, ecourses: list[ElearnCourse], now: datetime | None = None
) -> list[CourseMatch]:
    now = now or datetime.now(UTC)
    program = session.scalar(select(Program).where(Program.code == cfg.program.code))
    by_key = {c.key: c for c in session.scalars(select(Course).where(Course.program_id == program.id))}
    by_elearn_id = {c.elearn_id: c for c in cfg.courses if c.elearn_id}

    result = []
    for ec in ecourses:
        current = is_current(ec, now)
        cfg_course = by_elearn_id.get(str(ec.id))
        how = "elearn_id"
        if cfg_course is None and current:
            cfg_course = guess_course(f"{ec.fullname} {ec.shortname}", cfg.courses)
            how = "guess"
        if cfg_course is not None:
            result.append(CourseMatch(ec, by_key[cfg_course.key], how, current))
        else:
            result.append(CourseMatch(ec, _auto_course(session, program, ec, current, by_key), "created", current))
    session.flush()
    return result


def ensure_sources(session: Session, user: User, base_url: str, matches: list[CourseMatch]) -> list[Source]:
    """Источник на каждый курс eLearn. Возвращает те, что нужно синхронизировать (курс активный)."""
    active = []
    for m in matches:
        source = session.scalar(
            select(Source).where(
                Source.user_id == user.id,
                Source.type == SOURCE_TYPE,
                Source.config_json["course_id"].as_integer() == m.ecourse.id,
            )
        )
        if source is None:
            source = Source(user_id=user.id, type=SOURCE_TYPE, name="", config_json={})
            session.add(source)
        source.name = f"eLearn {m.ecourse.id}: {m.ecourse.fullname}"[:255]
        source.config_json = {"course_id": m.ecourse.id, "url": base_url}
        session.flush()
        if [cs.course_id for cs in source.course_links] != [m.course.id]:
            source.course_links = [CourseSource(course_id=m.course.id)]
            session.flush()
            reassign_courses(session, source)  # курс сменился: уже сохранённое переезжает за ним
        if m.course.status == "active":
            active.append(source)
    session.flush()
    return active


def _auto_course(session: Session, program: Program, ec: ElearnCourse, current: bool, by_key: dict) -> Course:
    key = f"elearn-{ec.id}"
    course = by_key.get(key)
    if course is None:
        name = ec.fullname or ec.shortname or key
        taken = session.scalar(select(Course.id).where(Course.program_id == program.id, Course.name == name))
        course = Course(
            program_id=program.id,
            key=key,
            # Одноимённые курсы разных лет: различаем по id
            name=f"{name} ({ec.id})" if taken else name,
            short_name=ec.shortname[:50] or None,
            aliases=[],
            elearn_id=str(ec.id),
        )
        session.add(course)
        by_key[key] = course
    # Статус созданных автоматически курсов следует датам; чтобы закрепить, курс переносят в sources.yaml
    course.status = "active" if current else "archive"
    return course


def _ts(value: Any) -> datetime | None:
    return datetime.fromtimestamp(int(value), UTC) if value else None
