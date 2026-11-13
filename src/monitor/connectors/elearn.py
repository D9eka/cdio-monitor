"""Коннектор eLearn (Moodle): один источник = один курс eLearn.

Записи: задания, объявления форумов, страницы, ссылки, метки и описания разделов.
Moodle позволяет их редактировать (например, переносить срок), а наши записи неизменяемые,
поэтому в external_id входит время изменения или хеш содержимого: правка приходит новой
записью, а thread_id связывает все версии одного элемента курса.

Файлы (ресурсы, папки, вложения заданий) идут через общий ArtifactSync: курс и модуль —
папки-документы, файлы внутри них; новые, изменённые и удалённые отслеживаются как у Диска.
"""

import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.artifacts import ArtifactSync, Origin, RemoteFile
from monitor.config import Settings
from monitor.connectors.base import RawItem, Status
from monitor.deadlines import DeadlineIn
from monitor.elearn.client import ElearnClient, ElearnError, InvalidToken
from monitor.elearn.courses import ElearnCourse, ensure_sources, last_activity, match_courses
from monitor.ingest import course_resolver, latest_item
from monitor.models import Source, User
from monitor.normalize.html import html_to_text
from monitor.secrets import get_secret
from monitor.sources_config import SourcesFile

TOKEN_KIND = "elearn_token"
# Екатеринбург, без перехода на летнее время: сроки в тексте записей показываются по местному
LOCAL_TZ = timezone(timedelta(hours=5))
FILE_MODULES = ("resource", "folder")


