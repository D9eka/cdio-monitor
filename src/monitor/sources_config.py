"""sources.yaml: программа, курсы, источники и маппинг источник → курс.

Файл — источник правды для конфигурации. apply_sources() приводит БД к нему и идемпотентен.
"""

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.models import Course, CourseSource, Program, Source, User


class ProgramCfg(BaseModel):
    code: str
    name: str


class CourseCfg(BaseModel):
    key: str
    name: str
    teacher: str | None = None
    elearn_id: str | None = None


class SourceCfg(BaseModel):
    # Остальные поля (chat_id, folder_url, ...) специфичны для типа и уходят в sources.config_json
    model_config = ConfigDict(extra="allow")

    type: str
    name: str
    courses: list[str] = []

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
            unknown = set(s.courses) - set(keys)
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


def apply_sources(session: Session, cfg: SourcesFile, owner_tg_id: int | None = None) -> list[Source]:
    """Создаёт или обновляет программу, курсы, источники и их связи. Возвращает источники из файла."""
    user = ensure_owner(session, owner_tg_id)

    program = session.scalar(select(Program).where(Program.code == cfg.program.code))
    if program is None:
        program = Program(code=cfg.program.code, name=cfg.program.name)
        session.add(program)
        session.flush()
    program.name = cfg.program.name

    courses_by_key: dict[str, Course] = {}
    for c in cfg.courses:
        course = session.scalar(
            select(Course).where(Course.program_id == program.id, Course.name == c.name)
        )
        if course is None:
            course = Course(program_id=program.id, name=c.name)
            session.add(course)
        course.teacher = c.teacher
        course.elearn_id = c.elearn_id
        courses_by_key[c.key] = course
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
        source.config_json = s.params

        wanted = {courses_by_key[k].id for k in s.courses}
        existing = {cs.course_id for cs in source.course_links}
        source.course_links = [cs for cs in source.course_links if cs.course_id in wanted] + [
            CourseSource(course_id=course_id) for course_id in sorted(wanted - existing)
        ]
        result.append(source)

    session.flush()
    return result
