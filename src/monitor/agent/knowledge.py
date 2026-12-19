"""База знаний, граф онтологии, конфликты терминов и экспорт в Obsidian Vault (.zip).

Читает структурированную Wiki из data/agent/knowledge/ (созданную monitor agent digest):
- 100+ терминов из courses/*/glossary.md с привязкой к курсу и лекции-источнику;
- межкурсовые конфликты определений из glossary_conflicts.md;
- граф связей «курсы <-> термины <-> конфликты» для визуализации на /knowledge;
- генератор готового архива Obsidian Vault (.zip) с YAML frontmatter и [[wikilinks]].
"""

from __future__ import annotations

import io
import re
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from monitor.config import Settings

_COURSE_HEAD_RE = re.compile(r"^#\s+(.+?)(?:\s+\(([^()]+)\))?\s*$")
_COURSE_ID_RE = re.compile(r"ID курса:\s*`(\d+)`")
_TEACHER_RE = re.compile(r"Преподаватель:\s*([^|\n]+)")
_STATUS_RE = re.compile(r"Статус:\s*`([^`]+)`")
_GLOSSARY_LINE_RE = re.compile(
    r"^-\s+\*\*(.+?)\*\*\s*[:—–-]\s*(.+?)(?:\s+_\((.+?)\)_)?\s*$"
)
_CONFLICT_HEAD_RE = re.compile(r"^##\s+(.+?)(?:\s+\(([^()]+)\))?\s*$")
_CONFLICT_ITEM_RE = re.compile(r"^-\s+\*\*(.+?)\*\*\s*[:—–-]\s*(.+?)\s*$")
_UNSAFE_FS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def _knowledge_dir(settings: Settings) -> Path:
    return settings.agent_dir / "knowledge"


def _norm_term(term: str) -> str:
    return re.sub(r"\s+", " ", term.strip()).lower()


def _safe_filename(name: str, fallback: str = "note") -> str:
    cleaned = _UNSAFE_FS_RE.sub(" ", name or "").strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned[:90].strip() or fallback)


def load_courses_wiki(settings: Settings) -> list[dict[str, Any]]:
    """Список курсов из data/agent/knowledge/courses/*/overview.md."""
    courses_dir = _knowledge_dir(settings) / "courses"
    if not courses_dir.exists():
        return []

    out: list[dict[str, Any]] = []
    for cdir in sorted(courses_dir.iterdir()):
        if not cdir.is_dir():
            continue
        overview_p = cdir / "overview.md"
        glossary_p = cdir / "glossary.md"
        lectures_dir = cdir / "lectures"
        lecture_files = sorted(lectures_dir.glob("*.md")) if lectures_dir.exists() else []

        slug = cdir.name
        name = slug
        short = slug.upper()
        course_id: int | None = None
        teacher: str | None = None
        status = "active"
        overview_text = ""
        topics: list[str] = []
        exam_notes: list[str] = []

        if overview_p.exists():
            raw = overview_p.read_text(encoding="utf-8", errors="replace")
            lines = raw.splitlines()
            if lines:
                m = _COURSE_HEAD_RE.match(lines[0].strip())
                if m:
                    name = m.group(1).strip()
                    short = (m.group(2) or name).strip()
            m_id = _COURSE_ID_RE.search(raw)
            if m_id:
                course_id = int(m_id.group(1))
            m_t = _TEACHER_RE.search(raw)
            if m_t:
                t_val = m_t.group(1).strip()
                if t_val and t_val.lower() not in ("не указан", "none"):
                    teacher = t_val
            m_st = _STATUS_RE.search(raw)
            if m_st:
                status = m_st.group(1).strip()

            section = ""
            ov_parts: list[str] = []
            for line in lines[1:]:
                s = line.strip()
                if s.startswith("## "):
                    section = s[3:].strip().lower()
                    continue
                if not s:
                    continue
                if section.startswith("обзор"):
                    ov_parts.append(s)
                elif section.startswith("ключевые темы") and s.startswith("- "):
                    topics.append(s[2:].strip())
                elif "зачёт" in section or "экзамен" in section:
                    if s.startswith("- "):
                        exam_notes.append(s[2:].strip())
            overview_text = " ".join(ov_parts)

        terms_count = 0
        if glossary_p.exists():
            terms_count = sum(
                1
                for line in glossary_p.read_text(encoding="utf-8", errors="replace").splitlines()
                if _GLOSSARY_LINE_RE.match(line.strip())
            )

        out.append(
            {
                "slug": slug,
                "course_id": course_id,
                "name": name,
                "short": short,
                "teacher": teacher,
                "status": status,
                "overview": overview_text,
                "topics": topics,
                "exam_notes": exam_notes,
                "lectures_count": len(lecture_files),
                "terms_count": terms_count,
            }
        )
    return out