class ElearnConnector:
    type = "elearn"

    def __init__(self, client: ElearnClient, course_id: int):
        self.client = client
        self.course_id = course_id
        self.host = urlsplit(client.base_url).hostname or ""
        self._contents: list[dict] | None = None
        self._assignments: list[dict] | None = None

    async def health(self) -> Status:
        try:
            await self.client.call("core_webservice_get_site_info")
        except InvalidToken:
            return Status.AUTH_EXPIRED
        except ElearnError:
            return Status.ERROR
        return Status.OK

    async def fetch_new(self, cursor: dict | None) -> tuple[list[RawItem], dict]:
        # «Всё изменённое с момента X» Moodle не отдаёт; курс небольшой, забираем целиком,
        # а повторы отсекает UNIQUE(source_id, external_id)
        items: list[RawItem] = []
        items += [self._assignment(a) for a in await self.assignments()]
        items += await self._forum_posts()
        items += [self._page(p) for p in await self._by_course("mod_page_get_pages_by_courses", "pages")]
        items += [self._url(u) for u in await self._by_course("mod_url_get_urls_by_courses", "urls")]
        contents = await self.contents()
        items += self._labels_and_sections(contents)
        # Список модулей курса: по нему резолвер ссылок понимает, что модуль из этого курса
        modules = sorted({int(m["id"]) for s in contents for m in s.get("modules") or []})
        for item in items:
            # Элемент курса правят на месте; каждая правка — новая запись, а версии связывает этот ключ
            item.revision_key = item.thread_id
        return items, {"synced_at": datetime.now(UTC).isoformat(), "modules": modules}

    async def contents(self) -> list[dict]:
        if self._contents is None:
            self._contents = await self.client.call("core_course_get_contents", courseid=self.course_id)
        return self._contents

    async def assignments(self) -> list[dict]:
        if self._assignments is None:
            data = await self.client.call("mod_assign_get_assignments", courseids=[self.course_id])
            courses = data.get("courses") or []
            self._assignments = courses[0].get("assignments", []) if courses else []
        return self._assignments

    # --- записи ---

    def _assignment(self, a: dict) -> RawItem:
        body, urls = html_to_text(a.get("intro"))
        lines = [f"Задание «{a.get('name', '')}»"]
        for field, label in (
            ("allowsubmissionsfromdate", "Приём работ с"),
            ("duedate", "Срок сдачи"),
            ("cutoffdate", "Последний срок"),
        ):
            if a.get(field):
                lines.append(f"{label}: {_local(a[field])}")
        attachments = [f.get("filename") for f in a.get("introattachments") or []]
        if attachments:
            lines.append("Файлы: " + ", ".join(attachments))
        return RawItem(
            external_id=f"assign:{a['id']}:{a.get('timemodified', 0)}",
            created_at=_ts(a.get("timemodified")),
            text="\n".join(lines) + (f"\n\n{body}" if body else ""),
            # Файлы задания показываются вложениями ниже — в шапке разметки их строка не нужна
            html=_lines_html([line for line in lines if not line.startswith("Файлы: ")]) + (a.get("intro") or ""),
            url=f"{self.client.base_url}/mod/assign/view.php?id={a['cmid']}",
            thread_id=f"mod:{a['cmid']}",
            extra_urls=urls,
            raw={"elearn": {k: a.get(k) for k in ("id", "cmid", "name", "duedate", "cutoffdate",
                                                  "allowsubmissionsfromdate", "gradingduedate", "timemodified")}},
        )

    async def _forum_posts(self) -> list[RawItem]:
        items = []
        forums = await self.client.call("mod_forum_get_forums_by_courses", courseids=[self.course_id])
        for forum in forums or []:
            data = await self.client.call("mod_forum_get_forum_discussions", forumid=forum["id"], perpage=50)
            for d in data.get("discussions") or []:
                body, urls = html_to_text(d.get("message"))
                changed = d.get("modified") or d.get("timemodified") or d.get("created", 0)
                items.append(
                    RawItem(
                        external_id=f"post:{d['id']}:{changed}",
                        created_at=_ts(d.get("created") or changed),
                        text=f"{d.get('subject') or d.get('name') or ''}\n\n{body}".strip(),
                        html=_lines_html([d.get("subject") or d.get("name") or ""]) + (d.get("message") or ""),
                        author=d.get("userfullname"),
                        author_id=str(d["userid"]) if d.get("userid") else None,
                        url=f"{self.client.base_url}/mod/forum/discuss.php?d={d['discussion']}",
                        thread_id=f"discussion:{d['discussion']}",
                        extra_urls=urls,
                        raw={"elearn": {"forum": forum.get("name"), "forum_type": forum.get("type")}},
                    )
                )
        return items

    def _page(self, p: dict) -> RawItem:
        intro, urls1 = html_to_text(p.get("intro"))
        content, urls2 = html_to_text(p.get("content"))
        return RawItem(
            external_id=f"page:{p['id']}:{p.get('timemodified', 0)}",
            created_at=_ts(p.get("timemodified")),
            text="\n\n".join(x for x in (p.get("name"), intro, content) if x),
            html=_lines_html([p.get("name") or ""]) + (p.get("intro") or "") + (p.get("content") or ""),
            url=f"{self.client.base_url}/mod/page/view.php?id={p['coursemodule']}",
            thread_id=f"mod:{p['coursemodule']}",
            extra_urls=urls1 + urls2,
        )

    def _url(self, u: dict) -> RawItem:
        intro, urls = html_to_text(u.get("intro"))
        target = u.get("externalurl") or ""
        return RawItem(
            external_id=f"url:{u['id']}:{u.get('timemodified', 0)}",
            created_at=_ts(u.get("timemodified")),
            text="\n".join(x for x in (u.get("name"), target, intro) if x),
            html=_lines_html([u.get("name") or ""]) + (f'<p><a href="{escape(target)}">{escape(target)}</a></p>' if target else "")
            + (u.get("intro") or ""),
            url=f"{self.client.base_url}/mod/url/view.php?id={u['coursemodule']}",
            thread_id=f"mod:{u['coursemodule']}",
            extra_urls=[target, *urls] if target else urls,
        )

    def _labels_and_sections(self, contents: list[dict]) -> list[RawItem]:
        """Метки и описания разделов часто содержат задания и ссылки, а времени изменения у них нет:
        версию задаёт хеш текста."""
        now = datetime.now(UTC)
        items = []
        for section in contents:
            text, urls = html_to_text(section.get("summary"))
            if text:
                items.append(self._hashed(f"section:{section['id']}", section.get("name"), text, urls, now,
                                          f"{self.client.base_url}/course/view.php?id={self.course_id}#section-{section.get('section', '')}",
                                          html=section.get("summary")))
            for m in section.get("modules") or []:
                if m.get("modname") == "label" and m.get("description"):
                    text, urls = html_to_text(m["description"])
                    if text:
                        items.append(self._hashed(f"label:{m['id']}", None, text, urls, now,
                                                  f"{self.client.base_url}/course/view.php?id={self.course_id}",
                                                  thread=f"mod:{m['id']}", html=m["description"]))
        return items

    @staticmethod
    def _hashed(key, title, text, urls, now, url, thread=None, html=None) -> RawItem:
        digest = hashlib.sha256(text.encode()).hexdigest()[:12]
        return RawItem(
            external_id=f"{key}:{digest}",
            created_at=now,
            text=f"{title}\n\n{text}" if title else text,
            html=(_lines_html([title]) if title else "") + (html or ""),
            url=url,
            thread_id=thread or key,
            extra_urls=urls,
        )

    async def _by_course(self, function: str, key: str) -> list[dict]:
        data = await self.client.call(function, courseids=[self.course_id])
        return data.get(key) or []

    # --- сроки ---

    async def deadlines(self) -> list[DeadlineIn]:
        return [
            DeadlineIn(
                external_id=f"assign:{a['id']}",
                title=a.get("name") or "Задание",
                due_at=_ts(a["duedate"]),
                url=f"{self.client.base_url}/mod/assign/view.php?id={a['cmid']}",
                thread_id=f"mod:{a['cmid']}",
            )
            for a in await self.assignments()
            if a.get("duedate")
        ]

    # --- файлы ---

    async def sync_files(self, sync: ArtifactSync, source: Source) -> None:
        origin = Origin(source_id=source.id, course_id=course_resolver(sync.session, source.id)(None))
        course_art = sync.folder(
            RemoteFile(f"elearn:{self.host}:course:{self.course_id}", title=source.name, path="/", is_folder=True),
            origin,
        )
        seen_modules = set()
        for section in await self.contents():
            for m in section.get("modules") or []:
                files = [f for f in m.get("contents") or [] if f.get("type") == "file"]
                if m.get("modname") in FILE_MODULES and files:
                    key = await self._module_files(sync, origin, course_art, m, section.get("name"), files)
                    seen_modules.add(key)
        for a in await self.assignments():
            files = a.get("introattachments") or []
            if files:
                module = {"id": a["cmid"], "name": a.get("name"), "url": f"{self.client.base_url}/mod/assign/view.php?id={a['cmid']}"}
                # Файлы задания — вложения его записи: сайт показывает их рядом с текстом задания
                item = latest_item(sync.session, source.id, f"mod:{a['cmid']}")
                own = replace(origin, item_id=item.id) if item else origin
                seen_modules.add(await self._module_files(sync, own, course_art, module, "Задания", files))
        sync.missing(course_art, seen_modules)

    async def _module_files(self, sync, origin, course_art, module, section_name, files) -> str:
        key = f"elearn:{self.host}:mod:{module['id']}"
        mod_art = sync.folder(
            RemoteFile(key, title=module.get("name") or "", path=f"/{section_name or ''}/{module.get('name') or ''}",
                       is_folder=True, meta={"url": module.get("url")}),
            origin,
            parent=course_art,
        )
        seen = set()
        for f in files:
            rf = self._remote_file(f)
            seen.add(rf.external_key)
            await sync.file(rf, origin, self._downloader(f["fileurl"]), parent=mod_art)
        sync.missing(mod_art, seen)
        return key

    def _remote_file(self, f: dict) -> RemoteFile:
        # Путь pluginfile (контекст, компонент, область, itemid, имя) однозначно задаёт файл в Moodle
        path = urlsplit(f["fileurl"]).path.replace("/webservice/pluginfile.php", "/pluginfile.php", 1)
        return RemoteFile(
            external_key=f"elearn:{self.host}{path}",
            title=f.get("filename") or "",
            path=f"{f.get('filepath') or '/'}{f.get('filename') or ''}",
            mime=f.get("mimetype"),
            size=f.get("filesize"),
            modified_at=_ts(f["timemodified"]) if f.get("timemodified") else None,
        )

    def _downloader(self, fileurl: str):
        async def download(target: Path) -> None:
            await self.client.download(fileurl, target)

        return download


