"""eLearn: секреты, вход, клиент только на чтение, курсы, записи, файлы, ссылки."""

import asyncio
import base64
import hashlib
from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest
from cryptography.fernet import Fernet
from fake_moodle import BASE, DAY, NOW, TOKEN, FakeMoodle
from sqlalchemy import func, select

from monitor.config import Settings
from monitor.connectors.base import RawItem
from monitor.connectors.elearn import TOKEN_KIND, connector_factory
from monitor.db import make_session_factory
from monitor.elearn import auth
from monitor.elearn.client import ElearnClient, InvalidToken, NotAllowed, redact
from monitor.elearn.courses import ElearnCourse, is_current
from monitor.ingest import save_items
from monitor.models import Artifact, ArtifactEvent, ArtifactSource, Course, Credential, Event, Item, Link, Source
from monitor.normalize.html import html_to_text
from monitor.resolvers import resolve_links
from monitor.secrets import SecretsError, get_secret, init_key, put_secret
from monitor.sources_config import SourcesFile, apply_sources, ensure_owner
from monitor.sync import sync_type

CFG = {
    "program": {"code": "27.04.03", "name": "САУ"},
    "courses": [
        {"key": "pss", "name": "Проектирование сложных систем", "short_name": "ПСС"},
        {"key": "ioie", "name": "Онтология", "short_name": "ИОиЭ", "elearn_id": "102"},
    ],
    "sources": [{"type": "telegram", "name": "Чат", "chat_id": -1001, "courses": ["pss"]}],
}


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, data_dir=tmp_path / "data", secret_key=Fernet.generate_key().decode())


@pytest.fixture
def moodle():
    return FakeMoodle()


@pytest.fixture
def factory(engine, settings):
    f = make_session_factory(engine)
    with f() as s:
        apply_sources(s, SourcesFile.model_validate(CFG))
        user = ensure_owner(s, None)
        put_secret(s, settings, user.id, TOKEN_KIND, settings.elearn_url, TOKEN)
        s.commit()
    return f


def run_sync(factory, settings, moodle, cfg=CFG):
    return asyncio.run(
        sync_type(
            "elearn",
            SourcesFile.model_validate(cfg),
            settings,
            factory,
            lambda st, s: connector_factory(st, s, transport=moodle.transport()),
        )
    )


def count(factory, model, *where):
    with factory() as s:
        return s.scalar(select(func.count()).select_from(model).where(*where))


# --- секреты ---


def test_secret_roundtrip_and_ciphertext(session, settings):
    user = ensure_owner(session, None)
    put_secret(session, settings, user.id, "elearn_token", BASE, "super-token")
    session.commit()
    row = session.scalar(select(Credential))
    assert "super-token" not in row.ciphertext
    assert get_secret(session, settings, user.id, "elearn_token", BASE) == "super-token"


def test_wrong_or_missing_key(session, settings):
    user = ensure_owner(session, None)
    put_secret(session, settings, user.id, "elearn_token", BASE, "t")
    other = Settings(_env_file=None, secret_key=Fernet.generate_key().decode())
    with pytest.raises(SecretsError, match="не тот"):
        get_secret(session, other, user.id, "elearn_token", BASE)
    with pytest.raises(SecretsError, match="monitor secret init"):
        get_secret(session, Settings(_env_file=None, secret_key=None), user.id, "elearn_token", BASE)


def test_init_key(tmp_path):
    env = tmp_path / ".env"
    env.write_text("HISTORY_DAYS=30\nSECRET_KEY=\n", encoding="utf-8")
    assert init_key(env) is True
    text = env.read_text(encoding="utf-8")
    key = text.split("SECRET_KEY=")[1].strip()
    Fernet(key.encode())  # валидный ключ
    assert init_key(env) is False
    assert env.read_text(encoding="utf-8") == text  # второй раз не трогает


# --- вход ---


def token_url(passport: str, base: str = BASE, token: str = TOKEN) -> str:
    sig = hashlib.md5((base + passport).encode()).hexdigest()
    return "moodlemobile://token=" + base64.b64encode(f"{sig}:::{token}:::private".encode()).decode()


def test_parse_token_url():
    passport = auth.make_passport()
    assert auth.parse_token_url(token_url(passport), BASE, passport) == TOKEN
    console = f"Failed to launch '{token_url(passport)}' because the scheme does not have a registered handler."
    assert auth.parse_token_url(console, BASE, passport) == TOKEN
    encoded = token_url(passport).replace("=", "%3D")
    assert auth.parse_token_url(encoded, BASE, passport) == TOKEN