def load_glossaries(settings: Settings) -> list[dict[str, Any]]:
    """Все термины из courses/*/glossary.md с привязкой к курсу и источнику."""
    courses = {c["slug"]: c for c in load_courses_wiki(settings)}
    courses_dir = _knowledge_dir(settings) / "courses"
    if not courses_dir.exists():
        return []

    terms: list[dict[str, Any]] = []
    for slug, cinfo in courses.items():
        gp = courses_dir / slug / "glossary.md"
        if not gp.exists():
            continue
        for line in gp.read_text(encoding="utf-8", errors="replace").splitlines():
            m = _GLOSSARY_LINE_RE.match(line.strip())
            if not m:
                continue
            term, definition, source = m.group(1).strip(), m.group(2).strip(), (m.group(3) or "").strip()
            terms.append(
                {
                    "term": term,
                    "norm": _norm_term(term),
                    "definition": definition,
                    "source": source or None,
                    "course_slug": slug,
                    "course_id": cinfo["course_id"],
                    "course_short": cinfo["short"],
                    "course_name": cinfo["name"],
                }
            )
    return terms


def load_conflicts(settings: Settings) -> list[dict[str, Any]]:
    """Межкурсовые конфликты определений из glossary_conflicts.md."""
    path = _knowledge_dir(settings) / "glossary_conflicts.md"
    if not path.exists():
        return []

    conflicts: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    summary_lines: list[str] = []

    def _flush() -> None:
        nonlocal current, summary_lines
        if current is not None:
            current["summary"] = " ".join(summary_lines).strip()
            conflicts.append(current)
        current = None
        summary_lines = []

    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("# "):
            continue
        mh = _CONFLICT_HEAD_RE.match(line)
        if mh:
            _flush()
            term = mh.group(1).strip()
            kind = (mh.group(2) or "разные акценты").strip()
            current = {
                "term": term,
                "norm": _norm_term(term),
                "kind": kind,
                "summary": "",
                "by_course": [],
            }
            continue
        if current is None:
            continue
        mi = _CONFLICT_ITEM_RE.match(line)
        if mi:
            current["by_course"].append(
                {
                    "course": mi.group(1).strip(),
                    "definition": mi.group(2).strip(),
                }
            )
        else:
            summary_lines.append(line)

    _flush()
    return conflicts


def knowledge_overview(settings: Settings) -> dict[str, Any]:
    """Сводка базы знаний для страницы /knowledge."""
    courses = load_courses_wiki(settings)
    terms = load_glossaries(settings)
    conflicts = load_conflicts(settings)
    conflict_norms = {c["norm"] for c in conflicts}

    for t in terms:
        t["has_conflict"] = t["norm"] in conflict_norms

    return {
        "courses": courses,
        "terms": terms,
        "conflicts": conflicts,
        "stats": {
            "courses": len(courses),
            "active_courses": sum(1 for c in courses if c["status"] == "active"),
            "lectures": sum(c["lectures_count"] for c in courses),
            "terms": len(terms),
            "unique_terms": len({t["norm"] for t in terms}),
            "conflicts": len(conflicts),
        },
    }


