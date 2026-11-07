from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from monitor import models  # noqa: F401  регистрирует таблицы в Base.metadata
from monitor.db import Base, make_engine, make_session_factory

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def engine():
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine) -> Session:
    with make_session_factory(engine)() as s:
        yield s
