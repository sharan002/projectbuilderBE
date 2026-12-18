"""Draws the report's figures (block diagrams) as PNG images with Pillow.

Kinds (see report.BLOCK):
- flow:     steps in order, in rows that snake left-right and right-left.
- layers:   stacked layers (user side at the top), each with its components.
- tree:     a root (the system) with branches (modules or actors) and their items.
- entities: database tables or collections with their fields.
"""

from __future__ import annotations

import io
from functools import lru_cache

W = 1800                      # image width in pixels (inserted 6 inches wide: 300 dpi)
INK = (30, 41, 59)
LINE = (71, 85, 105)
FILL = (238, 242, 255)
FILL_DARK = (199, 210, 254)
FILL_ALT = (248, 250, 252)
WHITE = (255, 255, 255)
FONT_FILES = ("DejaVuSans.ttf", "arial.ttf", "LiberationSans-Regular.ttf", "Arial.ttf")
BOLD_FILES = ("DejaVuSans-Bold.ttf", "arialbd.ttf", "LiberationSans-Bold.ttf", "Arial Bold.ttf")


@lru_cache(maxsize=32)
def font(size: int, bold: bool = False):
    from PIL import ImageFont

    for name in (BOLD_FILES if bold else FONT_FILES) + FONT_FILES:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def wrap(text: str, f, width: int) -> list[str]:
    lines, cur = [], ""
    for word in str(text or "").split():
        trial = f"{cur} {word}".strip()
        if f.getlength(trial) <= width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    out = []
    for line in lines:  # a single word wider than the box: cut it
        while f.getlength(line) > width and len(line) > 3:
            cut = len(line) - 1
            while cut > 1 and f.getlength(line[:cut] + "…") > width:
                cut -= 1
            out.append(line[:cut] + "…")
            line = ""
        if line:
            out.append(line)
    return out or [""]


def box(d, xy, text, size=34, bold=False, fill=FILL, radius=18, outline=LINE, width=3):
    x0, y0, x1, y1 = xy
    d.rounded_rectangle(xy, radius=radius, fill=fill, outline=outline, width=width)
    for s in (size, size - 4, size - 8, size - 12):
        f = font(max(s, 16), bold)
        lines = wrap(text, f, int(x1 - x0 - 28))
        lh = int(f.size * 1.25)
        if lh * len(lines) <= (y1 - y0 - 16):
            break
    total = lh * len(lines)
    y = y0 + (y1 - y0 - total) / 2
    for line in lines:
        d.text(((x0 + x1) / 2, y + lh / 2), line, font=f, fill=INK, anchor="mm")
        y += lh


def arrow(d, a, b, width=4, head=18):
    import math

    d.line([a, b], fill=LINE, width=width)
    ang = math.atan2(b[1] - a[1], b[0] - a[0])
    p1 = (b[0] - head * math.cos(ang - 0.45), b[1] - head * math.sin(ang - 0.45))
    p2 = (b[0] - head * math.cos(ang + 0.45), b[1] - head * math.sin(ang + 0.45))
    d.polygon([b, p1, p2], fill=LINE)


def _canvas(h):
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (W, int(h)), WHITE)
    return img, ImageDraw.Draw(img)


def _png(img) -> bytes:
    out = io.BytesIO()
    img.save(out, "PNG", dpi=(300, 300), optimize=True)
    return out.getvalue()