def build_ontology_graph(
    settings: Settings,
    *,
    course_slug: str | None = None,
    conflicts_only: bool = False,
) -> dict[str, Any]:
    """Строит граф «курсы <-> термины <-> конфликты» для интерактивного Obsidian-like Graph View."""
    courses = load_courses_wiki(settings)
    terms = load_glossaries(settings)
    conflicts = load_conflicts(settings)

    course_by_short: dict[str, dict[str, Any]] = {}
    course_by_slug: dict[str, dict[str, Any]] = {}
    for c in courses:
        course_by_slug[c["slug"]] = c
        course_by_short[c["short"].lower()] = c

    # Группируем все определения по нормализованному термину
    grouped: dict[str, dict[str, Any]] = {}
    for t in terms:
        norm = t["norm"]
        entry = grouped.setdefault(
            norm,
            {
                "term": t["term"],
                "norm": norm,
                "conflict": False,
                "conflict_kind": None,
                "summary": None,
                "definitions": [],
                "courses": set(),
            },
        )
        entry["definitions"].append(
            {
                "course": t["course_short"],
                "course_slug": t["course_slug"],
                "course_id": t["course_id"],
                "definition": t["definition"],
                "source": t["source"],
            }
        )
        entry["courses"].add(t["course_short"])

    # Подмешиваем явные конфликты (даже если термин чуть иначе назван в глоссарии одного из курсов)
    for cf in conflicts:
        norm = cf["norm"]
        entry = grouped.setdefault(
            norm,
            {
                "term": cf["term"],
                "norm": norm,
                "conflict": True,
                "conflict_kind": cf["kind"],
                "summary": cf["summary"],
                "definitions": [],
                "courses": set(),
            },
        )
        entry["conflict"] = True
        entry["conflict_kind"] = cf["kind"]
        entry["summary"] = cf["summary"]
        existing_courses = {d["course"].lower() for d in entry["definitions"]}
        for item in cf["by_course"]:
            c_short = item["course"]
            c_meta = course_by_short.get(c_short.lower())
            if c_short.lower() not in existing_courses:
                entry["definitions"].append(
                    {
                        "course": c_meta["short"] if c_meta else c_short,
                        "course_slug": c_meta["slug"] if c_meta else None,
                        "course_id": c_meta["course_id"] if c_meta else None,
                        "definition": item["definition"],
                        "source": "сравнение курсов (Wiki)",
                    }
                )
            entry["courses"].add(c_meta["short"] if c_meta else c_short)

    # Любой термин, встречающийся в 2+ курсах, считаем межкурсовым узлом
    for entry in grouped.values():
        if len(entry["courses"]) >= 2:
            entry["conflict"] = True
            if not entry["conflict_kind"]:
                entry["conflict_kind"] = "общий термин"

    target_short = course_by_slug[course_slug]["short"] if course_slug and course_slug in course_by_slug else None

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    included_courses: set[str] = set()

    for norm, entry in sorted(grouped.items(), key=lambda kv: (not kv[1]["conflict"], kv[1]["term"].lower())):
        if conflicts_only and not entry["conflict"]:
            continue
        if target_short and target_short not in entry["courses"]:
            continue

        tid = f"term:{norm}"
        nodes.append(
            {
                "id": tid,
                "kind": "conflict" if entry["conflict"] else "term",
                "label": entry["term"],
                "conflict_kind": entry["conflict_kind"],
                "summary": entry["summary"],
                "courses": sorted(entry["courses"]),
                "definitions": entry["definitions"],
            }
        )
        for c_short in sorted(entry["courses"]):
            included_courses.add(c_short)
            edges.append(
                {
                    "source": f"course:{c_short}",
                    "target": tid,
                    "kind": "conflict" if entry["conflict"] else "defines",
                }
            )

    # Добавляем узлы курсов
    for c_short in sorted(included_courses):
        c_meta = course_by_short.get(c_short.lower())
        nodes.append(
            {
                "id": f"course:{c_short}",
                "kind": "course",
                "label": c_short,
                "full_name": c_meta["name"] if c_meta else c_short,
                "course_slug": c_meta["slug"] if c_meta else None,
                "course_id": c_meta["course_id"] if c_meta else None,
                "teacher": c_meta["teacher"] if c_meta else None,
                "lectures_count": c_meta["lectures_count"] if c_meta else 0,
                "terms_count": c_meta["terms_count"] if c_meta else 0,
            }
        )

    return {
        "nodes": nodes,
        "edges": edges,
        "counts": {
            "courses": len(included_courses),
            "terms": sum(1 for n in nodes if n["kind"] == "term"),
            "conflicts": sum(1 for n in nodes if n["kind"] == "conflict"),
        },
    }


