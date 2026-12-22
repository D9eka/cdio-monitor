"""Фейковый eLearn (Moodle REST API) на httpx.MockTransport. Данные можно менять между синхронизациями."""

import json
from datetime import UTC, datetime
from urllib.parse import parse_qs, quote

import httpx

BASE = "https://elearn.urfu.ru"
TOKEN = "tok-secret-123"
# Даты относительно настоящего момента: иначе со временем «текущий» курс станет архивным
NOW = int(datetime.now(UTC).timestamp())
DAY = 86400


def file_entry(path: str, name: str, content: bytes, modified: int, mime="application/pdf") -> dict:
    return {
        "type": "file",
        "filename": name,
        "filepath": "/",
        "filesize": len(content),
        "fileurl": f"{BASE}/webservice/pluginfile.php/{path}/{quote(name)}",  # как в Moodle: имя закодировано
        "timemodified": modified,
        "mimetype": mime,
        "_content": content,
    }


class FakeMoodle:
    def __init__(self):
        self.calls: list[str] = []
        self.requests: list[httpx.Request] = []
        self.downloads = 0
        self.courses = [
            # текущий семестр, угадывается как ПСС
            {"id": 101, "shortname": "ПСС-2026", "fullname": "Проектирование сложных систем",
             "startdate": NOW - 60 * DAY, "enddate": NOW + 100 * DAY},
            # задан в sources.yaml через elearn_id
            {"id": 102, "shortname": "ИОиЭ", "fullname": "Инженерная онтология и эпистемология",
             "startdate": NOW - 60 * DAY, "enddate": 0},
            # прошлогодний: в архив
            {"id": 103, "shortname": "Фил-2023", "fullname": "Философия",
             "startdate": NOW - 800 * DAY, "enddate": NOW - 500 * DAY},
            # текущий, но в sources.yaml такого нет: курс создастся сам
            {"id": 104, "shortname": "НК", "fullname": "Новый курс",
             "startdate": NOW - 30 * DAY, "enddate": NOW + 120 * DAY},
        ]
        self.files = {
            11: [file_entry("500/mod_resource/content/1", "Лекция 1.pdf", b"lecture one", NOW - 10 * DAY),
                 file_entry("500/mod_resource/content/1", "Лекция 2.pdf", b"lecture two", NOW - 9 * DAY)],
        }
        # Файлы, вставленные прямо в текст задания: в списках модулей их нет, только ссылкой
        self.inline_files = [file_entry("600/mod_assign/intro", "Библиография 2024.pdf", b"biblio", NOW - 5 * DAY)]
        self.assignment = {
            "id": 7, "cmid": 12, "course": 101, "name": "Эссе", "intro": "<p>Написать эссе, см. <a href='https://disk.yandex.ru/d/ESSAY'>шаблон</a></p>",
            "duedate": NOW + 7 * DAY, "cutoffdate": 0, "allowsubmissionsfromdate": NOW - DAY, "timemodified": NOW - 5 * DAY,
            "introattachments": [file_entry("600/mod_assign/introattachment/0", "Требования.docx", b"req", NOW - 5 * DAY,
                                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
        }

    # --- данные курса ---

    def contents(self, course_id: int) -> list[dict]:
        if course_id != 101:
            return [{"id": 900 + course_id, "name": "Общее", "section": 0, "summary": "", "modules": []}]
        return [
            {"id": 1, "name": "Общее", "section": 0, "summary": "<p>Пары по средам, ссылки в чате</p>", "modules": [
                {"id": 13, "modname": "label", "name": "метка", "description": "<b>Коллоквиум 20.11</b>"},
            ]},
            {"id": 2, "name": "Лекции", "section": 1, "summary": "", "modules": [
                {"id": 11, "modname": "resource", "name": "Лекции", "url": f"{BASE}/mod/resource/view.php?id=11",
                 "contents": [{k: v for k, v in f.items() if k != "_content"} for f in self.files[11]]},
                self._assign_module(),
            ]},
        ]

    def _assign_module(self):
        return {"id": 12, "modname": "assign", "name": "Эссе", "url": f"{BASE}/mod/assign/view.php?id=12"}

    def respond(self, function: str, params: dict) -> object:
        course_id = int(params.get("courseids[0]") or params.get("courseid") or 0)
        if function == "core_webservice_get_site_info":
            return {"userid": 55, "fullname": "Иван Студент", "username": "ivan"}
        if function == "core_enrol_get_users_courses":
            return self.courses
        if function == "core_course_get_contents":
            return self.contents(course_id)
        if function == "mod_assign_get_assignments":
            a = {k: v for k, v in self.assignment.items()}
            a["introattachments"] = [{k: v for k, v in f.items() if k != "_content"} for f in a["introattachments"]]
            ids = [int(v) for k, v in params.items() if k.startswith("courseids[")]
            return {"courses": [{"id": i, "assignments": [a] if i == 101 else []} for i in ids]}
        if function == "mod_forum_get_forums_by_courses":
            return [{"id": 3, "course": 101, "type": "news", "name": "Объявления"}] if course_id == 101 else []
        if function == "mod_forum_get_forum_discussions":
            return {"discussions": [{
                "id": 31, "discussion": 30, "name": "Перенос пары", "subject": "Перенос пары",
                "message": "<p>Пара 12.11 переносится на 14.11</p>", "userfullname": "Петрова А.А.", "userid": 9,
                "created": NOW - 2 * DAY, "modified": NOW - 2 * DAY, "timemodified": NOW - 2 * DAY,
            }]}
        if function == "mod_page_get_pages_by_courses":
            return {"pages": [{"id": 4, "coursemodule": 14, "name": "Программа курса", "intro": "",
                               "content": "<h2>Темы</h2><ul><li>V-модель</li><li>Требования</li></ul>",
                               "timemodified": NOW - 30 * DAY}]} if course_id == 101 else {"pages": []}
        if function == "mod_url_get_urls_by_courses":
            return {"urls": [{"id": 5, "coursemodule": 15, "name": "Запись лекции",
                              "externalurl": "https://bbb.urfu.ru/playback/presentation/2.3/xyz", "intro": "",
                              "timemodified": NOW - 20 * DAY}]} if course_id == 101 else {"urls": []}
        raise AssertionError(f"неожиданный вызов {function}")

    # --- HTTP ---

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/webservice/rest/server.php":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            function = form.get("wsfunction", "")
            self.calls.append(function)
            if form.get("wstoken") != TOKEN:
                return httpx.Response(200, json={"exception": "moodle_exception", "errorcode": "invalidtoken",
                                                 "message": "Invalid token - token not found"})
            return httpx.Response(200, content=json.dumps(self.respond(function, form)))
        if path.startswith("/webservice/pluginfile.php/"):
            if request.url.params.get("token") != TOKEN:
                return httpx.Response(403)
            for f in [*self.files[11], *self.assignment["introattachments"], *self.inline_files]:
                if httpx.URL(f["fileurl"]).path == path:
                    self.downloads += 1
                    return httpx.Response(200, content=f["_content"])
            return httpx.Response(404)
        if path == "/login/token.php":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if (form.get("username"), form.get("password")) == ("ivan", "correct"):
                return httpx.Response(200, json={"token": TOKEN, "privatetoken": "priv"})
            return httpx.Response(200, json={"error": "Неверный логин или пароль", "errorcode": "invalidlogin"})
        return httpx.Response(404)