def flow(nodes: list[str]) -> bytes:
    nodes = [n for n in nodes if str(n).strip()][:12] or ["Start", "Process", "End"]
    per_row = len(nodes) if len(nodes) <= 4 else 3
    rows = [nodes[i:i + per_row] for i in range(0, len(nodes), per_row)]
    bw, bh, gap_y, margin = 400, 170, 120, 60
    gap_x = (W - 2 * margin - per_row * bw) / max(1, per_row - 1) if per_row > 1 else 0
    h = margin * 2 + len(rows) * bh + (len(rows) - 1) * gap_y
    img, d = _canvas(h)
    centers = []
    for r, row in enumerate(rows):
        y0 = margin + r * (bh + gap_y)
        cols = list(range(len(row)))
        if r % 2 == 1:
            cols = [per_row - 1 - c for c in cols]  # snake: right to left
        for c, text in zip(cols, row):
            x0 = margin + c * (bw + gap_x) if per_row > 1 else (W - bw) / 2
            box(d, (x0, y0, x0 + bw, y0 + bh), text)
            centers.append((x0, y0, x0 + bw, y0 + bh))
    for a, b in zip(centers, centers[1:]):
        if abs(a[1] - b[1]) < 1:  # same row
            if b[0] > a[0]:
                arrow(d, (a[2] + 6, (a[1] + a[3]) / 2), (b[0] - 6, (b[1] + b[3]) / 2))
            else:
                arrow(d, (a[0] - 6, (a[1] + a[3]) / 2), (b[2] + 6, (b[1] + b[3]) / 2))
        else:
            arrow(d, ((a[0] + a[2]) / 2, a[3] + 6), ((b[0] + b[2]) / 2, b[1] - 6))
    return _png(img)


def layers(groups: list[dict]) -> bytes:
    groups = [g for g in groups if g.get("name")][:6] or [{"name": "Application", "items": []}]
    margin, label_w, band_h, gap = 50, 330, 190, 70
    h = margin * 2 + len(groups) * band_h + (len(groups) - 1) * gap
    img, d = _canvas(h)
    for i, g in enumerate(groups):
        y0 = margin + i * (band_h + gap)
        d.rounded_rectangle((margin, y0, W - margin, y0 + band_h), radius=20, fill=FILL_ALT, outline=LINE, width=3)
        box(d, (margin + 14, y0 + 14, margin + label_w, y0 + band_h - 14), g["name"], size=34, bold=True, fill=FILL_DARK)
        items = [t for t in g.get("items") or [] if str(t).strip()][:5]
        if items:
            area = W - 2 * margin - label_w - 40
            iw = (area - (len(items) - 1) * 20) / len(items)
            for k, t in enumerate(items):
                x0 = margin + label_w + 20 + k * (iw + 20)
                box(d, (x0, y0 + 30, x0 + iw, y0 + band_h - 30), t, size=30, fill=WHITE)
        if i:
            cx = W / 2
            arrow(d, (cx - 40, y0 - gap + 8), (cx - 40, y0 - 8))
            arrow(d, (cx + 40, y0 - 8), (cx + 40, y0 - gap + 8))
    return _png(img)


def tree(root: str, groups: list[dict]) -> bytes:
    groups = [g for g in groups if g.get("name")][:6] or [{"name": "Module", "items": []}]
    margin, top_h, br_h, it_h, gap = 50, 150, 140, 100, 22
    n = len(groups)
    most = max(len(g.get("items") or []) for g in groups)
    h = margin * 2 + top_h + 110 + br_h + 50 + most * (it_h + gap)
    img, d = _canvas(h)
    rw = 620
    box(d, ((W - rw) / 2, margin, (W + rw) / 2, margin + top_h), root or "System", size=38, bold=True, fill=FILL_DARK)
    col = (W - 2 * margin) / n
    bw = min(400, col - 30)
    by = margin + top_h + 110
    mid_y = margin + top_h + 55
    d.line([(W / 2, margin + top_h), (W / 2, mid_y)], fill=LINE, width=4)
    xs = [margin + col * k + col / 2 for k in range(n)]
    d.line([(xs[0], mid_y), (xs[-1], mid_y)], fill=LINE, width=4)
    for x, g in zip(xs, groups):
        arrow(d, (x, mid_y), (x, by - 4))
        box(d, (x - bw / 2, by, x + bw / 2, by + br_h), g["name"], size=32, bold=True)
        y = by + br_h + 50
        items = [t for t in g.get("items") or [] if str(t).strip()][:8]
        if items:
            d.line([(x - bw / 2 + 24, by + br_h), (x - bw / 2 + 24, y + (len(items) - 1) * (it_h + gap) + it_h / 2)], fill=LINE, width=3)
        for t in items:
            d.line([(x - bw / 2 + 24, y + it_h / 2), (x - bw / 2 + 48, y + it_h / 2)], fill=LINE, width=3)
            box(d, (x - bw / 2 + 48, y, x + bw / 2, y + it_h), t, size=27, fill=WHITE, radius=12)
            y += it_h + gap
    return _png(img)


