"""Builds a presentation inside a college's own PowerPoint template.

College templates are usually a letterhead design: a title slide with fields to fill (project
title, team, guide...) and a content slide with the college name and logo. We describe the
template's slides to Claude, which says which slide to reuse for what and which shapes are
fields; then each slide of the new deck is a copy of the chosen template slide (pictures,
background and all), with the generated text written into it. The original sample slides
are removed at the end.

python-pptx is imported inside the functions so the API still starts where lxml is unavailable.
"""

from __future__ import annotations

import copy
import io
import math

R_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
EMU_PER_PT = 12700
MAX_DESCRIBED_SLIDES = 12


# ---------------------------------------------------------------- describing the template


def _shape_kind(shape) -> str:
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    if shape.is_placeholder:
        try:
            ptype = shape.placeholder_format.type
            return f"placeholder:{getattr(ptype, 'name', str(ptype)).lower()}"
        except (ValueError, AttributeError):
            return "placeholder"
    st = shape.shape_type
    if st == MSO_SHAPE_TYPE.PICTURE:
        return "picture"
    if st == MSO_SHAPE_TYPE.GROUP:
        return "group"
    if st == MSO_SHAPE_TYPE.TABLE:
        return "table"
    if st == MSO_SHAPE_TYPE.TEXT_BOX:
        return "text box"
    if getattr(shape, "has_text_frame", False) and shape.text_frame.text.strip():
        return "shape with text"
    return "shape"


def _shape_text(shape) -> str:
    if getattr(shape, "has_text_frame", False) and shape.has_text_frame:
        return shape.text_frame.text
    if getattr(shape, "has_table", False) and shape.has_table:
        return " | ".join(c.text for r in shape.table.rows for c in r.cells)
    if hasattr(shape, "shapes"):
        return " / ".join(_shape_text(s) for s in shape.shapes)
    return ""


def _box(shape, w: int, h: int) -> dict | None:
    if None in (shape.left, shape.top, shape.width, shape.height):
        return None
    pct = lambda v, total: round(100 * v / total, 1)  # noqa: E731
    return {"x": pct(shape.left, w), "y": pct(shape.top, h), "w": pct(shape.width, w), "h": pct(shape.height, h)}


def describe_template(data: bytes) -> dict:
    """A compact description of the template's slides and layouts, for Claude."""
    from pptx import Presentation

    prs = Presentation(io.BytesIO(data))
    w, h = prs.slide_width, prs.slide_height
    slides = []
    for i, slide in enumerate(prs.slides):
        if i >= MAX_DESCRIBED_SLIDES:
            break
        shapes = []
        for shp in slide.shapes:
            info = {"shape_id": shp.shape_id, "name": shp.name, "kind": _shape_kind(shp),
                    "text": " ".join(_shape_text(shp).split())[:240], "box_percent": _box(shp, w, h)}
            shapes.append(info)
        slides.append({"index": i, "layout": slide.slide_layout.name, "shapes": shapes})
    layouts = []
    for i, layout in enumerate(prs.slide_layouts):
        kinds = [_shape_kind(p) for p in layout.placeholders]
        layouts.append({"index": i, "name": layout.name, "placeholders": kinds})
    return {
        "slide_count": len(prs.slides),
        "slide_size_inches": [round(w / 914400, 2), round(h / 914400, 2)],
        "slides": slides,
        "layouts": layouts[:20],
    }


# ---------------------------------------------------------------- slide copying


def _remap_rids(element, rid_map: dict[str, str]) -> None:
    for el in element.iter():
        for attr, value in list(el.attrib.items()):
            if attr.startswith(R_NS) and value in rid_map:
                el.set(attr, rid_map[value])


