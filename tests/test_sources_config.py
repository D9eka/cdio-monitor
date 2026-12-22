from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from monitor.models import Course, CourseSource, Program, Source, User
from monitor.sources_config import CourseCfg, SourcesFile, apply_sources, guess_course, load_sources

EXAMPLE = Path(__file__).parents[1] / "sources.example.yaml"


def counts(session):
    return tuple(
        session.scalar(select(func.count()).select_from(m)) for m in (User, Program, Course, Source, CourseSource)
    )


def test_example_file_is_valid():
    cfg = load_sources(EXAMPLE)
    assert cfg.sources[0].params == {"chat_id": -1001234567890}
    assert cfg.sources[1].topics == {"24": "ontology"}


def test_apply_is_idempotent(session):
    cfg = load_sources(EXAMPLE)
    apply_sources(session, cfg, owner_tg_id=42)
    session.commit()
    before = counts(session)
    apply_sources(session, cfg, owner_tg_id=42)
    session.commit()
    assert counts(session) == before == (1, 1, 2, 2, 2)


def test_course_mapping_follows_file(session):
    cfg = load_sources(EXAMPLE)
    [src, _] = apply_sources(session, cfg)
    session.commit()

    data = cfg.model_dump()
    data["sources"][0]["courses"] = ["ontology"]
    apply_sources(session, SourcesFile.model_validate(data))
    session.commit()

    session.refresh(src)
    assert [cs.course.key for cs in src.course_links] == ["ontology"]


def test_topics_mapping_goes_to_filter(session):
    cfg = load_sources(EXAMPLE)
    [_, forum] = apply_sources(session, cfg)
    session.commit()
    [link] = forum.course_links
    assert link.course.key == "ontology"
    assert link.filter_json == {"thread_ids": ["24"]}
    assert cfg.sources[1].params == {"chat_id": -1009876543210}  # topics не попадают в config_json


def test_course_rename_keeps_row(session):
    cfg = load_sources(EXAMPLE)
    apply_sources(session, cfg)
    session.commit()
    data = cfg.model_dump()
    data["courses"][0]["name"] = "Проектирование сложных систем"
    apply_sources(session, SourcesFile.model_validate(data))
    session.commit()
    assert session.scalar(select(func.count()).select_from(Course)) == 2
    assert session.scalar(select(Course.name).where(Course.key == "cdio")) == "Проектирование сложных систем"


@pytest.mark.parametrize(
    ("title", "key"),
    [
        ("[ЦТУП] Сидоров С.С.", "ctup"),
        ("[ПСС] Петрова А.А.", "pss"),
        ("[ПОУЖЦ] Неизвестно", "pouzhc"),
        ("[ПСИ | ПОУЖЦ] Иванов И.И.", None),  # два курса — решает человек
        ("Садыков: материалы", "pouzhc"),  # по фамилии преподавателя
        ("Важное", None),
    ],
)
def test_guess_course(title, key):
    courses = [
        CourseCfg(key="ctup", name="Цифровые технологии управления предприятием", short_name="ЦТУП", teacher="Сидоров С.С."),
        CourseCfg(key="pss", name="Проектирование сложных систем", short_name="ПСС", teacher="Петрова А.А."),
        CourseCfg(key="psi", name="Практики системной инженерии", short_name="ПСИ", teacher="Иванов И.И."),
        CourseCfg(key="pouzhc", name="ПО для управления ЖЦ", short_name="ПОУЖЦ", teacher="Садыков Фагим"),
    ]
    found = guess_course(title, courses)
    assert (found.key if found else None) == key


def test_unknown_course_is_rejected():
    with pytest.raises(ValidationError):
        SourcesFile.model_validate(
            {"program": {"code": "x", "name": "x"}, "sources": [{"type": "telegram", "name": "a", "courses": ["nope"]}]}
        )


def test_missing_file_has_clear_message(tmp_path):
    with pytest.raises(FileNotFoundError, match="sources.example.yaml"):
        load_sources(tmp_path / "sources.yaml")