def export_obsidian_zip(settings: Settings) -> bytes:
    """Собирает готовый Obsidian Vault (.zip) с YAML frontmatter и [[wikilinks]] для Graph View."""
    kdir = _knowledge_dir(settings)
    overview = knowledge_overview(settings)
    courses = overview["courses"]
    terms = overview["terms"]
    conflicts = overview["conflicts"]

    conflict_by_norm = {c["norm"]: c for c in conflicts}
    terms_by_norm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in terms:
        terms_by_norm[t["norm"]].append(t)
    for cf in conflicts:
        if cf["norm"] not in terms_by_norm:
            terms_by_norm[cf["norm"]] = [
                {
                    "term": cf["term"],
                    "norm": cf["norm"],
                    "definition": item["definition"],
                    "source": None,
                    "course_short": item["course"],
                    "course_name": item["course"],
                }
                for item in cf["by_course"]
            ]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # 1. Главная карта программы
        map_lines = [
            "---",
            "type: moc",
            "tags: [monitor, cdio-se, index]",
            "---",
            "",
            "# Карта базы знаний «Монитор» (CDIO SE)",
            "",
            f"- Курсов в базе: **{overview['stats']['courses']}** (активных: {overview['stats']['active_courses']})",
            f"- Переваренных лекций: **{overview['stats']['lectures']}**",
            f"- Терминов в глоссариях: **{overview['stats']['terms']}** (уникальных: {overview['stats']['unique_terms']})",
            f"- Конфликтов терминов между курсами: **{overview['stats']['conflicts']}** → [[01 - Конфликты терминов]]",
            "",
            "## Курсы",
            "",
        ]
        for c in courses:
            safe_c = _safe_filename(c["short"])
            teacher_part = f" — {c['teacher']}" if c["teacher"] else ""
            map_lines.append(
                f"- [[Курсы/{safe_c}/Обзор|{c['short']} — {c['name']}]]{teacher_part} "
                f"(лекций: {c['lectures_count']}, терминов: {c['terms_count']})"
            )
        zf.writestr("00 - Карта программы.md", "\n".join(map_lines) + "\n")

        # 2. Конфликты терминов
        cf_lines = [
            "---",
            "type: conflicts-moc",
            "tags: [monitor, conflicts, ontology]",
            "---",
            "",
            "# Конфликты и расхождения терминов между курсами",
            "",
            "Ниже собраны понятия, которые разные преподаватели и дисциплины трактуют по-разному. "
            "Каждая ссылка ведёт на атомарную карточку термина.",
            "",
        ]
        for cf in conflicts:
            safe_t = _safe_filename(cf["term"])
            cf_lines.append(f"## [[Термины/{safe_t}|{cf['term']}]] ({cf['kind']})")
            if cf["summary"]:
                cf_lines.append("")
                cf_lines.append(cf["summary"])
            cf_lines.append("")
            for item in cf["by_course"]:
                safe_c = _safe_filename(item["course"])
                cf_lines.append(f"- **[[Курсы/{safe_c}/Обзор|{item['course']}]]**: {item['definition']}")
            cf_lines.append("")
        zf.writestr("01 - Конфликты терминов.md", "\n".join(cf_lines) + "\n")

        # 3. Атомарные заметки по каждому термину (чтобы в Obsidian строился богатый граф!)
        for norm, defs in sorted(terms_by_norm.items(), key=lambda kv: kv[1][0]["term"].lower()):
            display_term = defs[0]["term"]
            safe_t = _safe_filename(display_term)
            cf = conflict_by_norm.get(norm)
            course_shorts = sorted({d["course_short"] for d in defs} | ({x["course"] for x in cf["by_course"]} if cf else set()))
            tags = ["term", "conflict"] if cf else ["term"]
            lines = [
                "---",
                "type: term",
                f"conflict: {'true' if cf else 'false'}",
                f"courses: [{', '.join(course_shorts)}]",
                f"tags: [{', '.join(tags)}]",
                "---",
                "",
                f"# {display_term}",
                "",
            ]
            if cf:
                lines.append(f"> [!warning] Межкурсовое расхождение ({cf['kind']})")
                if cf["summary"]:
                    lines.append(f"> {cf['summary']}")
                lines.append("> См. также: [[01 - Конфликты терминов]]")
                lines.append("")

            lines.append("## Определения по курсам")
            lines.append("")
            seen_c: set[str] = set()
            for d in defs:
                safe_c = _safe_filename(d["course_short"])
                src_note = f" _({d['source']})_" if d.get("source") else ""
                lines.append(f"- **[[Курсы/{safe_c}/Обзор|{d['course_short']}]]**: {d['definition']}{src_note}")
                seen_c.add(d["course_short"].lower())
            if cf:
                for item in cf["by_course"]:
                    if item["course"].lower() not in seen_c:
                        safe_c = _safe_filename(item["course"])
                        lines.append(f"- **[[Курсы/{safe_c}/Обзор|{item['course']}]]**: {item['definition']}")
            zf.writestr(f"Термины/{safe_t}.md", "\n".join(lines) + "\n")

        # 4. Папки курсов: Обзор, Глоссарий с wikilinks, Лекции
        for c in courses:
            slug = c["slug"]
            safe_c = _safe_filename(c["short"])
            cdir = kdir / "courses" / slug

            ov_p = cdir / "overview.md"
            if ov_p.exists():
                ov_body = ov_p.read_text(encoding="utf-8", errors="replace")
                ov_out = (
                    f"---\ntype: course\ncourse: {c['short']}\nstatus: {c['status']}\ntags: [course]\n---\n\n"
                    f"[[00 - Карта программы|← Карта программы]] · [[Курсы/{safe_c}/Глоссарий|Глоссарий курса]]\n\n"
                    + ov_body
                )
                zf.writestr(f"Курсы/{safe_c}/Обзор.md", ov_out)

            # Глоссарий курса со ссылками на карточки терминов
            course_terms = [t for t in terms if t["course_slug"] == slug]
            if course_terms:
                gl_lines = [
                    "---",
                    "type: glossary",
                    f"course: {c['short']}",
                    "tags: [glossary]",
                    "---",
                    "",
                    f"# Глоссарий: [[Курсы/{safe_c}/Обзор|{c['name']} ({c['short']})]]",
                    "",
                ]
                for t in course_terms:
                    safe_t = _safe_filename(t["term"])
                    src_note = f" _({t['source']})_" if t["source"] else ""
                    badge = " ⚠️" if t["norm"] in conflict_by_norm else ""
                    gl_lines.append(f"- **[[Термины/{safe_t}|{t['term']}]]**{badge}: {t['definition']}{src_note}")
                zf.writestr(f"Курсы/{safe_c}/Глоссарий.md", "\n".join(gl_lines) + "\n")

            # Переваренные лекции курса
            lect_dir = cdir / "lectures"
            if lect_dir.exists():
                for lp in sorted(lect_dir.glob("*.md")):
                    raw_l = lp.read_text(encoding="utf-8", errors="replace")
                    first_h = next((ln[2:].strip() for ln in raw_l.splitlines() if ln.startswith("# ")), lp.stem)
                    safe_l = _safe_filename(f"{lp.stem} - {first_h}", fallback=lp.stem)
                    # Находим упомянутые термины курса, чтобы автоматически связать лекцию в Graph View
                    low_l = raw_l.lower()
                    linked_terms = [
                        f"[[Термины/{_safe_filename(t['term'])}|{t['term']}]]"
                        for t in course_terms
                        if len(t["term"]) >= 4 and t["term"].lower() in low_l
                    ][:15]
                    links_block = f"\n\n## Связанные термины\n\n" + " · ".join(linked_terms) if linked_terms else ""
                    l_out = (
                        f"---\ntype: lecture\ncourse: {c['short']}\ntags: [lecture]\n---\n\n"
                        f"[[Курсы/{safe_c}/Обзор|← {c['short']}]]\n\n"
                        + raw_l
                        + links_block
                        + "\n"
                    )
                    zf.writestr(f"Курсы/{safe_c}/Лекции/{safe_l}.md", l_out)

    return buf.getvalue()