def duplicate_slide(prs, src):
    """Append a copy of `src` (shapes, pictures, background) to the presentation."""
    from pptx.oxml.ns import qn

    new = prs.slides.add_slide(src.slide_layout)
    tree = new.shapes._spTree
    keep = {qn("p:nvGrpSpPr"), qn("p:grpSpPr"), qn("p:extLst")}
    for el in list(tree):
        if el.tag not in keep:
            tree.remove(el)

    rid_map: dict[str, str] = {}
    for rid, rel in src.part.rels.items():
        if rel.reltype.endswith("/slideLayout") or rel.reltype.endswith("/notesSlide"):
            continue
        if rel.is_external:
            rid_map[rid] = new.part.relate_to(rel.target_ref, rel.reltype, is_external=True)
        else:
            rid_map[rid] = new.part.relate_to(rel.target_part, rel.reltype)

    ext = tree.find(qn("p:extLst"))
    for el in src.shapes._spTree:
        if el.tag in keep:
            continue
        clone = copy.deepcopy(el)
        _remap_rids(clone, rid_map)
        if ext is not None:
            ext.addprevious(clone)
        else:
            tree.append(clone)

    src_csld = src._element.find(qn("p:cSld"))
    bg = src_csld.find(qn("p:bg")) if src_csld is not None else None
    if bg is not None:
        clone = copy.deepcopy(bg)
        _remap_rids(clone, rid_map)
        new._element.find(qn("p:cSld")).insert(0, clone)
    return new


def drop_first_slides(prs, count: int) -> None:
    sld_ids = prs.slides._sldIdLst
    for sld_id in list(sld_ids)[:count]:
        prs.part.drop_rel(sld_id.rId)
        sld_ids.remove(sld_id)


def _shape_by_id(slide, shape_id: int):
    if shape_id is None or shape_id < 0:
        return None
    for shp in slide.shapes:
        if shp.shape_id == shape_id:
            return shp
    return None


def _remove_shape(shape) -> None:
    el = shape._element
    el.getparent().remove(el)


# ---------------------------------------------------------------- text


def _first_formats(text_frame):
    """pPr of the first paragraph and rPr of its first run (or end-of-paragraph props)."""
    from pptx.oxml.ns import qn

    p = text_frame._txBody.find(qn("a:p"))
    if p is None:
        return None, None
    ppr = p.find(qn("a:pPr"))
    rpr = None
    run = p.find(qn("a:r"))
    if run is not None and run.find(qn("a:rPr")) is not None:
        rpr = copy.deepcopy(run.find(qn("a:rPr")))
    elif p.find(qn("a:endParaRPr")) is not None:
        rpr = copy.deepcopy(p.find(qn("a:endParaRPr")))
        rpr.tag = qn("a:rPr")
    return (copy.deepcopy(ppr) if ppr is not None else None), rpr


def _add_bullet(p) -> None:
    from lxml import etree
    from pptx.oxml.ns import qn

    ppr = p.get_or_add_pPr()
    lvl = int(ppr.get("lvl", "0"))
    ppr.set("marL", str(285750 + lvl * 342900))
    ppr.set("indent", "-285750")
    for tag in ("a:buNone", "a:buChar", "a:buAutoNum", "a:buBlip"):
        for el in ppr.findall(qn(tag)):
            ppr.remove(el)
    bu = etree.SubElement(ppr, qn("a:buChar"))
    bu.set("char", "•")
    for tag in ("a:tabLst", "a:defRPr", "a:extLst"):
        nxt = ppr.find(qn(tag))
        if nxt is not None:
            nxt.addprevious(bu)
            break


def write_text(shape, items: list[tuple[int, str]], size_pt: float | None = None, bullets: bool = False) -> None:
    """Replace a shape's text with paragraphs (level, text), keeping the shape's own formatting."""
    from pptx.oxml.ns import qn
    from pptx.text.text import _Paragraph
    from pptx.util import Pt

    tf = shape.text_frame
    tf.word_wrap = True
    ppr, rpr = _first_formats(tf)
    body = tf._txBody
    for p in body.findall(qn("a:p")):
        body.remove(p)
    for level, text in items or [(0, "")]:
        p = body.add_p()
        if ppr is not None:
            p.insert(0, copy.deepcopy(ppr))
        para = _Paragraph(p, tf)
        if level:
            para.level = min(int(level), 4)
        if bullets:
            _add_bullet(p)
        run = para.add_run()
        if rpr is not None:
            run._r.insert(0, copy.deepcopy(rpr))
        run.text = text
        if size_pt:
            run.font.size = Pt(size_pt)


