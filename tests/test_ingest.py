import asyncio

from fake_telegram import FakeClient
from sqlalchemy import func, select

from monitor.connectors.telegram import TelegramConnector
from monitor.ingest import save_items
from monitor.models import Artifact, ArtifactSource, Item, Link
from monitor.sources_config import SourcesFile, apply_sources

CFG = SourcesFile.model_validate(
    {
        "program": {"code": "27.04.03", "name": "САУ"},
        "courses": [{"key": "cdio", "name": "CDIO"}, {"key": "onto", "name": "Онтологии"}],
        "sources": [
            {"type": "telegram", "name": "CDIO", "chat_id": -1001, "courses": ["cdio"]},
            {"type": "telegram", "name": "Общий", "chat_id": -1002, "courses": ["cdio", "onto"]},
        ],
    }
)


def fetch_all():
    from datetime import UTC, datetime

    conn = TelegramConnector(FakeClient(), -1001, 30, now=datetime(2026, 11, 7, tzinfo=UTC))
    return asyncio.run(conn.fetch_new(None))[0]


def count(session, model):
    return session.scalar(select(func.count()).select_from(model))


def test_saving_twice_creates_no_duplicates(session):
    cdio, _ = apply_sources(session, CFG)
    raw = fetch_all()

    first = save_items(session, cdio, raw)
    session.commit()
    assert (first.items, first.links, first.attachments) == (5, 3, 2)

    second = save_items(session, cdio, raw)
    session.commit()
    assert (second.items, second.links, second.attachments) == (0, 0, 0)
    assert count(session, Item) == 5
    assert count(session, Link) == 3
    assert count(session, Artifact) == 2
    assert count(session, ArtifactSource) == 2


def test_partial_overlap_adds_only_new(session):
    cdio, _ = apply_sources(session, CFG)
    raw = fetch_all()
    save_items(session, cdio, raw[:2])
    stats = save_items(session, cdio, raw)
    assert stats.items == len(raw) - 2
    assert count(session, Item) == len(raw)


def test_duplicates_inside_one_batch(session):
    cdio, _ = apply_sources(session, CFG)
    raw = fetch_all()
    assert save_items(session, cdio, raw + raw).items == len(raw)


def test_same_external_id_in_different_sources_is_not_a_duplicate(session):
    cdio, general = apply_sources(session, CFG)
    raw = fetch_all()
    save_items(session, cdio, raw)
    assert save_items(session, general, raw).items == len(raw)


def test_course_and_links_and_pending_artifacts(session):
    cdio, general = apply_sources(session, CFG)
    raw = fetch_all()
    save_items(session, cdio, raw)
    save_items(session, general, raw)

    item = session.scalar(select(Item).where(Item.source_id == cdio.id, Item.external_id == "200"))
    assert item.course_id is not None
    assert {(l.kind, l.status) for l in item.links} == {("yadisk", "new"), ("bbb", "new")}

    # общий источник с двумя курсами — курс не проставлен
    shared = session.scalar(select(Item).where(Item.source_id == general.id, Item.external_id == "200"))
    assert shared.course_id is None

    pdf = session.scalar(select(Artifact).where(Artifact.title == "Эссе — требования.pdf"))
    assert pdf.status == "pending" and pdf.blob_id is None
    [prov] = [s for s in pdf.sources]
    assert prov.item_id == session.scalar(
        select(Item.id).where(Item.source_id == cdio.id, Item.external_id == "203")
    )
