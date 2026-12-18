"""Writes a complete college project report (50+ pages) in several calls.

1. Outline: chapters and sections, abstract, acknowledgement, abbreviations, references, notes on
   the team's base papers, and (with a college Word template) which template blocks to keep.
2. Chapters: each chapter is written in its own call (a few at a time), with its tables and figures.
3. Length check: while the estimated page count is below REPORT_MIN_PAGES, the shortest chapters get
   additional sections.

The result is the plan reportgen.build_full_report turns into the Word document. Calls go through
llm.Chain, so the writing service can change in the middle of a report (Gemini -> OpenAI -> Claude).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable

from ..config import get_settings
from .content import COMMON_RULES, _INT, _STR, _STRS, _obj, project_brief
from .llm import Chain

log = logging.getLogger("portal.report")

Progress = Callable[[str], Awaitable[None]]

FRONT_PAGES = ("certificate", "declaration", "acknowledgement", "abstract")

OUTLINE_SCHEMA = _obj({
    "keep_blocks": _INT,
    "fills": {"type": "array", "items": _obj({"index": _INT, "text": _STR})},
    "kept_pages": {"type": "array", "items": {"type": "string", "enum": list(FRONT_PAGES)}},
    "abstract": _STR,
    "keywords": _STRS,
    "acknowledgement": _STR,
    "abbreviations": {"type": "array", "items": _obj({"abbr": _STR, "full": _STR})},
    "paper_notes": {"type": "array", "items": _obj({"citation": _STR, "method": _STR, "findings": _STR, "limitations": _STR})},
    "references": _STRS,
    "chapters": {"type": "array", "items": _obj({
        "title": _STR,
        "sections": {"type": "array", "items": _obj({"heading": _STR, "points": _STR})},
        "tables": _STRS,
        "figures": _STRS,
    })},
})

BLOCK = _obj({
    "type": {"type": "string", "enum": ["paragraph", "bullet", "subheading", "table", "figure"]},
    "text": _STR,
    "columns": _STRS,
    "rows": {"type": "array", "items": _STRS},
    "figure_kind": {"type": "string", "enum": ["none", "flow", "layers", "tree", "entities"]},
    "nodes": _STRS,
    "groups": {"type": "array", "items": _obj({"name": _STR, "items": _STRS})},
})
CHAPTER_SCHEMA = _obj({"sections": {"type": "array", "items": _obj({"heading": _STR, "blocks": {"type": "array", "items": BLOCK}})}})

CHAPTERS = {
    "first": ["Introduction", "Literature Survey", "System Analysis", "Requirement Specification", "System Design",
              "Methodology and Implementation Plan", "Conclusion and Work Plan"],
    "second": ["Introduction", "Literature Survey", "System Analysis", "Requirement Specification", "System Design",
               "Implementation", "Testing", "Conclusion and Remaining Work"],
    "third": ["Introduction", "Literature Survey", "System Analysis", "Requirement Specification", "System Design",
              "Implementation", "Testing", "Results and Discussion", "Conclusion and Future Enhancements"],
}

REPORT_RULES = COMMON_RULES + """

You are writing a complete final-year project report of the kind Indian colleges expect (at least 50 printed pages on A4 at 12 pt with 1.5 line spacing). It is built into a Word document automatically: the cover page, certificate, declaration, table of contents, list of tables, list of figures and list of abbreviations are generated from your content, and headings, tables and figures are numbered automatically.

