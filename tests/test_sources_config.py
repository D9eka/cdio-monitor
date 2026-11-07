from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from monitor.models import Course, CourseSource, Program, Source, User
from monitor.sources_config import SourcesFile, apply_sources, load_sources

EXAMPLE = Path(__file__).parents[1] / "sources.example.yaml"


def counts(session):
    return tuple(
        session.scalar(select(func.count()).select_from(m)) for m in (User, Program, Course, Source, CourseSource)
    )


def test_example_file_is_valid():
    cfg = load_sources(EXAMPLE)
    assert cfg.sources[0].params == {"chat_id": -1001234567890}


def test_apply_is_idempotent(session):
    cfg = load_sources(EXAMPLE)
    apply_sources(session, cfg, owner_tg_id=42)
    session.commit()
    before = counts(session)
    apply_sources(session, cfg, owner_tg_id=42)
    session.commit()
    assert counts(session) == before == (1, 1, 2, 2, 1)


def test_course_mapping_follows_file(session):
    cfg = load_sources(EXAMPLE)
    [src, _] = apply_sources(session, cfg)
    session.commit()

    data = cfg.model_dump()
    data["sources"][0]["courses"] = ["ontology"]
    apply_sources(session, SourcesFile.model_validate(data))
    session.commit()

    session.refresh(src)
    assert [cs.course.name for cs in src.course_links] == ["Онтологии"]


def test_unknown_course_is_rejected():
    with pytest.raises(ValidationError):
        SourcesFile.model_validate(
            {"program": {"code": "x", "name": "x"}, "sources": [{"type": "telegram", "name": "a", "courses": ["nope"]}]}
        )


def test_missing_file_has_clear_message(tmp_path):
    with pytest.raises(FileNotFoundError, match="sources.example.yaml"):
        load_sources(tmp_path / "sources.yaml")
