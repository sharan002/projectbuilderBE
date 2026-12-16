"""Read-only previews of review files, so counsellors can check them without downloading.

Each function takes the file's bytes and returns JSON-ready text: the slides of a deck, the
headings and paragraphs of a report, or the file list and README of a project ZIP.
"""

from __future__ import annotations

import io
import zipfile

MAX_SLIDES = 80
MAX_BLOCKS = 400
MAX_TEXT = 1200
MAX_FILES = 600
MAX_README = 20000


def _clip(text: str, limit: int = MAX_TEXT) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def preview_pptx(data: bytes) -> dict:
    from pptx import Presentation

    prs = Presentation(io.BytesIO(data))
    slides = []
    for i, slide in enumerate(prs.slides, 1):
        if i > MAX_SLIDES:
            break
        title_shape = slide.shapes.title
        title = _clip(title_shape.text_frame.text, 200) if title_shape is not None and title_shape.has_text_frame else ""
        lines: list[str] = []
        tables: list[list[list[str]]] = []
        for shape in slide.shapes:
            if title_shape is not None and shape.shape_id == title_shape.shape_id:
                continue
            if getattr(shape, "has_table", False) and shape.has_table:
                rows = [[_clip(c.text, 160) for c in r.cells] for r in list(shape.table.rows)[:15]]
                tables.append(rows)
            elif shape.has_text_frame:
                for p in shape.text_frame.paragraphs:
                    text = _clip(p.text, 300)
                    if text:
                        lines.append(text)
        if not title and lines:
            title = lines.pop(0)[:200]
        notes = ""
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = _clip(slide.notes_slide.notes_text_frame.text, 800)
        slides.append({"n": i, "title": title, "lines": lines[:30], "tables": tables[:3], "notes": notes})
    return {"kind": "ppt", "slide_count": len(prs.slides), "slides": slides}


def preview_docx(data: bytes) -> dict:
    from docx import Document
    from docx.oxml.ns import qn

    doc = Document(io.BytesIO(data))
    names = {st.style_id: (st.name or "") for st in doc.styles if getattr(st, "style_id", None)}

    def style_of(p_el) -> str:
        ps = p_el.find(f"{qn('w:pPr')}/{qn('w:pStyle')}")
        sid = ps.get(qn("w:val")) if ps is not None else ""
        return names.get(sid, sid or "")

    blocks, words = [], 0
    for el in doc.element.body:
        if len(blocks) >= MAX_BLOCKS:
            break
        if el.tag == qn("w:p"):
            text = "".join(t.text or "" for t in el.iter(qn("w:t")))
            if not text.strip():
                continue
            words += len(text.split())
            style = style_of(el)
            level = 0
            if style.lower().startswith("heading"):
                digits = "".join(ch for ch in style if ch.isdigit())
                level = int(digits) if digits else 1
            elif style.lower() == "title":
                level = 1
            blocks.append({"type": "heading" if level else "para", "level": level, "text": _clip(text, 600 if level else MAX_TEXT)})
        elif el.tag == qn("w:tbl"):
            rows = []
            for tr in el.iter(qn("w:tr")):
                cells = ["".join(t.text or "" for t in tc.iter(qn("w:t"))) for tc in tr.iter(qn("w:tc"))]
                rows.append([_clip(c, 160) for c in cells])
                if len(rows) >= 12:
                    break
            blocks.append({"type": "table", "rows": rows})
    return {"kind": "report", "words": words, "blocks": blocks}


def preview_zip(data: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        names = [i.filename for i in infos]
        root = ""
        if names and all("/" in n for n in names):
            first = names[0].split("/", 1)[0]
            if all(n.startswith(first + "/") for n in names):
                root = first + "/"
        files = [{"path": i.filename[len(root):], "size": i.file_size} for i in infos[:MAX_FILES]]
        readme = ""
        for i in infos:
            rel = i.filename[len(root):]
            if rel.lower() == "readme.md" and i.file_size <= 2 * 1024 * 1024:
                readme = zf.read(i).decode("utf-8", errors="replace")[:MAX_README]
                break
    return {"kind": "zip", "file_count": len(infos), "total_size": sum(i.file_size for i in infos),
            "files": files, "readme": readme}


def preview(name: str, data: bytes) -> dict:
    lower = (name or "").lower()
    if lower.endswith(".pptx"):
        return preview_pptx(data)
    if lower.endswith(".docx"):
        return preview_docx(data)
    if lower.endswith(".zip"):
        return preview_zip(data)
    return {"kind": "none", "message": "A preview isn't available for this file type."}