Writing rules:
- Formal academic English in the third person ("the system", "the proposed work"), specific to this project. No filler, no repetition between sections.
- Paragraphs of 120 to 220 words. Explain the why and the how, not just the what.
- Do not number headings, tables or figures yourself, and do not write "Table 1" or "Figure 1" in captions: numbering is added automatically. Refer to them in the text as "the table below" or "the following figure".
- Cite references by their number in square brackets, for example [3], using only the numbered reference list you are given.
- Never invent measured results (accuracy, response times, test counts). Where results belong, describe what is measured and how, or use values given in the implementation notes."""


def _clip(text, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def outline_prompt(team: dict, key: str, template_info: dict | None, notes: str, instructions: str,
                   has_papers: bool, target_words: int) -> str:
    chapters = CHAPTERS.get(key, CHAPTERS["third"])
    parts = [
        "<project>", project_brief(team, key, notes), "</project>", "",
        "Plan the report.",
        f"- chapters: exactly these, in this order: {'; '.join(chapters)}. Each chapter has 4 to 7 sections; give each "
        "section a heading (no numbers) and in `points` 1 to 3 sentences on what it must cover for this project.",
        "- For each chapter, list the tables (captions, no numbers) and figures (captions, no numbers) it will contain. "
        "Across the report plan 8 to 14 tables (for example literature survey comparison, hardware and software requirements, "
        "functional requirements, database tables, module description, test cases, comparison of existing and proposed systems) "
        "and 6 to 10 figures (for example system architecture, data flow, use case or module hierarchy, workflow of the main "
        "process, database entities, deployment).",
        f"- The chapters together will be about {target_words:,} words, so plan enough sections to fill them with substance.",
        "- abstract: 250 to 320 words. keywords: 5 to 7.",
        "- acknowledgement: 150 to 220 words thanking the head of the institution, the head of the department, the project "
        "guide (by name when given), the faculty, family and friends, written by the team.",
        "- abbreviations: 12 to 30 abbreviations actually used in this kind of project (for example API, UI, DBMS), with full forms.",
        "- references: 12 to 20 entries in IEEE style, without the [n] prefix. Put the team's base papers first when attached. "
        "Add only sources you are certain exist (well-known papers, standard textbooks, official documentation).",
        "- paper_notes: one entry per attached base paper (citation, method, findings, limitations); empty when none are attached.",
    ]
    if template_info:
        parts += ["", "<word_template>", json.dumps(template_info, ensure_ascii=False)[:20000], "</word_template>",
                  "The college's Word template is described above. keep_blocks: how many leading template blocks to keep "
                  "(usually the cover page, and any certificate or declaration page); everything after them is replaced. "
                  "fills: new text for kept paragraphs that are fields (project title, names and roll numbers, guide, department, "
                  "degree, year); never list fixed college text. kept_pages: which of certificate, declaration, acknowledgement "
                  "and abstract the kept blocks already contain (they are then not added again)."]
    else:
        parts += ["", "There is no Word template: use keep_blocks 0, no fills and no kept_pages."]
    if has_papers:
        parts += ["", "The team's base papers are attached above."]
    if instructions.strip():
        parts += ["", "<counsellor_instructions>", instructions.strip()[:4000], "</counsellor_instructions>"]
    return "\n".join(parts)


def _context(team: dict, key: str, notes: str, outline: dict) -> str:
    refs = "\n".join(f"[{i}] {r}" for i, r in enumerate(outline.get("references") or [], 1))
    papers = "\n".join(f"- {p.get('citation')}: method {p.get('method')}; findings {p.get('findings')}; limitations "
                       f"{p.get('limitations')}" for p in outline.get("paper_notes") or [])
    toc = "\n".join(f"{i}. {c.get('title')}: " + "; ".join(s.get("heading", "") for s in c.get("sections") or [])
                    for i, c in enumerate(outline.get("chapters") or [], 1))
    abbr = ", ".join(a.get("abbr", "") for a in outline.get("abbreviations") or [])
    parts = ["<project>", project_brief(team, key, notes), "</project>", "", "<report_outline>", toc, "</report_outline>",
             "", "<references>", refs or "(none)", "</references>"]
    if papers:
        parts += ["", "<base_papers>", papers, "</base_papers>"]
    if abbr:
        parts += ["", f"Abbreviations used in the report: {abbr}"]
    return "\n".join(parts)


BLOCK_RULES = """Blocks:
- paragraph: text is one paragraph (120 to 220 words). bullet: text is one list item (one sentence). subheading: text is a short heading inside a section (no number).
- table: text is the caption (no number); columns (2 to 6 short names) and rows (3 to 15 rows, each with one cell per column, short cell text).
- figure: text is the caption (no number), figure_kind and its content:
  flow: nodes are 3 to 9 steps in order (a workflow or data flow), each 1 to 5 words.
  layers: groups are 3 to 5 layers from top (user side) to bottom (data side), each with a name and 2 to 5 items (components).
  tree: nodes[0] is the root (the system), groups are 3 to 6 branches (modules or actors), each with 2 to 5 items (functions or use cases).
  entities: groups are 3 to 6 database tables or collections, each with a name and 3 to 7 items (fields, the key first).
