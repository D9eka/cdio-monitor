"""Полная копия поста на своём сайте: ссылки и картинки поста ведут на наши копии, а не наружу.

Правило одно для всех источников и опирается на provenance:
- адрес совпадает с адресом другой нашей записи (задание eLearn) → наш пост;
- по ссылке что-то скачано (artifact_sources.link_id) → верхний документ этой ссылки:
  запись пары → плеер, папка → наша папка, файл → наш документ (или сам файл);
- иначе ссылка остаётся внешней и открывается в новой вкладке.
"""

from dataclasses import dataclass
from html import escape
from html.parser import HTMLParser

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.artifacts import is_recording
from monitor.models import Artifact, ArtifactSource, Item, Link

VOID = {"br", "hr", "img"}


@dataclass
class Target:
    href: str  # наш адрес на сайте
    kind: str  # post / recording / folder / document / file
    title: str | None = None
    artifact_id: int | None = None


def local_targets(session: Session, item: Item) -> dict[str, Target]:
    """Внешний адрес из поста → наша копия."""
    result: dict[str, Target] = {}
    for link in item.links:
        target = _post_for(session, item, link.url) or _artifact_for(session, link)
        if target is not None:
            result[link.url] = target
    return result


def _post_for(session: Session, item: Item, url: str) -> Target | None:
    other = session.scalar(select(Item).where(Item.url == url, Item.id != item.id)
                           .order_by(Item.created_at.desc()).limit(1))
    if other is None:
        return None
    return Target(f"/posts/{other.id}", "post", (other.text or "").split("\n", 1)[0][:120])


def _artifact_for(session: Session, link: Link) -> Target | None:
    arts = list(session.scalars(select(Artifact).join(ArtifactSource, ArtifactSource.artifact_id == Artifact.id)
                                .where(ArtifactSource.link_id == link.id, Artifact.removed_at.is_(None))))
    if not arts:
        return None
    ids = {a.id for a in arts}
    top = next((a for a in arts if a.parent_id not in ids), arts[0])  # верхний: его родитель не из этой ссылки
    if is_recording(top):
        return Target(f"/recordings/{top.id}", "recording", top.title, top.id)
    if top.kind == "folder":
        return Target(f"/folders/{top.id}", "folder", top.title, top.id)
    if ((top.meta_json or {}).get("normalized") or {}).get("status") == "ok":
        return Target(f"/documents/{top.id}", "document", top.title, top.id)
    if top.blob_id is not None:
        return Target(f"/api/files/{top.id}", "file", top.title, top.id)
    return None


# --- замена адресов в разметке ---


class _Rewriter(HTMLParser):
    def __init__(self, targets: dict[str, Target]):
        super().__init__(convert_charrefs=True)
        self.targets = targets
        self.out: list[str] = []

    def handle_starttag(self, tag, attrs):
        self.out.append(self._tag(tag, dict(attrs)))

    def handle_startendtag(self, tag, attrs):
        self.out.append(self._tag(tag, dict(attrs)))

    def handle_endtag(self, tag):
        if tag not in VOID:
            self.out.append(f"</{tag}>")

    def handle_data(self, data):
        self.out.append(escape(data, quote=False))

    def _tag(self, tag: str, attrs: dict) -> str:
        if tag == "a" and attrs.get("href"):
            target = self.targets.get(attrs["href"])
            if target is not None:
                attrs = {**attrs, "title": f"У нас: {target.title or target.kind}. Оригинал: {attrs['href']}",
                         "href": target.href, "data-local": target.kind}
                if target.kind == "file":
                    attrs["target"] = "_blank"
            else:
                attrs = {**attrs, "target": "_blank"}
        elif tag == "img" and attrs.get("src"):
            target = self.targets.get(attrs["src"])
            if target is not None and target.artifact_id is not None:
                attrs = {**attrs, "src": f"/api/files/{target.artifact_id}", "title": attrs.get("title") or target.title}
        rendered = "".join(f' {k}="{escape(str(v))}"' for k, v in attrs.items() if v is not None)
        return f"<{tag}{rendered}>"


def rewrite_html(html: str | None, targets: dict[str, Target]) -> str | None:
    """Разметка поста с нашими адресами вместо внешних (разметка уже очищена при сохранении)."""
    if not html:
        return None
    parser = _Rewriter(targets)
    parser.feed(html)
    parser.close()
    return "".join(parser.out)