def _has_explicit_size(shape) -> bool:
    _, rpr = _first_formats(shape.text_frame)
    return rpr is not None and rpr.get("sz") is not None


def fit_size(items: list[tuple[int, str]], width: int, height: int, max_pt: int = 24, min_pt: int = 11) -> int:
    """Largest font size at which the paragraphs should fit the box (a character-width estimate)."""
    w_pt = max(width / EMU_PER_PT - 18, 60)
    h_pt = max(height / EMU_PER_PT - 12, 30)
    for pt in range(max_pt, min_pt - 1, -1):
        chars = max(10.0, w_pt / (pt * 0.5))
        lines = sum(max(1, math.ceil(len(t) / max(chars - lvl * 4, 8))) for lvl, t in items) if items else 1
        if lines * pt * 1.22 + len(items) * pt * 0.4 <= h_pt:
            return pt
    return min_pt


def _lines(text: str) -> list[tuple[int, str]]:
    return [(0, ln.strip()) for ln in (text or "").split("\n") if ln.strip()] or [(0, "")]


# ---------------------------------------------------------------- free area of a slide


def free_box(slide, w: int, h: int, ignore_ids: set[int]) -> tuple[int, int, int, int]:
    """The area below header decorations and above footer decorations (logos, bands, letterhead)."""
    top, bottom = int(h * 0.06), int(h * 0.94)
    left, right = int(w * 0.06), int(w * 0.94)
    candidates = [s for s in slide.shapes if s.shape_id not in ignore_ids]
    try:
        layout = slide.slide_layout
        candidates += [s for s in layout.shapes if not s.is_placeholder]
        candidates += [s for s in layout.slide_master.shapes if not s.is_placeholder]
    except Exception:  # noqa: BLE001
        pass
    for shp in candidates:
        if None in (shp.left, shp.top, shp.width, shp.height) or shp.width * shp.height > 0.55 * w * h:
            continue
        cy = shp.top + shp.height / 2
        if cy < h * 0.33 and shp.height < h * 0.4:
            top = max(top, int(shp.top + shp.height + h * 0.015))
        elif cy > h * 0.78 and shp.height < h * 0.3:
            bottom = min(bottom, int(shp.top - h * 0.015))
    if bottom - top < h * 0.4:
        top, bottom = int(h * 0.18), int(h * 0.92)
    return left, top, right - left, bottom - top


def _textbox(slide, box, items, max_pt, bold=False, bullets=False, center=False):
    from pptx.enum.text import PP_ALIGN

    left, top, width, height = box
    tb = slide.shapes.add_textbox(left, top, width, height)
    size = fit_size(items, width, height, max_pt=max_pt)
    write_text(tb, items, size, bullets=bullets)
    for p in tb.text_frame.paragraphs:
        if center:
            p.alignment = PP_ALIGN.CENTER
        for r in p.runs:
            r.font.bold = bold or None
    return tb


# ---------------------------------------------------------------- tables and diagrams


def add_table(slide, box, columns: list[str], rows: list[list[str]]) -> None:
    from pptx.util import Pt

    columns = [c for c in columns if c is not None][:6] or ["Item"]
    ncols = len(columns)
    rows = [(list(r) + [""] * ncols)[:ncols] for r in rows[:10]]
    left, top, width, height = box
    longest = max([len(c) for c in columns] + [len(x) for r in rows for x in r] + [1])
    size = 14 if len(rows) <= 5 and longest < 60 else 12 if len(rows) <= 8 else 10
    row_h = int(EMU_PER_PT * size * 2.1)
    frame = slide.shapes.add_table(len(rows) + 1, ncols, left, top, width, min(height, row_h * (len(rows) + 1)))
    table = frame.table
    for c, name in enumerate(columns):
        table.cell(0, c).text = name
    for r, row in enumerate(rows, start=1):
        for c, value in enumerate(row):
            table.cell(r, c).text = value
    for r in range(len(rows) + 1):
        for c in range(ncols):
            for p in table.cell(r, c).text_frame.paragraphs:
                for run in p.runs:
                    run.font.size = Pt(size)