def test_parse_token_url_rejects_foreign_or_broken():
    with pytest.raises(auth.AuthError, match="Подпись"):
        auth.parse_token_url(token_url("другой-passport"), BASE, "мой-passport")
    with pytest.raises(auth.AuthError):
        auth.parse_token_url("moodlemobile://token=!!!", BASE, "p")
    with pytest.raises(auth.AuthError):
        auth.parse_token_url("ничего похожего", BASE, "p")


def test_launch_url():
    url = auth.launch_url(BASE + "/", "abc")
    assert url.startswith(f"{BASE}/admin/tool/mobile/launch.php?")
    assert "service=moodle_mobile_app" in url and "passport=abc" in url and "urlscheme=moodlemobile" in url


def test_login_password(moodle):
    async def go(user, pwd):
        async with httpx.AsyncClient(transport=moodle.transport()) as http:
            return await auth.login_password(http, BASE, user, pwd)

    assert asyncio.run(go("ivan", "correct")) == TOKEN
    with pytest.raises(auth.AuthError, match="Неверный"):
        asyncio.run(go("ivan", "wrong"))


# --- клиент ---


def call(moodle, function, token=TOKEN, **params):
    async def go():
        async with httpx.AsyncClient(transport=moodle.transport()) as http:
            return await ElearnClient(http, BASE, token).call(function, **params)

    return asyncio.run(go())


def test_write_functions_are_blocked_before_request(moodle):
    with pytest.raises(NotAllowed):
        call(moodle, "mod_assign_save_submission", assignmentid=7)
    assert moodle.requests == []


def test_token_only_in_post_body(moodle):
    call(moodle, "core_webservice_get_site_info")
    [req] = moodle.requests
    assert TOKEN not in str(req.url)
    assert TOKEN in req.content.decode()


def test_invalid_token(moodle):
    with pytest.raises(InvalidToken):
        call(moodle, "core_webservice_get_site_info", token="wrong")


def test_redact():
    text = f"Ошибка GET {BASE}/webservice/pluginfile.php/1/a.pdf?token={TOKEN}&x=1"
    assert TOKEN not in redact(text, TOKEN)
    assert "token=***" in redact(text, TOKEN)


# --- курсы ---


def test_is_current():
    now = datetime(2026, 11, 7, tzinfo=UTC)
    c = lambda start, end: ElearnCourse(1, "", "", start, end)  # noqa: E731
    assert is_current(c(now - timedelta(days=60), now + timedelta(days=100)), now)
    assert is_current(c(now - timedelta(days=60), None), now)
    assert not is_current(c(now - timedelta(days=800), now - timedelta(days=500)), now)
    assert not is_current(c(now - timedelta(days=300), None), now)
    assert not is_current(c(now + timedelta(days=90), None), now)  # ещё не начался

    # Курсы УрФУ переиспользуются годами: старая дата начала, но свежие задания — курс текущий
    reused = ElearnCourse(2, "", "", now - timedelta(days=2200), None, last_activity=now - timedelta(days=40))
    assert is_current(reused, now)
    stale = ElearnCourse(3, "", "", now - timedelta(days=2000), None, last_activity=now - timedelta(days=150))
    assert not is_current(stale, now)
    ended = ElearnCourse(4, "", "", now - timedelta(days=300), now - timedelta(days=60), last_activity=now - timedelta(days=10))
    assert not is_current(ended, now)


def test_old_course_with_fresh_assignments_is_matched(factory, settings, moodle):
    """ПСС создан в 2020, но задания свежие: курс текущий и угадывается по названию с двойным пробелом."""
    moodle.courses[0].update(startdate=NOW - 2200 * DAY, enddate=0, fullname="Проектирование  сложных систем ")
    run_sync(factory, settings, moodle)
    with factory() as s:
        src = s.scalar(select(Source).where(Source.type == "elearn", Source.config_json["course_id"].as_integer() == 101))
        assert src.course_links[0].course.key == "pss"


