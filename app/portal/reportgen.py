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


# ================================================================ complete report (50+ pages)
#
# build_full_report() takes the plan written by report.write_report(): front matter (certificate,
# declaration, acknowledgement, abstract), a table of contents, list of tables, list of figures and
# list of abbreviations (Word fields, filled with estimated page numbers and refreshed by Word when the
# file is opened), numbered chapters with tables and figures, references and an optional code appendix.

# Measured in Word: A4, margins 1.5/1/1/1 in, Times New Roman 12 pt, 1.5 lines -> ~33.7 lines of ~81 characters.
LINES_PER_PAGE = 33
CHARS_PER_LINE = 82
ROMAN = ["i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x", "xi", "xii", "xiii", "xiv", "xv", "xvi",
         "xvii", "xviii", "xix", "xx", "xxi", "xxii", "xxiii", "xxiv", "xxv"]


def body_items(plan: dict) -> list[tuple]:
    """The report body as a flat list, with headings and captions numbered."""
    items: list[tuple] = []
    for c_no, ch in enumerate(plan.get("chapters") or [], 1):
        items.append(("h1", f"{c_no}. {str(ch.get('title', '')).upper()}"))
        t_no = f_no = 0
        for s_no, sec in enumerate(ch.get("sections") or [], 1):
            items.append(("h2", f"{c_no}.{s_no} {sec.get('heading', '')}"))
            sub = 0
            for b in sec.get("blocks") or []:
                kind = b.get("type")
                if kind == "subheading":
                    sub += 1
                    items.append(("h3", f"{c_no}.{s_no}.{sub} {b['text']}"))
                elif kind == "table":
                    t_no += 1
                    items.append(("table", f"Table {c_no}.{t_no}: {b.get('text') or 'Details'}", b))
                elif kind == "figure":
                    f_no += 1
                    items.append(("figure", f"Figure {c_no}.{f_no}: {b.get('text') or 'Overview'}", b))
                elif kind in ("paragraph", "bullet"):
                    items.append((kind, b.get("text", "")))
    refs = plan.get("references") or []
    if refs:
        items.append(("h1", "REFERENCES"))
        items += [("ref", f"[{i}] {r}") for i, r in enumerate(refs, 1)]
    appendix = plan.get("appendix") or []
    if appendix:
        items.append(("h1", "APPENDIX A: SAMPLE CODE"))
        for i, f in enumerate(appendix, 1):
            items.append(("h2", f"A.{i} {f['path']}"))
            items.append(("code", f["code"]))
    return items