def add_flow(slide, box, nodes: list[str]) -> None:
    """Boxes joined by arrows, left to right (two rows for more than five steps). Theme colours."""
    from lxml import etree
    from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
    from pptx.oxml.ns import qn
    from pptx.util import Pt

    nodes = [n for n in nodes if n.strip()][:10] or ["Input", "Processing", "Output"]
    left, top, width, height = box
    per_row = len(nodes) if len(nodes) <= 5 else math.ceil(len(nodes) / 2)
    nrows = math.ceil(len(nodes) / per_row)
    gap_x = int(width * 0.06 / max(per_row - 1, 1)) if per_row > 1 else 0
    node_w = int((width - gap_x * (per_row - 1)) / per_row)
    node_h = int(min(height / (nrows * 1.9), node_w * 0.6))
    gap_y = int((height - node_h * nrows) / (nrows + 1))
    longest = max(len(n) for n in nodes)
    size = 16 if longest < 16 else 13 if longest < 30 else 11
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN

    shapes = []
    for i, label in enumerate(nodes):
        r, c = divmod(i, per_row)
        if r % 2:  # odd rows run right to left, so the step to the next row is straight down
            c = per_row - 1 - c
        x = left + c * (node_w + gap_x)
        y = top + gap_y + r * (node_h + gap_y)
        shp = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, y, node_w, node_h)
        tf = shp.text_frame
        tf.word_wrap = True
        tf.vertical_anchor = MSO_ANCHOR.MIDDLE
        tf.text = label
        for p in tf.paragraphs:
            p.alignment = PP_ALIGN.CENTER
            for run in p.runs:
                run.font.size = Pt(size)
                run.font.bold = True
        shapes.append(shp)
    for i in range(len(shapes) - 1):
        a, b = shapes[i], shapes[i + 1]
        row = i // per_row
        same_row = row == (i + 1) // per_row
        # connection points on a rectangle: 0 top, 1 left, 2 bottom, 3 right
        if not same_row:
            start, end = 2, 0
        elif row % 2 == 0:
            start, end = 3, 1
        else:
            start, end = 1, 3
        conn = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, 0, 0, 0, 0)
        conn.begin_connect(a, start)
        conn.end_connect(b, end)
        ln = conn.line._get_or_add_ln()
        tail = etree.SubElement(ln, qn("a:tailEnd"))
        tail.set("type", "triangle")
        conn.line.width = Pt(1.75)


# ---------------------------------------------------------------- building the deck


def _cleanup_placeholders(slide) -> None:
    """Remove placeholders left empty (they would show 'Click to add text')."""
    for shp in list(slide.shapes):
        if shp.is_placeholder and getattr(shp, "has_text_frame", False) and shp.has_text_frame \
                and not shp.text_frame.text.strip():
            _remove_shape(shp)
        elif shp.is_placeholder and _shape_kind(shp) == "placeholder:picture":
            _remove_shape(shp)


def _placeholder(slide, *types):
    from pptx.enum.shapes import PP_PLACEHOLDER

    wanted = {getattr(PP_PLACEHOLDER, t) for t in types}
    for shp in slide.placeholders:
        try:
            if shp.placeholder_format.type in wanted:
                return shp
        except ValueError:
            continue
    return None