class ElearnSession:
    def __init__(self, client: ElearnClient, user: User):
        self.client = client
        self.user = user

    def connector(self, source: Source) -> ElearnConnector:
        return ElearnConnector(self.client, int(source.config_json["course_id"]))

    async def discover(self, session: Session, cfg: SourcesFile) -> list[Source]:
        """Курсы, где записан пользователь, становятся источниками; синхронизируются активные."""
        return ensure_sources(session, self.user, self.client.base_url, await self.matches(session, cfg))

    async def matches(self, session: Session, cfg: SourcesFile):
        info = await self.client.call("core_webservice_get_site_info")
        data = await self.client.call("core_enrol_get_users_courses", userid=info["userid"]) or []
        # Свежесть заданий по всем курсам одним запросом: по ней видно, какие курсы идут сейчас
        assignments = await self.client.call("mod_assign_get_assignments", courseids=[c["id"] for c in data])
        activity = last_activity(assignments)
        return match_courses(session, cfg, [ElearnCourse.from_api(c, activity.get(int(c["id"]))) for c in data])


def owner(session: Session) -> User:
    # Пока пользователь один. Когда их станет несколько, токен для курса будет выбираться
    # среди пользователей, записанных на этот курс
    user = session.scalar(select(User).order_by(User.id))
    if user is None:
        raise RuntimeError("В БД нет пользователя: сначала выполните monitor sync или import с sources.yaml")
    return user


@asynccontextmanager
async def open_client(settings: Settings, session: Session, transport=None) -> AsyncIterator[tuple[ElearnClient, User]]:
    user = owner(session)
    token = get_secret(session, settings, user.id, TOKEN_KIND, settings.elearn_url)
    if token is None:
        raise RuntimeError("Нет входа в eLearn. Выполните: monitor elearn login")
    async with httpx.AsyncClient(timeout=120, transport=transport) as http:
        yield ElearnClient(http, settings.elearn_url, token), user


@asynccontextmanager
async def connector_factory(settings: Settings, session: Session, transport=None) -> AsyncIterator[ElearnSession]:
    async with open_client(settings, session, transport) as (client, user):
        yield ElearnSession(client, user)


def _ts(value: Any) -> datetime:
    return datetime.fromtimestamp(int(value), UTC) if value else datetime.now(UTC)


def _local(value: int) -> str:
    return datetime.fromtimestamp(int(value), LOCAL_TZ).strftime("%d.%m.%Y %H:%M")


def _lines_html(lines: list[str]) -> str:
    """Шапка поста (название, сроки) разметкой: первая строка — заголовок, остальные — абзац."""
    lines = [line for line in lines if line]
    if not lines:
        return ""
    head = f"<h3>{escape(lines[0])}</h3>"
    rest = "<br>".join(escape(line) for line in lines[1:])
    return head + (f"<p>{rest}</p>" if rest else "")