def entities(groups: list[dict]) -> bytes:
    groups = [g for g in groups if g.get("name")][:6] or [{"name": "Table", "items": ["id"]}]
    per_row = 3 if len(groups) > 4 else 2 if len(groups) > 1 else 1
    margin, gap, head_h, row_h = 60, 70, 90, 62
    bw = (W - 2 * margin - (per_row - 1) * gap) / per_row
    rows = [groups[i:i + per_row] for i in range(0, len(groups), per_row)]
    heights = [head_h + max(1, max(len(g.get("items") or []) for g in row)) * row_h for row in rows]
    h = margin * 2 + sum(heights) + (len(rows) - 1) * gap
    img, d = _canvas(h)
    y = margin
    for row, rh in zip(rows, heights):
        for k, g in enumerate(row):
            x0 = margin + k * (bw + gap)
            items = [str(t) for t in g.get("items") or [] if str(t).strip()][:8] or ["id"]
            bottom = y + head_h + len(items) * row_h
            d.rectangle((x0, y, x0 + bw, bottom), fill=WHITE, outline=LINE, width=3)
            d.rectangle((x0, y, x0 + bw, y + head_h), fill=FILL_DARK, outline=LINE, width=3)
            f = font(34, True)
            d.text((x0 + bw / 2, y + head_h / 2), wrap(g["name"], f, int(bw - 30))[0], font=f, fill=INK, anchor="mm")
            fi = font(28)
            for j, t in enumerate(items):
                ry = y + head_h + j * row_h
                if j:
                    d.line([(x0, ry), (x0 + bw, ry)], fill=(203, 213, 225), width=2)
                label = ("PK  " if j == 0 else "") + t
                d.text((x0 + 22, ry + row_h / 2), wrap(label, fi, int(bw - 40))[0], font=fi, fill=INK, anchor="lm")
        y += rh + gap
    return _png(img)


def render(block: dict) -> bytes:
    kind = block.get("figure_kind")
    if kind == "flow":
        return flow(block.get("nodes") or [])
    if kind == "layers":
        return layers(block.get("groups") or [])
    if kind == "tree":
        nodes = block.get("nodes") or []
        return tree(nodes[0] if nodes else "System", block.get("groups") or [])
    return entities(block.get("groups") or [])


def height_px(block: dict) -> int:
    """The drawn image's height in pixels (the same layout as the functions above), without drawing it."""
    kind = block.get("figure_kind")
    groups = [g for g in block.get("groups") or [] if g.get("name")][:6] or [{"name": "x", "items": []}]
    if kind == "flow":
        n = len([x for x in block.get("nodes") or [] if str(x).strip()][:12]) or 3
        rows = 1 if n <= 4 else -(-n // 3)
        return 120 + rows * 170 + (rows - 1) * 120
    if kind == "layers":
        return 100 + len(groups) * 190 + (len(groups) - 1) * 70
    if kind == "tree":
        most = max(len(g.get("items") or []) for g in groups)
        return 100 + 150 + 110 + 140 + 50 + min(most, 8) * 122
    per_row = 3 if len(groups) > 4 else 2 if len(groups) > 1 else 1
    rows = [groups[i:i + per_row] for i in range(0, len(groups), per_row)]
    return 120 + sum(90 + max(1, max(min(8, len(g.get("items") or [])) for g in r)) * 62 for r in rows) + (len(rows) - 1) * 70


def height_lines(block: dict) -> float:
    """Height on the page in body lines (inserted 6 inches wide; one line is about 20.7 pt)."""
    return height_px(block) / W * 6 * 72 / 20.7