def test_sync_discovers_and_maps_courses(factory, settings, moodle):
    reports = run_sync(factory, settings, moodle)
    assert sorted(r.name for r in reports) == ["eLearn 101: Проектирование сложных систем",
                                               "eLearn 102: Инженерная онтология и эпистемология",
                                               "eLearn 104: Новый курс"]
    assert all(r.status == "ok" and not r.error for r in reports)
    with factory() as s:
        def course_of(ecourse_id):
            src = s.scalar(select(Source).where(Source.type == "elearn", Source.config_json["course_id"].as_integer() == ecourse_id))
            return src.course_links[0].course

        assert course_of(101).key == "pss"  # угадан
        assert course_of(102).key == "ioie"  # по elearn_id
        old, new = course_of(103), course_of(104)
        assert (old.key, old.status) == ("elearn-103", "archive")
        assert (new.key, new.status, new.name) == ("elearn-104", "active", "Новый курс")

    # повторно: ни новых курсов, ни новых источников
    courses, sources = count(factory, Course), count(factory, Source)
    run_sync(factory, settings, moodle)
    assert (count(factory, Course), count(factory, Source)) == (courses, sources)


def test_ignored_course_is_not_synced(factory, settings, moodle):
    cfg = {**CFG, "courses": [*CFG["courses"], {"key": "nk", "name": "НК", "elearn_id": "104", "status": "ignore"}]}
    names = [r.name for r in run_sync(factory, settings, moodle, cfg)]
    assert not any("104" in n for n in names)


# --- записи ---


def test_items(factory, settings, moodle):
    run_sync(factory, settings, moodle)
    with factory() as s:
        items = {i.external_id.split(":")[0]: i for i in s.scalars(select(Item))}
        assert set(items) == {"assign", "post", "page", "url", "label", "section"}
        essay = items["assign"]
        due = datetime.fromtimestamp(NOW + 7 * DAY, timezone(timedelta(hours=5)))
        assert f"Срок сдачи: {due:%d.%m.%Y %H:%M}" in essay.text
        assert "Написать эссе" in essay.text and "<p>" not in essay.text
        assert essay.thread_id == "mod:12"
        assert s.get(Course, essay.course_id).key == "pss"
        assert items["post"].author == "Петрова А.А."
        assert "- V-модель" in items["page"].text
        kinds = dict(s.execute(select(Link.url, Link.kind)).all())
        assert kinds["https://disk.yandex.ru/d/ESSAY"] == "yadisk"  # ссылка из HTML описания задания
        assert kinds["https://bbb.urfu.ru/playback/presentation/2.3/xyz"] == "bbb"

    before = count(factory, Item)
    reports = run_sync(factory, settings, moodle)
    assert count(factory, Item) == before
    assert sum(r.stats.items for r in reports) == 0


def test_edited_assignment_is_new_version_in_same_thread(factory, settings, moodle):
    run_sync(factory, settings, moodle)
    moodle.assignment["duedate"] += 3 * DAY  # перенесли срок
    moodle.assignment["timemodified"] = NOW
    run_sync(factory, settings, moodle)
    with factory() as s:
        versions = list(s.scalars(select(Item).where(Item.thread_id == "mod:12")))
    assert len(versions) == 2
    assert {v.revision_key for v in versions} == {"mod:12"}  # версии одного задания связаны одним ключом


def test_deadlines_through_common_contract(factory, settings, moodle):
    report = next(r for r in run_sync(factory, settings, moodle) if r.deadlines and (r.deadlines.added or r.deadlines.moved))
    assert report.deadlines.added == 1
    with factory() as s:
        [event] = s.scalars(select(Event).where(Event.kind == "deadline"))
        essay = s.scalar(select(Item).where(Item.thread_id == "mod:12"))
        assert event.starts_at.replace(tzinfo=UTC) == datetime.fromtimestamp(NOW + 7 * DAY, UTC)
        assert event.course_id == essay.course_id and event.meta_json["item_id"] == essay.id

    moodle.assignment["duedate"] += 3 * DAY  # перенесли срок
    moodle.assignment["timemodified"] = NOW
    report = next(r for r in run_sync(factory, settings, moodle) if r.deadlines and (r.deadlines.added or r.deadlines.moved))
    assert report.deadlines.moved == 1
    with factory() as s:
        [event] = s.scalars(select(Event).where(Event.kind == "deadline"))
        assert event.meta_json["history"][0]["was"] == datetime.fromtimestamp(NOW + 7 * DAY, UTC).isoformat()
        latest = s.scalar(select(Item).where(Item.thread_id == "mod:12").order_by(Item.created_at.desc()))
        assert event.meta_json["item_id"] == latest.id  # срок ведёт на последнюю версию задания


def test_assignment_files_are_attached_to_its_item(factory, settings, moodle):
    run_sync(factory, settings, moodle)
    with factory() as s:
        essay = s.scalar(select(Item).where(Item.thread_id == "mod:12"))
        attached = s.scalars(select(Artifact.title).join(ArtifactSource, ArtifactSource.artifact_id == Artifact.id)
                             .where(ArtifactSource.item_id == essay.id, Artifact.kind != "folder"))
        assert list(attached) == ["Требования.docx"]