def _fill_body(slide, spec: dict, title_shape, body_shape, removed: set[int], w: int, h: int) -> None:
    kind = spec.get("kind") or "bullets"
    if body_shape is not None and getattr(body_shape, "has_text_frame", False) is False:
        body_shape = None
    ignore = set(removed)
    for shp in (title_shape, body_shape):
        if shp is not None:
            ignore.add(shp.shape_id)
    if body_shape is not None:
        box = (body_shape.left, body_shape.top, body_shape.width, body_shape.height)
    else:
        box = free_box(slide, w, h, ignore)
        if title_shape is not None and title_shape.top is not None and title_shape.top + title_shape.height > box[1]:
            bottom = box[1] + box[3]
            new_top = title_shape.top + title_shape.height + int(h * 0.02)
            if bottom - new_top > h * 0.3:
                box = (box[0], new_top, box[2], bottom - new_top)

    if kind == "table" and spec.get("columns"):
        if body_shape is not None:
            _remove_shape(body_shape)
        add_table(slide, box, spec["columns"], spec.get("rows") or [])
    elif kind == "diagram" and spec.get("nodes"):
        if body_shape is not None:
            _remove_shape(body_shape)
        add_flow(slide, box, spec["nodes"])
    else:
        items = [(min(max(int(b.get("level", 0)), 0), 2), b["text"].strip())
                 for b in spec.get("bullets") or [] if b.get("text", "").strip()]
        if not items:
            if body_shape is not None:
                _remove_shape(body_shape)
            return
        is_body_placeholder = body_shape is not None and body_shape.is_placeholder
        size = fit_size(items, box[2], box[3], max_pt=24 if is_body_placeholder else 22)
        if body_shape is not None:
            write_text(body_shape, items, size, bullets=not is_body_placeholder)
        else:
            _textbox(slide, box, items, 22, bullets=True)


def _is_closing(spec: dict) -> bool:
    kind = spec.get("kind") or "bullets"
    empty = not any((b.get("text") or "").strip() for b in spec.get("bullets") or [])
    return kind == "bullets" and empty