- Put a short paragraph before every table and figure that introduces it. Leave unused fields empty: figure_kind "none", empty arrays."""


def chapter_prompt(context: str, number: int, chapter: dict, words: int, instructions: str) -> str:
    plan = "\n".join(f"- {s.get('heading')}: {s.get('points')}" for s in chapter.get("sections") or [])
    tables = "; ".join(chapter.get("tables") or []) or "as fits"
    figures = "; ".join(chapter.get("figures") or []) or "as fits"
    parts = [context, "",
             f"Write Chapter {number}: {chapter.get('title')}.",
             f"Sections to write, in this order (keep the headings, without numbers):\n{plan}",
             f"Tables in this chapter: {tables}.", f"Figures in this chapter: {figures}.",
             f"Length: at least {words:,} words of paragraph text in this chapter. Most blocks are paragraphs; use bullets "
             "sparingly for lists.", "", BLOCK_RULES]
    if instructions.strip():
        parts += ["", "<counsellor_instructions>", instructions.strip()[:2000], "</counsellor_instructions>"]
    return "\n".join(parts)


def extend_prompt(context: str, number: int, chapter: dict, words: int) -> str:
    have = "; ".join(s.get("heading", "") for s in chapter.get("sections") or [])
    return "\n".join([
        context, "",
        f"Chapter {number}: {chapter.get('title')} is too short for the report. Write 2 or 3 additional sections for it "
        f"(about {words:,} words in total) that add new, relevant material for this project: for example deeper "
        "explanation of a module or algorithm, design decisions and alternatives considered, security and validation, "
        "a worked example, or a further table or figure.",
        f"The chapter already has these sections, which must not be repeated: {have}.",
        "", BLOCK_RULES])


def _clean_block(b: dict) -> dict | None:
    kind = b.get("type")
    text = _clip(b.get("text"), 4000)
    if kind == "table":
        cols = [_clip(c, 60) for c in (b.get("columns") or [])][:6]
        rows = [[_clip(c, 300) for c in (list(r) + [""] * len(cols))[: len(cols)]] for r in (b.get("rows") or [])[:30]]
        return {"type": "table", "text": _clip(text, 200), "columns": cols, "rows": rows} if len(cols) >= 2 and rows else None
    if kind == "figure":
        fk = b.get("figure_kind") or "none"
        nodes = [_clip(n, 60) for n in (b.get("nodes") or [])][:12]
        groups = [{"name": _clip(g.get("name"), 50), "items": [_clip(i, 60) for i in (g.get("items") or [])][:8]}
                  for g in (b.get("groups") or [])[:7] if isinstance(g, dict)]
        ok = (fk == "flow" and len(nodes) >= 2) or (fk in ("layers", "entities") and groups) or (fk == "tree" and groups)
        return {"type": "figure", "text": _clip(text, 200), "figure_kind": fk, "nodes": nodes, "groups": groups} if ok else None
    if kind in ("paragraph", "bullet", "subheading") and text:
        return {"type": kind, "text": text if kind != "subheading" else _clip(text, 150).rstrip(" :.")}
    return None


def clean_sections(raw: dict) -> list[dict]:
    out = []
    for s in (raw or {}).get("sections") or []:
        if not isinstance(s, dict):
            continue
        blocks = [x for x in (_clean_block(b) for b in s.get("blocks") or [] if isinstance(b, dict)) if x]
        if blocks:
            out.append({"heading": _clip(s.get("heading"), 150) or "Overview", "blocks": blocks})
    return out


def chapter_words(chapter: dict) -> int:
    return sum(len(b.get("text", "").split()) for s in chapter.get("sections") or [] for b in s.get("blocks") or []
               if b["type"] in ("paragraph", "bullet"))


def word_targets(chapters: list[dict], total: int) -> list[int]:
    weights = []
    for c in chapters:
        w = max(3, len(c.get("sections") or []))
        title = (c.get("title") or "").lower()
        if "conclusion" in title:
            w *= 0.55
        elif any(k in title for k in ("literature", "design", "implementation")):
            w *= 1.25
        weights.append(w)
    total_w = sum(weights) or 1
    return [int(min(3400, max(900, total * w / total_w))) for w in weights]


async def write_report(team: dict, key: str, template_info: dict | None, notes: str, instructions: str,
                       pdfs: list[tuple[str, bytes]], progress: Progress, estimate: Callable[[dict], int]) -> dict:
    """The full report plan for reportgen.build_full_report. `estimate(plan)` returns its page count."""
    s = get_settings()
    chain = Chain()
    min_pages = max(10, s.report_min_pages)
    target_words = max(9000, int(min_pages * 310))

    await progress("Planning the report outline")
    outline = await chain.json(REPORT_RULES, outline_prompt(team, key, template_info, notes, instructions, bool(pdfs), target_words),
                               OUTLINE_SCHEMA, max_tokens=16000, pdfs=pdfs)
    chapters = [c for c in outline.get("chapters") or [] if isinstance(c, dict) and c.get("title")]
    if not chapters:
        chapters = [{"title": t, "sections": [], "tables": [], "figures": []} for t in CHAPTERS.get(key, CHAPTERS["third"])]
    outline["chapters"] = chapters
    context = _context(team, key, notes, outline)
    targets = word_targets(chapters, target_words)

    written: list[dict | None] = [None] * len(chapters)
    done = 0
    sem = asyncio.Semaphore(3)

    async def one(i: int):
        nonlocal done
        async with sem:
            raw = await chain.json(REPORT_RULES, chapter_prompt(context, i + 1, chapters[i], targets[i], instructions),
                                   CHAPTER_SCHEMA, max_tokens=24000)
            written[i] = {"title": _clip(chapters[i]["title"], 120), "sections": clean_sections(raw)}
            done += 1
            await progress(f"Writing chapters ({done} of {len(chapters)} done)")

    await progress(f"Writing chapters (0 of {len(chapters)} done)")
    await asyncio.gather(*(one(i) for i in range(len(chapters))))
    kept = [i for i, c in enumerate(written) if c and c["sections"]]
    body = [written[i] for i in kept]
    targets = [targets[i] for i in kept]
    if not body:
        from .content import ContentError
        raise ContentError("The report chapters came back empty. Generate again.")

    plan = {
        "keep_blocks": int(outline.get("keep_blocks") or 0) if template_info else 0,
        "fills": outline.get("fills") or [] if template_info else [],
        "kept_pages": [p for p in outline.get("kept_pages") or [] if p in FRONT_PAGES] if template_info else [],
        "abstract": outline.get("abstract") or "",
        "keywords": [_clip(k, 60) for k in outline.get("keywords") or []][:8],
        "acknowledgement": outline.get("acknowledgement") or "",
        "abbreviations": sorted(({"abbr": _clip(a.get("abbr"), 20), "full": _clip(a.get("full"), 120)}
                                 for a in outline.get("abbreviations") or [] if a.get("abbr") and a.get("full")),
                                key=lambda a: a["abbr"].upper())[:40],
        "references": [_clip(r, 500) for r in outline.get("references") or [] if str(r).strip()][:30],
        "chapters": body,
        "appendix": [],
    }

    # Length check: add sections to the shortest chapters until the estimate reaches the minimum
    # (with a 10% margin: the estimate runs a little above what Word lays out).
    goal = int(min_pages * 1.1) + 1
    for _round in range(3):
        pages = estimate(plan)
        if pages >= goal:
            break
        await progress(f"Extending the report (about {pages} of {min_pages}+ pages)")
        missing_words = (goal + 2 - pages) * 330
        order = sorted(range(len(body)), key=lambda i: chapter_words(body[i]) / max(1, targets[i]))
        picks = order[: max(2, min(4, missing_words // 1200 + 1))]
        each = max(900, min(2400, missing_words // max(1, len(picks))))

        async def extend(i: int):
            async with sem:
                raw = await chain.json(REPORT_RULES, extend_prompt(context, i + 1, body[i], each), CHAPTER_SCHEMA, max_tokens=16000)
                body[i]["sections"] += clean_sections(raw)

        await asyncio.gather(*(extend(i) for i in picks))
    log.info("report for team %s written with %s (%s pages estimated)", team.get("_id"), ",".join(chain.used), estimate(plan))
    return plan