def _lines(text: str, per_line: int = CHARS_PER_LINE) -> float:
    return max(1, -(-len(text) // per_line))


def paginate(items: list[tuple]) -> list[int]:
    """Estimated (1-based) page of each body item: A4, 12 pt, 1.5 line spacing."""
    page, used, out = 1, 0.0, []

    def add(n: float, atomic: bool = False):
        nonlocal page, used
        if atomic and used + n > LINES_PER_PAGE and used > 0 and n <= LINES_PER_PAGE:
            page, used = page + 1, 0.0  # tables and figures move to the next page whole; text splits
        used += n
        while used > LINES_PER_PAGE:
            page, used = page + 1, used - LINES_PER_PAGE

    for i, item in enumerate(items):
        kind = item[0]
        if kind == "h1" and i:
            page, used = page + 1, 0.0
        if kind in ("h2", "h3"):
            nxt = items[i + 1] if i + 1 < len(items) else None
            need = 2.0 + (min(4.0, _lines(nxt[1])) if nxt and nxt[0] == "paragraph" else 0)
            if used + need > LINES_PER_PAGE:
                page, used = page + 1, 0.0
        out.append(page)
        if kind == "h1":
            add(3)
        elif kind == "h2":
            add(2)
        elif kind == "h3":
            add(1.6)
        elif kind == "paragraph":
            add(_lines(item[1]) + 0.3)
        elif kind == "bullet":
            add(_lines(item[1], CHARS_PER_LINE - 6) + 0.3)
        elif kind == "ref":
            add(_lines(item[1]) * 0.75 + 0.3)
        elif kind == "table":
            b = item[2]
            cols = max(1, len(b.get("columns") or []))
            width = max(10, (CHARS_PER_LINE + 10) // cols)
            rows = sum(max(_lines(c, width) for c in r) * 0.7 + 0.35 for r in b.get("rows") or [[""]])
            add(2.0 + 1.0 + rows, atomic=rows < 20)
        elif kind == "figure":
            from .figures import height_lines

            add(height_lines(item[2]) + 2.2, atomic=True)
        elif kind == "code":
            add(item[1].count("\n") * 0.5 + 1)
    return out


def front_pages(plan: dict, items: list[tuple], has_template_cover: bool) -> dict:
    """Page counts of the front matter, in order."""
    kept = set(plan.get("kept_pages") or [])
    toc = sum(1 for it in items if it[0] in ("h1", "h2", "h3")) + 4
    tables = sum(1 for it in items if it[0] == "table")
    figs = sum(1 for it in items if it[0] == "figure")
    abbr = len(plan.get("abbreviations") or [])
    pages = {"cover": 1}
    for name in ("certificate", "declaration", "acknowledgement"):
        if name not in kept:
            pages[name] = 1
    if "abstract" not in kept:
        pages["abstract"] = 1 + (len((plan.get("abstract") or "").split()) > 420)
    pages["toc"] = max(1, -(-toc // 26))
    pages["tables"] = max(1, -(-tables // 26))
    pages["figures"] = max(1, -(-figs // 26))
    if abbr:
        pages["abbreviations"] = max(1, -(-abbr // 24))
    return pages


def estimate_pages(plan: dict) -> int:
    items = body_items(plan)
    pages = paginate(items)
    return sum(front_pages(plan, items, False).values()) + (pages[-1] if pages else 0)


# ---------------------------------------------------------------- Word helpers


def _qn(tag):
    from docx.oxml.ns import qn

    return qn(tag)


def _run_field(paragraph, instr: str, cached: str = "", dirty: bool = False):
    """A complete field (begin / instruction / separate / cached result / end) as runs of one paragraph."""
    from docx.oxml import OxmlElement

    def fld(kind):
        r = OxmlElement("w:r")
        f = OxmlElement("w:fldChar")
        f.set(_qn("w:fldCharType"), kind)
        if kind == "begin" and dirty:
            f.set(_qn("w:dirty"), "true")
        r.append(f)
        return r

    p = paragraph._p
    p.append(fld("begin"))
    r = OxmlElement("w:r")
    t = OxmlElement("w:instrText")
    t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    t.text = f" {instr} "
    r.append(t)
    p.append(r)
    p.append(fld("separate"))
    paragraph.add_run(cached)
    p.append(fld("end"))


def _field_list(doc, instr: str, entries: list[tuple[str, str, int]], empty: str, tab_pos) -> None:
    """A TOC-type field whose cached result lists `entries` (text, page, level), one paragraph each."""
    from docx.enum.text import WD_TAB_ALIGNMENT, WD_TAB_LEADER
    from docx.oxml import OxmlElement
    from docx.shared import Inches, Pt

    def fld(kind):
        r = OxmlElement("w:r")
        f = OxmlElement("w:fldChar")
        f.set(_qn("w:fldCharType"), kind)
        if kind == "begin":
            f.set(_qn("w:dirty"), "true")
        r.append(f)
        return r

    rows = entries or [(empty, "", 1)]
    paras = []
    for text, page, level in rows:
        p = doc.add_paragraph()
        pf = p.paragraph_format
        pf.left_indent = Inches(0.3 * (level - 1))
        pf.space_after = Pt(4)
        pf.line_spacing = 1.15
        pf.tab_stops.add_tab_stop(tab_pos, WD_TAB_ALIGNMENT.RIGHT, WD_TAB_LEADER.DOTS)
        run = p.add_run(text)
        if level == 1 and entries:
            run.bold = True
        if page:
            p.add_run("\t" + str(page))
        paras.append(p)
    first, last = paras[0]._p, paras[-1]._p
    instr_run = OxmlElement("w:r")
    t = OxmlElement("w:instrText")
    t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    t.text = f" {instr} "
    instr_run.append(t)
    ppr = first.find(_qn("w:pPr"))
    at = list(first).index(ppr) + 1 if ppr is not None else 0
    for el in (fld("begin"), instr_run, fld("separate"))[::-1]:
        first.insert(at, el)
    last.append(fld("end"))


def _set_update_fields(doc) -> None:
    from docx.oxml import OxmlElement

    settings = doc.settings.element
    el = settings.find(_qn("w:updateFields"))
    if el is None:
        el = OxmlElement("w:updateFields")
        settings.append(el)
    el.set(_qn("w:val"), "true")


def _page_numbers(section, fmt: str, start: int | None) -> None:
    from docx.oxml import OxmlElement

    sect = section._sectPr
    el = sect.find(_qn("w:pgNumType"))
    if el is None:
        el = OxmlElement("w:pgNumType")
        sect.append(el)
    el.set(_qn("w:fmt"), fmt)
    if start is not None:
        el.set(_qn("w:start"), str(start))


def _footer_has_content(doc) -> bool:
    for s in doc.sections:
        for footer in (s.footer, s.first_page_footer):
            if footer.is_linked_to_previous:
                continue
            xml = footer._element.xml
            if "PAGE" in xml or any(p.text.strip() for p in footer.paragraphs):
                return True
    return False


def _font(style_or_run, name: str | None = None, size=None, bold=None, color=None) -> None:
    from docx.oxml import OxmlElement
    from docx.shared import RGBColor

    f = style_or_run.font
    if name:
        f.name = name
        rpr = style_or_run.element.get_or_add_rPr() if hasattr(style_or_run.element, "get_or_add_rPr") else None
        if rpr is not None:
            fonts = rpr.find(_qn("w:rFonts"))
            if fonts is None:
                fonts = OxmlElement("w:rFonts")
                rpr.insert(0, fonts)
            for k in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
                fonts.set(_qn(k), name)
            for k in ("w:asciiTheme", "w:hAnsiTheme", "w:cstheme", "w:eastAsiaTheme"):
                fonts.attrib.pop(_qn(k), None)  # a theme font would win over the named one
    if size is not None:
        f.size = size
    if bold is not None:
        f.bold = bold
    if color is not None:
        f.color.rgb = RGBColor(*color)


def _setup_styles(doc, template: bool) -> None:
    """Report look: Times New Roman 12 pt, 1.5 lines, black headings (only the text styles of a college
    template are kept as they are)."""
    from docx.enum.style import WD_STYLE_TYPE
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    styles = doc.styles
    if not template:
        normal = styles["Normal"]
        _font(normal, "Times New Roman", Pt(12))
        normal.paragraph_format.line_spacing = 1.5
        normal.paragraph_format.space_after = Pt(6)
        for level, size, align in ((1, 16, WD_ALIGN_PARAGRAPH.CENTER), (2, 14, None), (3, 12, None)):
            st = _style_or_none(doc, f"Heading {level}")
            if st is None:
                continue
            _font(st, "Times New Roman", Pt(size), True, (0, 0, 0))
            st.font.italic = False
            st.paragraph_format.space_before = Pt(12 if level > 1 else 0)
            st.paragraph_format.space_after = Pt(18 if level == 1 else 6)
            st.paragraph_format.keep_with_next = True
            if align is not None:
                st.paragraph_format.alignment = align
    for name in ("Table Caption", "Figure Caption"):
        if _style_or_none(doc, name) is None:
            st = styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
            st.base_style = styles["Normal"]
            st.font.bold = True
            st.font.size = Pt(11)
            st.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.CENTER
            st.paragraph_format.space_before = Pt(6)
            st.paragraph_format.space_after = Pt(10)
    if _style_or_none(doc, "Report Code") is None:
        st = styles.add_style("Report Code", WD_STYLE_TYPE.PARAGRAPH)
        st.base_style = styles["Normal"]
        _font(st, "Courier New", Pt(9))
        st.paragraph_format.line_spacing = 1.0
        st.paragraph_format.space_after = Pt(6)
        st.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.LEFT


def _title(doc, text: str, size: int = 16, page_break: bool = True, heading: bool = False):
    """A front-matter page title. heading=True makes it a Heading 1 (listed in the table of contents)."""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    if heading and _style_or_none(doc, "Heading 1") is not None:
        p = doc.add_heading(text, level=1)
    else:
        p = doc.add_paragraph()
        r = p.add_run(text)
        r.bold = True
        r.font.size = Pt(size)
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.page_break_before = page_break
    p.paragraph_format.space_after = Pt(18)
    return p


def _para(doc, text: str, align=None, bold=False, size=None, space_after=None, italic=False):
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    p = doc.add_paragraph()
    r = p.add_run(text)
    r.bold, r.italic = bold, italic
    if size:
        r.font.size = Pt(size)
    p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY if align is None else align
    if space_after is not None:
        p.paragraph_format.space_after = Pt(space_after)
    return p


def _grid_table(doc, columns: list[str], rows: list[list[str]], header: bool = True, size: int = 10, widths=None):
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.oxml import OxmlElement
    from docx.shared import Pt

    table = doc.add_table(rows=len(rows) + (1 if header else 0), cols=len(columns))
    if _style_or_none(doc, "Table Grid") is not None:
        table.style = doc.styles["Table Grid"]
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    all_rows = ([columns] if header else []) + rows
    for r_i, row in enumerate(all_rows):
        for c_i, value in enumerate(row):
            cell = table.cell(r_i, c_i)
            cell.text = ""
            p = cell.paragraphs[0]
            p.paragraph_format.space_after = Pt(2)
            p.paragraph_format.line_spacing = 1.0
            run = p.add_run(str(value))
            run.font.size = Pt(size)
            if header and r_i == 0:
                run.bold = True
                shd = OxmlElement("w:shd")
                shd.set(_qn("w:val"), "clear")
                shd.set(_qn("w:color"), "auto")
                shd.set(_qn("w:fill"), "D9D9D9")
                cell._tc.get_or_add_tcPr().append(shd)
            if widths:
                cell.width = widths[c_i]
    if header:
        trpr = table.rows[0]._tr.get_or_add_trPr()
        th = OxmlElement("w:tblHeader")
        th.set(_qn("w:val"), "true")
        trpr.append(th)
    return table


def _signature_pair(doc, left: list[str], right: list[str]) -> None:
    from docx.shared import Pt

    table = doc.add_table(rows=1, cols=2)
    for cell, lines in zip(table.rows[0].cells, (left, right)):
        cell.text = ""
        for i, line in enumerate(lines):
            p = cell.paragraphs[0] if i == 0 else cell.add_paragraph()
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.line_spacing = 1.15
            run = p.add_run(line)
            run.bold = i in (0, 1)


def _full_cover(doc, cover: dict) -> None:
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    def line(text, size=12, bold=False, space=6, italic=False):
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_after = Pt(space)
        p.paragraph_format.line_spacing = 1.15
        run = p.add_run(text)
        run.bold, run.italic = bold, italic
        run.font.size = Pt(size)

    line(cover.get("title", "Project Report").upper(), 18, True, 24)
    line("A PROJECT REPORT", 13, True, 4)
    line(cover.get("review", ""), 12, False, 18, italic=True)
    line("Submitted by", 12, False, 6, italic=True)
    for m in cover.get("members", []):
        line(m, 12, True, 2)
    line("", 8)
    if cover.get("degree"):
        line("in partial fulfilment of the requirements for the award of the degree of", 12, False, 4, italic=True)
        line(cover["degree"].upper(), 13, True, 2)
        if cover.get("department"):
            line("in", 12, False, 2, italic=True)
            line(cover["department"].upper(), 13, True, 18)
    elif cover.get("department"):
        line(f"Department of {cover['department']}", 13, True, 18)
    if cover.get("guide"):
        line("Under the guidance of", 12, False, 4, italic=True)
        line(cover["guide"], 12, True, 18)
    if cover.get("college"):
        line(cover["college"].upper(), 14, True, 4)
    line(cover.get("month_year") or cover.get("year", ""), 12, True, 4)


def build_full_report(template: bytes | None, plan: dict, cover: dict, meta: dict | None = None) -> bytes:
    """The complete report as a Word document. `plan` comes from report.write_report()."""
    from docx import Document
    from docx.enum.section import WD_SECTION
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
    from docx.shared import Inches, Pt

    from . import figures
    from .pptgen import set_properties

    doc = Document(io.BytesIO(template)) if template else Document()
    blocks = _blocks(doc)
    keep = max(0, min(int(plan.get("keep_blocks") or 0), len(blocks))) if template else 0
    fills = {f["index"]: f["text"] for f in plan.get("fills") or [] if isinstance(f.get("index"), int)}
    for i, el in enumerate(blocks[:keep]):
        if i in fills and el.tag == _qn("w:p"):
            _set_paragraph_text(el, fills[i])
    for el in blocks[keep:]:
        ppr = el.find(_qn("w:pPr")) if el.tag == _qn("w:p") else None
        if ppr is not None and ppr.find(_qn("w:sectPr")) is not None:
            for child in list(el):
                if child.tag != _qn("w:pPr"):
                    el.remove(child)
        else:
            el.getparent().remove(el)

    if not template:
        sec = doc.sections[0]
        sec.page_width, sec.page_height = Inches(8.27), Inches(11.69)
        sec.left_margin, sec.right_margin = Inches(1.5), Inches(1.0)
        sec.top_margin, sec.bottom_margin = Inches(1.0), Inches(1.0)
    _setup_styles(doc, bool(template))
    sec = doc.sections[-1]
    text_width = sec.page_width - sec.left_margin - sec.right_margin
    tab_pos = text_width - Inches(0.05)

    items = body_items(plan)
    pages = paginate(items)
    front = front_pages(plan, items, bool(keep))
    roman_at, n = {}, 0
    for name, count in front.items():
        roman_at[name] = ROMAN[min(n, len(ROMAN) - 1)]
        n += count

    # ---------------- cover and front matter
    if not keep:
        _full_cover(doc, cover)
    kept = set(plan.get("kept_pages") or [])
    names = cover.get("members") or []
    title = cover.get("title", "")
    dept = cover.get("department") or "the Department"
    college = cover.get("college", "")
    if "certificate" not in kept:
        _title(doc, "BONAFIDE CERTIFICATE")
        _para(doc, f"Certified that this project report titled “{title}” is the bonafide work of "
                   f"{', '.join(names) or 'the project team'}, who carried out the project work under my supervision "
                   f"during the academic year {cover.get('academic_year', cover.get('year', ''))}. Certified further that, to "
                   "the best of my knowledge, the work reported herein does not form part of any other project report "
                   "on the basis of which a degree or award was conferred on an earlier occasion.", space_after=48)
        _signature_pair(doc, ["SIGNATURE", cover.get("guide") or "PROJECT GUIDE", "Supervisor", f"Department of {dept}", college],
                        ["SIGNATURE", "HEAD OF THE DEPARTMENT", "Professor and Head", f"Department of {dept}", college])
        _para(doc, "", space_after=36)
        _para(doc, "Submitted for the project viva-voce examination held on ____________________", space_after=60)
        _signature_pair(doc, ["INTERNAL EXAMINER", ""], ["EXTERNAL EXAMINER", ""])
    if "declaration" not in kept:
        _title(doc, "DECLARATION")
        degree = f" for the award of the degree of {cover['degree']}" + (f" in {cover['department']}" if cover.get("department") else "") \
            if cover.get("degree") else ""
        guide = f" under the guidance of {cover['guide']}" if cover.get("guide") else ""
        _para(doc, f"We hereby declare that the project report entitled “{title}”, submitted in partial fulfilment of the "
                   f"requirements{degree}, is a record of original work carried out by us{guide} in the Department of "
                   f"{dept}, {college}. The work reported in this report has not been submitted, in part or in full, "
                   "to any other university or institution for the award of any degree or diploma.", space_after=36)
        _para(doc, "Place:", align=WD_ALIGN_PARAGRAPH.LEFT, space_after=0)
        _para(doc, "Date:", align=WD_ALIGN_PARAGRAPH.LEFT, space_after=36)
        for m in names:
            _para(doc, f"{m}\t\tSignature: ____________________", align=WD_ALIGN_PARAGRAPH.LEFT, space_after=14)
    if "acknowledgement" not in kept and plan.get("acknowledgement"):
        _title(doc, "ACKNOWLEDGEMENT")
        for chunk in [c for c in plan["acknowledgement"].split("\n") if c.strip()]:
            _para(doc, chunk.strip())
    if "abstract" not in kept and plan.get("abstract"):
        _title(doc, "ABSTRACT", heading=True)
        for chunk in [c for c in plan["abstract"].split("\n") if c.strip()]:
            _para(doc, chunk.strip())
        if plan.get("keywords"):
            p = _para(doc, "")
            p.add_run("Keywords: ").bold = True
            p.add_run(", ".join(plan["keywords"])).italic = True

    # ---------------- contents and lists (Word refreshes these fields with real page numbers)
    toc = []
    for name, label in (("abstract", "ABSTRACT"), ("tables", "LIST OF TABLES"), ("figures", "LIST OF FIGURES"),
                        ("abbreviations", "LIST OF ABBREVIATIONS")):
        if name in front and (name != "abstract" or "abstract" not in kept):
            toc.append((label, roman_at[name], 1))
    for it, page in zip(items, pages):
        if it[0] in ("h1", "h2", "h3"):
            toc.append((it[1], str(page), int(it[0][1])))
    _title(doc, "TABLE OF CONTENTS")
    hdr = _para(doc, "", align=WD_ALIGN_PARAGRAPH.RIGHT, space_after=6)
    hdr.add_run("PAGE NO.").bold = True
    _field_list(doc, 'TOC \\o "1-3" \\h \\z \\u', toc, "Right-click here and choose Update Field.", tab_pos)

    _title(doc, "LIST OF TABLES", heading=True)
    lot = [(it[1].replace(":", "", 1), str(pg), 2) for it, pg in zip(items, pages) if it[0] == "table"]
    _field_list(doc, 'TOC \\h \\z \\t "Table Caption,1"', lot, "No tables.", tab_pos)
    _title(doc, "LIST OF FIGURES", heading=True)
    lof = [(it[1].replace(":", "", 1), str(pg), 2) for it, pg in zip(items, pages) if it[0] == "figure"]
    _field_list(doc, 'TOC \\h \\z \\t "Figure Caption,1"', lof, "No figures.", tab_pos)
    if plan.get("abbreviations"):
        _title(doc, "LIST OF ABBREVIATIONS", heading=True)
        _grid_table(doc, ["Abbreviation", "Expansion"], [[a["abbr"], a["full"]] for a in plan["abbreviations"]],
                    size=11, widths=[Inches(1.6), text_width - Inches(1.6)])

    # ---------------- body: its own section, numbered from 1
    doc.add_section(WD_SECTION.NEW_PAGE)
    front_section, body_section = doc.sections[-2], doc.sections[-1]
    bullet_style = _style_or_none(doc, "List Bullet")
    first_h1 = True
    for it in items:
        kind = it[0]
        if kind in ("h1", "h2", "h3"):
            level = int(kind[1])
            if _style_or_none(doc, f"Heading {level}") is not None:
                p = doc.add_heading(it[1], level=level)
            else:
                p = doc.add_paragraph()
                r = p.add_run(it[1])
                r.bold = True
                r.font.size = Pt({1: 16, 2: 14, 3: 12}[level])
            if level == 1:
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p.paragraph_format.page_break_before = not first_h1
                first_h1 = False
            p.paragraph_format.keep_with_next = True
        elif kind == "paragraph":
            _para(doc, it[1])
        elif kind == "bullet":
            if bullet_style is not None:
                p = doc.add_paragraph(it[1], style=bullet_style)
                p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
            else:
                p = _para(doc, "• " + it[1])
                p.paragraph_format.left_indent = Inches(0.3)
        elif kind == "ref":
            p = _para(doc, it[1])
            p.paragraph_format.left_indent = Inches(0.45)
            p.paragraph_format.first_line_indent = Inches(-0.45)
        elif kind == "table":
            cap = doc.add_paragraph(it[1], style=doc.styles["Table Caption"])
            cap.paragraph_format.keep_with_next = True
            b = it[2]
            _grid_table(doc, b["columns"], b["rows"])
            doc.add_paragraph().paragraph_format.space_after = Pt(4)
        elif kind == "figure":
            try:
                png = figures.render(it[2])
            except Exception:  # noqa: BLE001 - a figure that can't be drawn must not lose the report
                png = None
            if png:
                pic = doc.add_paragraph()
                pic.alignment = WD_ALIGN_PARAGRAPH.CENTER
                pic.paragraph_format.keep_with_next = True
                pic.add_run().add_picture(io.BytesIO(png), width=min(Inches(6.0), text_width))
            doc.add_paragraph(it[1], style=doc.styles["Figure Caption"])
        elif kind == "code":
            p = doc.add_paragraph(style=doc.styles["Report Code"])
            lines = it[1].split("\n")
            for i, line in enumerate(lines):
                p.add_run(line.replace("\t", "    "))
                if i < len(lines) - 1:
                    p.add_run().add_break(WD_BREAK.LINE)

    # ---------------- page numbers: front matter i, ii, ... (none on the cover), body 1, 2, ...
    _page_numbers(front_section, "lowerRoman", 1)
    _page_numbers(body_section, "decimal", 1)
    if not template or not _footer_has_content(doc):
        if not keep:
            front_section.different_first_page_header_footer = True
        footer = front_section.footer
        footer.is_linked_to_previous = False
        p = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _run_field(p, "PAGE", "1")
        body_section.footer.is_linked_to_previous = True
        body_section.different_first_page_header_footer = False
    _set_update_fields(doc)
    set_properties(doc.core_properties, meta or {})
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()
