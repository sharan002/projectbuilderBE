"""Builds a project report (.docx), inside the college's Word template when the team gave one.

Headers and footers (where college letterheads usually live) and styles come from the template.
Claude decides how many of the template's leading blocks to keep (typically the cover page) and
which of them are fields to fill; the rest of the body is replaced by the generated chapters.
"""

from __future__ import annotations

import io

MAX_DESCRIBED_BLOCKS = 80


def _blocks(doc):
    from docx.oxml.ns import qn

    return [el for el in doc.element.body if el.tag in (qn("w:p"), qn("w:tbl"))]


def _text(el) -> str:
    from docx.oxml.ns import qn

    return "".join(t.text or "" for t in el.iter(qn("w:t")))


def describe_docx(data: bytes) -> dict:
    from docx import Document
    from docx.oxml.ns import qn

    doc = Document(io.BytesIO(data))
    blocks = []
    for i, el in enumerate(_blocks(doc)[:MAX_DESCRIBED_BLOCKS]):
        kind = "table" if el.tag == qn("w:tbl") else "paragraph"
        style = ""
        if kind == "paragraph":
            ps = el.find(qn("w:pPr"))
            sid = ps.find(qn("w:pStyle")) if ps is not None else None
            style = sid.get(qn("w:val")) if sid is not None else ""
        blocks.append({"index": i, "kind": kind, "style": style, "text": " ".join(_text(el).split())[:200]})
    header_text = []
    for section in doc.sections[:2]:
        for p in section.header.paragraphs:
            if p.text.strip():
                header_text.append(p.text.strip()[:120])
    return {"block_count": len(_blocks(doc)), "blocks": blocks, "header_text": header_text[:6]}


def _set_paragraph_text(p_el, text: str) -> None:
    from docx.oxml.ns import qn

    runs = p_el.findall(qn("w:r"))
    if not runs:
        from docx.text.paragraph import Paragraph

        Paragraph(p_el, None).add_run(text)
        return
    first = runs[0]
    for r in runs[1:]:
        p_el.remove(r)
    for t in first.findall(qn("w:t")):
        first.remove(t)
    for br in first.findall(qn("w:br")):
        first.remove(br)
    from docx.text.run import Run

    Run(first, None).text = text


def _style_or_none(doc, name: str):
    try:
        return doc.styles[name]
    except KeyError:
        return None


def build_report(template: bytes | None, plan: dict, cover: dict) -> bytes:
    """`plan` follows content.REPORT_SCHEMA; `cover` is used when there is no template cover page."""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
    from docx.oxml.ns import qn
    from docx.shared import Pt

    doc = Document(io.BytesIO(template)) if template else Document()
    blocks = _blocks(doc)
    keep = max(0, min(int(plan.get("keep_blocks") or 0), len(blocks))) if template else 0

    fills = {f["index"]: f["text"] for f in plan.get("fills") or [] if isinstance(f.get("index"), int)}
    for i, el in enumerate(blocks[:keep]):
        if i in fills and el.tag == qn("w:p"):
            _set_paragraph_text(el, fills[i])
    for el in blocks[keep:]:
        ppr = el.find(qn("w:pPr")) if el.tag == qn("w:p") else None
        if ppr is not None and ppr.find(qn("w:sectPr")) is not None:
            for child in list(el):  # keep the section break, drop the content
                if child.tag != qn("w:pPr"):
                    el.remove(child)
        else:
            el.getparent().remove(el)

    if keep:
        doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
    else:
        _cover_page(doc, cover)

    bullet_style = _style_or_none(doc, "List Bullet")
    table_style = _style_or_none(doc, "Table Grid")
    for block in plan.get("blocks") or []:
        kind = block.get("type")
        text = (block.get("text") or "").strip()
        if kind in ("heading1", "heading2"):
            level = 1 if kind == "heading1" else 2
            if _style_or_none(doc, f"Heading {level}") is not None:
                doc.add_heading(text, level=level)
            else:
                run = doc.add_paragraph().add_run(text)
                run.bold = True
                run.font.size = Pt(16 if level == 1 else 13)
        elif kind == "bullet":
            if bullet_style is not None:
                doc.add_paragraph(text, style=bullet_style)
            else:
                doc.add_paragraph("• " + text)
        elif kind == "table" and block.get("columns"):
            cols = block["columns"][:6]
            rows = [(list(r) + [""] * len(cols))[: len(cols)] for r in (block.get("rows") or [])[:40]]
            table = doc.add_table(rows=len(rows) + 1, cols=len(cols))
            if table_style is not None:
                table.style = table_style
            for c, name in enumerate(cols):
                cell = table.cell(0, c)
                cell.text = name
                for r in cell.paragraphs[0].runs:
                    r.bold = True
            for r_i, row in enumerate(rows, start=1):
                for c, value in enumerate(row):
                    table.cell(r_i, c).text = value
            if text:
                cap = doc.add_paragraph(text)
                cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
        elif kind == "page_break":
            doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
        elif text:
            p = doc.add_paragraph(text)
            p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def _cover_page(doc, cover: dict) -> None:
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
    from docx.shared import Pt

    def line(text, size=12, bold=False, space=6):
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_after = Pt(space)
        run = p.add_run(text)
        run.bold = bold
        run.font.size = Pt(size)

    line(cover.get("title", "Project Report").upper(), 20, True, 18)
    line(cover.get("review", "Project Report"), 13, False, 18)
    line("Submitted by", 12, False, 4)
    for m in cover.get("members", []):
        line(m, 12, True, 2)
    if cover.get("guide"):
        line("", 6)
        line("Under the guidance of", 12, False, 4)
        line(cover["guide"], 12, True, 12)
    for extra in (cover.get("department"), cover.get("college"), cover.get("year")):
        if extra:
            line(extra, 13, True, 4)
    doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
