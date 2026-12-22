"""sources.yaml: программа, курсы, источники и маппинг источник → курс.

Файл — источник правды для конфигурации. apply_sources() приводит БД к нему и идемпотентен.
"""

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.ingest import reassign_courses
from monitor.models import Course, CourseSource, Program, Source, User


class ProgramCfg(BaseModel):
    code: str
    name: str
    start_year: int | None = None


class CourseCfg(BaseModel):
    key: str
    name: str
    short_name: str | None = None
    aliases: list[str] = []
    teacher: str | None = None
    semester: int | None = None
    assessment: str | None = None
    elearn_id: str | None = None
    status: str = "active"


class SourceCfg(BaseModel):
    # Остальные поля (chat_id, folder_url, ...) специфичны для типа и уходят в sources.config_json
    model_config = ConfigDict(extra="allow")

    type: str
    name: str
    # Курсы, к которым относится весь источник
    courses: list[str] = []
    # Темы чата → курс: {24: pss}. Сообщения из темы относятся только к этому курсу
    topics: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _topic_keys_to_str(cls, data: Any) -> Any:
        # В YAML id тем — числа, храним строками, как external_id
        if isinstance(data, dict) and isinstance(data.get("topics"), dict):
            data = {**data, "topics": {str(k): v for k, v in data["topics"].items()}}
        return data

    @property
    def params(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


class SourcesFile(BaseModel):
    program: ProgramCfg
    courses: list[CourseCfg] = []
    sources: list[SourceCfg] = []

    @model_validator(mode="after")
    def _check_refs(self) -> "SourcesFile":
        keys = [c.key for c in self.courses]
        if len(keys) != len(set(keys)):
            raise ValueError("ключи курсов в sources.yaml повторяются")
        names = [(s.type, s.name) for s in self.sources]
        if len(names) != len(set(names)):
            raise ValueError("имена источников одного типа в sources.yaml повторяются")
        for s in self.sources:
            unknown = (set(s.courses) | set(s.topics.values())) - set(keys)
            if unknown:
                raise ValueError(f"источник «{s.name}» ссылается на неизвестные курсы: {sorted(unknown)}")
        return self


def load_sources(path: Path) -> SourcesFile:
    if not path.exists():
        raise FileNotFoundError(
            f"Нет файла {path}. Скопируйте sources.example.yaml в sources.yaml и впишите свои чаты."
        )
    with path.open(encoding="utf-8") as f:
        return SourcesFile.model_validate(yaml.safe_load(f) or {})


def guess_course(title: str, courses: list[CourseCfg]) -> CourseCfg | None:
    """Угадывает курс по названию темы: «[ЦТУП] Сидоров С.С.» → курс ЦТУП.

    Сначала ищутся сокращения и псевдонимы, потом фамилия преподавателя.
    Несколько разных совпадений — None: пусть решает человек.
    """
    words = {w.lower() for w in re.findall(r"\w+", title)}
    flat = " ".join(title.lower().split())  # в названиях eLearn бывают двойные пробелы
    by_name = [
        c
        for c in courses
        if any(n.lower() in words for n in [c.short_name, *c.aliases] if n)
        or " ".join(c.name.lower().split()) in flat
    ]
    if len(by_name) == 1:
        return by_name[0]
    if by_name:
        return None
    by_teacher = [c for c in courses if c.teacher and c.teacher.split()[0].lower() in words]
    return by_teacher[0] if len(by_teacher) == 1 else None


def ensure_owner(session: Session, tg_id: int | None) -> User:
    """Пока система однопользовательская: владелец создаётся автоматически."""
    user = None
    if tg_id is not None:
        user = session.scalar(select(User).where(User.tg_id == tg_id))
    if user is None:
        user = session.scalar(select(User).order_by(User.id))
    if user is None:
        user = User(tg_id=tg_id, role="student", settings_json={})
        session.add(user)
        session.flush()
    elif tg_id is not None and user.tg_id is None:
        user.tg_id = tg_id
    return user


# Поля config_json, которые меняются на сайте и живут поверх sources.yaml
SITE_KEYS = ("paused", "removed", "course_override", "origin")


def apply_sources(session: Session, cfg: SourcesFile, owner_tg_id: int | None = None) -> list[Source]:
    """Создаёт или обновляет программу, курсы, источники и их связи; пересчитывает курсы записей.

    Возвращает источники из файла.
    """
    user = ensure_owner(session, owner_tg_id)

    program = session.scalar(select(Program).where(Program.code == cfg.program.code))
    if program is None:
        program = Program(code=cfg.program.code, name=cfg.program.name)
        session.add(program)
        session.flush()
    program.name = cfg.program.name
    program.start_year = cfg.program.start_year

    courses_by_key = {c.key: _upsert_course(session, program, c) for c in cfg.courses}
    session.flush()

    result: list[Source] = []
    for s in cfg.sources:
        source = session.scalar(
            select(Source).where(
                Source.user_id == user.id, Source.type == s.type, Source.name == s.name
            )
        )
        if source is None:
            source = Source(user_id=user.id, type=s.type, name=s.name)
            session.add(source)
            session.flush()
        # Что пользователь поменял на сайте (пауза, курс), конфиг не затирает
        site = {k: v for k, v in (source.config_json or {}).items() if k in SITE_KEYS}
        source.config_json = {**s.params, **site}
        if "course_override" not in site:
            _set_course_links(source, s, courses_by_key)
        result.append(source)

    session.flush()
    for source in result:
        reassign_courses(session, source)
    session.flush()
    return result


def _upsert_course(session: Session, program: Program, c: CourseCfg) -> Course:
    course = session.scalar(select(Course).where(Course.program_id == program.id, Course.key == c.key))
    if course is None:
        # Курс мог быть заведён до появления ключей — узнаём его по названию
        course = session.scalar(
            select(Course).where(Course.program_id == program.id, Course.name == c.name, Course.key.is_(None))
        )
    if course is None:
        course = Course(program_id=program.id)
        session.add(course)
    course.key = c.key
    course.name = c.name
    course.short_name = c.short_name
    course.aliases = list(c.aliases)
    course.teacher = c.teacher
    course.semester = c.semester
    course.assessment = c.assessment
    course.elearn_id = c.elearn_id
    course.status = c.status
    return course


def _set_course_links(source: Source, s: SourceCfg, courses_by_key: dict[str, Course]) -> None:
    """Приводит course_sources источника к конфигу: весь источник или отдельные темы."""
    wanted: dict[int, dict | None] = {}
    for key in s.courses:
        wanted[courses_by_key[key].id] = None
    for thread_id, key in s.topics.items():
        course_id = courses_by_key[key].id
        if key in s.courses:
            continue  # курс и так получает весь источник
        wanted.setdefault(course_id, {"thread_ids": []})["thread_ids"].append(thread_id)

    kept = []
    for cs in source.course_links:
        if cs.course_id in wanted:
            cs.filter_json = wanted.pop(cs.course_id)
            kept.append(cs)
    source.course_links = kept + [
        CourseSource(course_id=course_id, filter_json=flt) for course_id, flt in sorted(wanted.items())
    ]