def test_no_token(engine, settings, moodle):
    f = make_session_factory(engine)
    with f() as s:
        apply_sources(s, SourcesFile.model_validate(CFG))
        s.commit()
    with pytest.raises(RuntimeError, match="monitor elearn login"):
        run_sync(f, settings, moodle)


def test_revoked_token_gives_auth_expired(factory, settings, moodle):
    with factory() as s:
        put_secret(s, settings, ensure_owner(s, None).id, TOKEN_KIND, settings.elearn_url, "revoked")
        s.commit()
    with pytest.raises(InvalidToken):
        run_sync(factory, settings, moodle)  # список курсов уже требует рабочего токена


# --- файлы ---


def test_files(factory, settings, moodle):
    run_sync(factory, settings, moodle)
    with factory() as s:
        by_title = {a.title: a for a in s.scalars(select(Artifact))}
    lecture, req = by_title["Лекция 1.pdf"], by_title["Требования.docx"]
    assert lecture.status == req.status == "stored"
    assert by_title["Лекции"].kind == "folder" and lecture.parent_id == by_title["Лекции"].id
    assert req.parent_id == by_title["Эссе"].id
    with factory() as s:
        assert s.get(Course, lecture.course_id).key == "pss"
    assert moodle.downloads == 3
    assert all(TOKEN not in str(a.meta_json) for a in by_title.values())

    run_sync(factory, settings, moodle)
    assert moodle.downloads == 3  # без изменений ничего не качается

    with factory() as s:
        s.execute(ArtifactEvent.__table__.delete())
        s.commit()
    f = moodle.files[11][0]
    f.update(_content=b"lecture one v2", filesize=len(b"lecture one v2"), timemodified=NOW)
    del moodle.files[11][1]
    run_sync(factory, settings, moodle)
    with factory() as s:
        assert sorted(s.scalars(select(ArtifactEvent.kind))) == ["removed", "updated"]
    assert moodle.downloads == 4


# --- ссылки из чатов ---


def test_resolve_chat_links(factory, settings, moodle):
    run_sync(factory, settings, moodle)
    inline = moodle.inline_files[0]["fileurl"]
    urls = [
        f"{BASE}/mod/resource/view.php?id=11",  # модуль с файлами
        f"{BASE}/mod/assign/view.php?id=12",  # задание
        f"{BASE}/mod/label/view.php?id=13",  # модуль без записей и файлов, но из нашего курса
        f"{BASE}/course/view.php?id=101",  # курс
        f"{BASE}/enrol/index.php?id=101",  # страница записи на курс = тот же курс
        inline,  # файл из текста задания: скачивается по ссылке
        f"{BASE}/mod/resource/view.php?id=999",  # модуль из чужого курса
        f"{BASE}/pluginfile.php/777/mod_resource/content/1/чужой.pdf",  # файл без доступа
        "https://elearn.example.org/mod/page/view.php?id=1",  # чужой сайт
    ]
    with factory() as s:
        [chat] = [src for src in apply_sources(s, SourcesFile.model_validate(CFG)) if src.type == "telegram"]
        save_items(s, chat, [RawItem(f"m{i}", datetime.now(UTC), text=u) for i, u in enumerate(urls)])
        # чужой сайт классифицируется как other; для проверки ставим ему тип вручную
        s.execute(Link.__table__.update().where(Link.url.like("%example.org%")).values(kind="elearn"))
        s.commit()

    report = asyncio.run(resolve_links("elearn", factory, settings, transport=moodle.transport()))
    assert report.links == {"resolved": 6, "no_access": 3}
    with factory() as s:
        folder = s.scalar(select(Artifact).where(Artifact.title == "Лекции"))
        assert any(src.link_id for src in folder.sources)  # сообщение со ссылкой стало ещё одним источником
        biblio = s.scalar(select(Artifact).where(Artifact.title == "Библиография 2024.pdf"))
        assert biblio.status == "stored"
        assert s.scalar(select(func.count()).select_from(Artifact).where(Artifact.title == "чужой.pdf")) == 0


def test_html_to_text():
    text, urls = html_to_text("<p>Срок&nbsp;до <b>20.11</b></p><ul><li>раз</li><li>два</li></ul>"
                              "<a href='https://x.ru/a'>тут</a><script>var a=1</script>")
    assert text == "Срок до 20.11\n\n- раз\n- два\n\nтут"
    assert urls == ["https://x.ru/a"]
