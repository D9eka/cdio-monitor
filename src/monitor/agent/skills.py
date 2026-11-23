"""Система навыков ИИ-агента (SKILL.md).

Навыки хранятся в формате папок с файлом SKILL.md (YAML frontmatter + markdown-инструкция):
- встроенные: src/monitor/agent/builtin_skills/<name>/SKILL.md
- пользовательские и созданные агентом: data/agent/skills/<name>/SKILL.md

Пользовательский навык с тем же name переопределяет встроенный.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from monitor.agent.workspace import WorkspaceError, scope_root
from monitor.config import Settings

BUILTIN_DIR = Path(__file__).resolve().parent / "builtin_skills"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,60}$")


@dataclass
class Skill:
    name: str
    title: str
    description: str
    icon: str = "✨"
    color: str = "blue"
    prompts: list[str] = field(default_factory=list)
    instructions: str = ""
    builtin: bool = False
    raw: str = ""

    def to_dict(self, *, include_body: bool = False) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "icon": self.icon,
            "color": self.color,
            "prompts": self.prompts,
            "builtin": self.builtin,
        }
        if include_body:
            d["instructions"] = self.instructions
            d["raw"] = self.raw
        return d


def _parse_skill_md(text: str, fallback_name: str, *, builtin: bool) -> Skill:
    meta: dict[str, Any] = {}
    body = text.strip()
    if body.startswith("---"):
        parts = body.split("---", 2)
        if len(parts) == 3:
            try:
                loaded = yaml.safe_load(parts[1])
                if isinstance(loaded, dict):
                    meta = loaded
            except yaml.YAMLError:
                meta = {}
            body = parts[2].strip()
    name = str(meta.get("name") or fallback_name).strip().lower()
    prompts = meta.get("prompts") or []
    if not isinstance(prompts, list):
        prompts = []
    return Skill(
        name=name,
        title=str(meta.get("title") or name),
        description=str(meta.get("description") or ""),
        icon=str(meta.get("icon") or "✨"),
        color=str(meta.get("color") or "blue"),
        prompts=[str(p) for p in prompts if str(p).strip()],
        instructions=body,
        builtin=builtin,
        raw=text,
    )


def list_skills(settings: Settings) -> list[Skill]:
    found: dict[str, Skill] = {}
    if BUILTIN_DIR.exists():
        for p in sorted(BUILTIN_DIR.glob("*/SKILL.md")):
            s = _parse_skill_md(p.read_text(encoding="utf-8"), p.parent.name, builtin=True)
            found[s.name] = s
    user_root = scope_root(settings, "skills")
    for p in sorted(user_root.glob("*/SKILL.md")):
        s = _parse_skill_md(p.read_text(encoding="utf-8"), p.parent.name, builtin=False)
        found[s.name] = s
    return list(found.values())


def get_skill(settings: Settings, name: str) -> Skill | None:
    clean = (name or "").strip().lower()
    for s in list_skills(settings):
        if s.name == clean:
            return s
    return None


def save_skill(
    settings: Settings,
    name: str,
    *,
    title: str,
    description: str,
    instructions: str,
    icon: str = "⚡",
    color: str = "blue",
    prompts: list[str] | None = None,
) -> Skill:
    clean = re.sub(r"[^a-z0-9_-]+", "-", (name or "").strip().lower()).strip("-")
    if not NAME_RE.match(clean):
        raise WorkspaceError("Имя навыка: латиница в нижнем регистре, цифры, дефис или подчёркивание")
    fm = {
        "name": clean,
        "title": title.strip() or clean,
        "description": description.strip(),
        "icon": icon.strip() or "⚡",
        "color": color.strip() or "blue",
        "prompts": [p.strip() for p in (prompts or []) if p.strip()],
    }
    raw = "---\n" + yaml.safe_dump(fm, allow_unicode=True, sort_keys=False).strip() + "\n---\n\n" + instructions.strip() + "\n"
    root = scope_root(settings, "skills")
    target = (root / clean / "SKILL.md").resolve()
    if not target.is_relative_to(root):
        raise WorkspaceError("Некорректный путь навыка")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(raw, encoding="utf-8")
    return _parse_skill_md(raw, clean, builtin=False)


def delete_skill(settings: Settings, name: str) -> bool:
    clean = (name or "").strip().lower()
    if not NAME_RE.match(clean):
        return False
    root = scope_root(settings, "skills")
    target = (root / clean / "SKILL.md").resolve()
    if not target.is_relative_to(root) or not target.exists():
        return False
    target.unlink()
    try:
        target.parent.rmdir()
    except OSError:
        pass
    return True
