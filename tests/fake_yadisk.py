"""Фейковый публичный API Яндекс.Диска на httpx.MockTransport. Файлы можно менять между прогонами."""

import hashlib
import itertools
import json
import mimetypes
from datetime import UTC, datetime, timedelta

import httpx

API_PATH = "/v1/disk/public/resources"
_rid = itertools.count(1000)
_clock = itertools.count(1)


def _now():
    return (datetime(2026, 11, 1, tzinfo=UTC) + timedelta(minutes=next(_clock))).isoformat()


class FakeDisk:
    def __init__(self):
        # public_key → {path: node}; node: {"rid", "content" (None у папки), "modified"}
        self.links: dict[str, dict[str, dict]] = {}
        self.downloads = 0
        self.fail_429 = 0  # сколько раз подряд ответить 429
        self.fail_500: set[str] = set()  # public_key, на которых API падает
        self.download_errors: list[int] = []  # коды ответа сервера скачивания по очереди

    # --- наполнение ---

    def folder(self, public_key: str, files: dict[str, bytes], dirs: tuple[str, ...] = ()) -> None:
        tree = {"/": self._node(None)}
        for d in dirs:
            tree[d] = self._node(None)
        for path, content in files.items():
            tree[path] = self._node(content)
        self.links[public_key] = tree

    def file(self, public_key: str, content: bytes, name: str = "file.pdf") -> None:
        node = self._node(content)
        node["name"] = name
        self.links[public_key] = {"/": node}

    def put(self, public_key: str, path: str, content: bytes, new_rid: bool = False) -> None:
        tree = self.links[public_key]
        if path in tree and not new_rid:
            tree[path].update(content=content, modified=_now())
        else:
            tree[path] = self._node(content)

    def rename(self, public_key: str, old: str, new: str) -> None:
        tree = self.links[public_key]
        tree[new] = tree.pop(old)

    def delete(self, public_key: str, path: str) -> None:
        del self.links[public_key][path]

    def close(self, public_key: str) -> None:
        del self.links[public_key]

    @staticmethod
    def _node(content):
        return {"rid": f"rid-{next(_rid)}", "content": content, "modified": _now()}

    # --- HTTP ---

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "downloader.test":
            pk, path = request.url.params["pk"], request.url.params["path"]
            if self.download_errors:
                return httpx.Response(self.download_errors.pop(0))
            self.downloads += 1
            return httpx.Response(200, content=self.links[pk][path]["content"])

        if self.fail_429:
            self.fail_429 -= 1
            return httpx.Response(429, json={"error": "TooManyRequestsError"})
        params = request.url.params
        pk = params["public_key"]
        if pk in self.fail_500:
            return httpx.Response(500, json={"error": "InternalError"})
        tree = self.links.get(pk)
        path = params.get("path") or "/"
        if tree is None or path not in tree:
            return httpx.Response(404, json={"error": "DiskNotFoundError", "description": "Resource not found."})

        if request.url.path.endswith("/download"):
            href = httpx.URL("https://downloader.test/dl", params={"pk": pk, "path": path})
            return httpx.Response(200, json={"href": str(href)})

        res = self._resource(pk, path)
        if tree[path]["content"] is None:
            offset, limit = int(params.get("offset", 0)), int(params.get("limit", 20))
            children = sorted(p for p in tree if p != path and p.rsplit("/", 1)[0] == path.rstrip("/"))
            res["_embedded"] = {
                "items": [self._resource(pk, p) for p in children[offset : offset + limit]],
                "total": len(children),
                "offset": offset,
                "limit": limit,
                "path": path,
            }
        return httpx.Response(200, content=json.dumps(res))

    def _resource(self, pk: str, path: str) -> dict:
        node = self.links[pk][path]
        name = node.get("name") or (path.rsplit("/", 1)[-1] if path != "/" else "Папка")
        res = {
            "name": name,
            "path": path,
            "resource_id": node["rid"],
            "modified": node["modified"],
            "public_url": pk,
            "type": "dir" if node["content"] is None else "file",
        }
        if node["content"] is not None:
            res.update(
                size=len(node["content"]),
                sha256=hashlib.sha256(node["content"]).hexdigest(),
                mime_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
            )
        return res
