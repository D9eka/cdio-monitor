"""Документы Office: DOCX частями, PPTX по слайдам (с заметками), XLSX по листам."""

from pathlib import Path

from monitor.normalize.base import ChunkIn, Context, clean, split_parts


def extract_docx(path: Path, ctx: Context) -> list[ChunkIn]:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = docx.Document(str(path))
    lines: list[str] = []
    # Абзацы и таблицы в том порядке, в каком они идут в документе
    for block in document.element.body.iterchildren():
        tag = block.tag.rsplit("}", 1)[-1]
        if tag == "p":
            lines.append(Paragraph(block, document).text)
        elif tag == "tbl":
            for row in Table(block, document).rows:
                cells = []
                for cell in row.cells:
                    text = " ".join(cell.text.split())
                    if not cells or cells[-1] != text:  # объединённые ячейки повторяются
                        cells.append(text)
                lines.append(" | ".join(cells))
            lines.append("")
    return split_parts(clean("\n".join(lines)))


def extract_pptx(path: Path, ctx: Context) -> list[ChunkIn]:
    from pptx import Presentation

    chunks = []
    for n, slide in enumerate(Presentation(str(path)).slides, start=1):
        lines: list[str] = []
        for shape in slide.shapes:
            lines += _shape_text(shape)
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip() if slide.notes_slide.notes_text_frame else ""
            if notes:
                lines += ["", f"Заметки: {notes}"]
        text = clean("\n".join(lines))
        if text:
            chunks.append(ChunkIn(text, {"slide": n}))
    return chunks


def _shape_text(shape) -> list[str]:
    if shape.shape_type == 6:  # группа фигур
        return [line for s in shape.shapes for line in _shape_text(s)]
    if getattr(shape, "has_table", False) and shape.has_table:
        return [" | ".join(" ".join(c.text.split()) for c in row.cells) for row in shape.table.rows]
    if getattr(shape, "has_text_frame", False) and shape.has_text_frame:
        return [p.text for p in shape.text_frame.paragraphs]
    return []


def extract_xlsx(path: Path, ctx: Context) -> list[ChunkIn]:
    from openpyxl import load_workbook

    # Файлом, а не путём: openpyxl проверяет расширение, а в хранилище файлы лежат без него
    f = path.open("rb")
    wb = load_workbook(f, read_only=True, data_only=True)
    chunks = []
    try:
        for ws in wb.worksheets:
            rows = []
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= ctx.max_rows:
                    rows.append(f"… ещё строки, всего больше {ctx.max_rows}")
                    break
                cells = ["" if v is None else str(v) for v in row]
                while cells and not cells[-1]:
                    cells.pop()
                if cells:
                    rows.append("\t".join(cells))
            for part in split_parts("\n".join(rows)):
                part.locator = {"sheet": ws.title, **({"part": part.locator["part"]} if part.locator["part"] > 1 else {})}
                chunks.append(part)
    finally:
        wb.close()
        f.close()
    return chunks