def build_deck(template: bytes | None, plan: dict, meta: dict | None = None) -> bytes:
    """Create the presentation described by `plan` (see content.DECK_SCHEMA) in the template.

    `meta` ({author, title}) replaces the file's document properties, which otherwise name the library."""
    from pptx import Presentation

    prs = Presentation(io.BytesIO(template)) if template else Presentation()
    w, h = prs.slide_width, prs.slide_height
    originals = list(prs.slides)
    n_orig = len(originals)
    title_plan = plan.get("title_slide") or {}
    layout_plan = plan.get("content_layout") or {}

    def pick(index, default):
        return originals[index] if isinstance(index, int) and 0 <= index < n_orig else default

    # --- title slide
    title_lines = [(0, title_plan.get("title") or "Project")]
    subtitle = [(0, s) for s in title_plan.get("subtitle_lines") or [] if s.strip()]
    if n_orig:
        src = pick(title_plan.get("source_slide"), originals[0])
        slide = duplicate_slide(prs, src)
        for sid in title_plan.get("remove_shape_ids") or []:
            shp = _shape_by_id(slide, sid)
            if shp is not None:
                _remove_shape(shp)
        filled = 0
        for fill in title_plan.get("fills") or []:
            shp = _shape_by_id(slide, fill.get("shape_id"))
            if shp is not None and getattr(shp, "has_text_frame", False) and shp.has_text_frame:
                write_text(shp, _lines(fill.get("text", "")))
                filled += 1
        if not filled:
            _title_textboxes(slide, w, h, title_lines, subtitle)
    else:
        layout = _find_layout(prs, ("CENTER_TITLE",), fallback=0)
        slide = prs.slides.add_slide(layout)
        t = _placeholder(slide, "CENTER_TITLE", "TITLE")
        st = _placeholder(slide, "SUBTITLE", "BODY")
        if t is not None:
            write_text(t, title_lines)
        if st is not None and subtitle:
            write_text(st, subtitle, fit_size(subtitle, st.width, st.height, max_pt=20))
        if t is None:
            _title_textboxes(slide, w, h, title_lines, subtitle)
    _cleanup_placeholders(slide)

    # --- content slides
    content_src = pick(layout_plan.get("source_slide"), originals[1] if n_orig > 1 else (originals[0] if n_orig else None))
    removed = set(layout_plan.get("remove_shape_ids") or [])
    for spec in plan.get("slides") or []:
        if content_src is not None:
            slide = duplicate_slide(prs, content_src)
            for sid in removed:
                shp = _shape_by_id(slide, sid)
                if shp is not None:
                    _remove_shape(shp)
            title_shape = _shape_by_id(slide, layout_plan.get("title_shape_id"))
            body_shape = _shape_by_id(slide, layout_plan.get("body_shape_id"))
            if body_shape is not None and title_shape is not None and body_shape.shape_id == title_shape.shape_id:
                body_shape = None
        else:
            layout = _find_layout(prs, ("TITLE", "BODY"), fallback=1)
            slide = prs.slides.add_slide(layout)
            title_shape = _placeholder(slide, "TITLE", "CENTER_TITLE")
            body_shape = _placeholder(slide, "BODY", "OBJECT")
        heading = (spec.get("title") or "").strip()
        if _is_closing(spec):  # "Thank You" / "Questions?": large and centred in the free area
            for shp in (title_shape, body_shape):
                if shp is not None:
                    _remove_shape(shp)
            box = free_box(slide, w, h, removed)
            _textbox(slide, (box[0], box[1] + box[3] // 4, box[2], box[3] // 2), [(0, heading)], 48, bold=True, center=True)
            notes = (spec.get("notes") or "").strip()
            if notes:
                slide.notes_slide.notes_text_frame.text = notes
            _cleanup_placeholders(slide)
            continue
        if title_shape is not None and getattr(title_shape, "has_text_frame", False) and title_shape.has_text_frame:
            if title_shape.is_placeholder or _has_explicit_size(title_shape):
                write_text(title_shape, [(0, heading)])
            else:  # a plain text box at the default 18pt: make it read as a heading
                write_text(title_shape, [(0, heading)], fit_size([(0, heading)], title_shape.width, title_shape.height, max_pt=30, min_pt=18))
                for r in title_shape.text_frame.paragraphs[0].runs:
                    r.font.bold = True
        else:
            title_shape = None
            box = free_box(slide, w, h, removed | ({body_shape.shape_id} if body_shape is not None else set()))
            title_shape = _textbox(slide, (box[0], box[1], box[2], int(h * 0.11)), [(0, heading)], 30, bold=True)
        _fill_body(slide, spec, title_shape, body_shape, removed, w, h)
        notes = (spec.get("notes") or "").strip()
        if notes:
            slide.notes_slide.notes_text_frame.text = notes
        _cleanup_placeholders(slide)

    if n_orig:
        drop_first_slides(prs, n_orig)
    set_properties(prs.core_properties, meta or {})
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()


def _title_textboxes(slide, w, h, title_lines, subtitle) -> None:
    box = free_box(slide, w, h, set())
    tb_h = int(box[3] * 0.32)
    _textbox(slide, (box[0], box[1] + int(box[3] * 0.08), box[2], tb_h), title_lines, 36, bold=True, center=True)
    if subtitle:
        _textbox(slide, (box[0], box[1] + int(box[3] * 0.08) + tb_h, box[2], box[3] - tb_h - int(box[3] * 0.08)),
                 subtitle, 20, center=True)


def _find_layout(prs, wanted: tuple[str, ...], fallback: int):
    from pptx.enum.shapes import PP_PLACEHOLDER

    types = {getattr(PP_PLACEHOLDER, t) for t in wanted}
    for layout in prs.slide_layouts:
        have = set()
        for p in layout.placeholders:
            try:
                have.add(p.placeholder_format.type)
            except ValueError:
                pass
        if types <= have:
            return layout
    layouts = list(prs.slide_layouts)
    return layouts[min(fallback, len(layouts) - 1)]


def set_properties(props, meta: dict) -> None:
    """Document properties for a generated file: the team as author, nothing about the tooling."""
    author = str(meta.get("author") or "")[:200]
    props.author = author
    props.last_modified_by = author
    props.title = str(meta.get("title") or "")[:250]
    props.comments = ""
    props.subject = str(meta.get("subject") or "")[:250]
    props.keywords = ""
    props.category = ""
