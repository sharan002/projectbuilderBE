"""Claude writes the content of review presentations and reports as structured JSON."""

from __future__ import annotations

import json
import logging
from datetime import date

from ..config import FALLBACK_MODELS, get_settings
from .stages import BY_KEY

log = logging.getLogger("portal.content")


class ContentError(Exception):
    pass


def _obj(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


_STR = {"type": "string"}
_INT = {"type": "integer"}
_STRS = {"type": "array", "items": _STR}
_INTS = {"type": "array", "items": _INT}

DECK_SCHEMA = _obj({
    "title_slide": _obj({
        "source_slide": _INT,
        "fills": {"type": "array", "items": _obj({"shape_id": _INT, "text": _STR})},
        "remove_shape_ids": _INTS,
        "title": _STR,
        "subtitle_lines": _STRS,
    }),
    "content_layout": _obj({
        "source_slide": _INT,
        "title_shape_id": _INT,
        "body_shape_id": _INT,
        "remove_shape_ids": _INTS,
    }),
    "slides": {"type": "array", "items": _obj({
        "title": _STR,
        "kind": {"type": "string", "enum": ["bullets", "table", "diagram"]},
        "bullets": {"type": "array", "items": _obj({"text": _STR, "level": _INT})},
        "columns": _STRS,
        "rows": {"type": "array", "items": _STRS},
        "nodes": _STRS,
        "notes": _STR,
    })},
})

REPORT_SCHEMA = _obj({
    "keep_blocks": _INT,
    "fills": {"type": "array", "items": _obj({"index": _INT, "text": _STR})},
    "blocks": {"type": "array", "items": _obj({
        "type": {"type": "string", "enum": ["heading1", "heading2", "paragraph", "bullet", "table", "page_break"]},
        "text": _STR,
        "columns": _STRS,
        "rows": {"type": "array", "items": _STRS},
    })},
})

COMMON_RULES = """You prepare review material for final-year engineering and computer-science student project teams in Indian colleges. A counsellor checks your output before the team receives it.

Accuracy rules:
- Describe the team's project as given: its title, description, features and (when provided) the real implementation notes. Do not invent features the project does not have.
- References and the literature survey: prefer the team's base papers when they are attached and summarise them faithfully. Otherwise cite only sources you are certain exist (well-known papers, standard textbooks, official documentation) with authors and year. Never invent titles, authors, DOIs, URLs or results. Fewer real references are better than many doubtful ones.
- Do not invent measured numbers (accuracy, test counts, performance). Where results belong, describe what is measured and how, or use values given in the project notes.
- Plain, formal academic English. No emoji.
- Write as the student team. Never mention AI, language models, ChatGPT, Gemini, Claude, or that any text, code or content was generated automatically."""

DECK_SYSTEM = COMMON_RULES + """

You write a presentation that is built inside the college's own PowerPoint template. You receive a description of the template's slides: each shape has a shape_id, kind, text and position (percent of the slide).

Template mapping:
- title_slide.source_slide: index of the template slide to use as the title slide (usually 0). In `fills`, give the new text for every shape that is a field or sample text on that slide: project title, team members with roll numbers, guide, department, college, review name, academic year, date. Keep fixed college text (college name, address, logos) unchanged by not listing it. Text may contain line breaks (\\n). List in remove_shape_ids any instruction or sample text that should not appear and cannot be reused.
- content_layout.source_slide: index of the template slide whose design suits ordinary content slides (often 1; the same as the title slide when the template has one slide). title_shape_id: the shape that holds the slide heading on it; body_shape_id: the main text area; use -1 when there is none (the text is then placed in the free area). remove_shape_ids: shapes on that slide with sample or field text (for example the title-slide fields, "Click to add", lorem ipsum) - never logos, pictures, college headers, footers or slide numbers.
- When the template has no slides, use -1 for every index and id, leave fills and remove lists empty, and give title and subtitle_lines.
- Always also give title_slide.title and title_slide.subtitle_lines (used if the fields cannot be filled).

Slides (do not repeat the title slide in `slides`):
- 12 to 18 slides following the outline given for this review. End with a "Thank You" slide (kind bullets, no bullets).
- kind "bullets": at most 6 bullets per slide, each under 18 words; level 0 or 1.
- kind "table": columns (2 to 5) and rows (at most 7), short cell text; leave bullets and nodes empty.
- kind "diagram": nodes, 3 to 8 short labels forming a left-to-right flow (for example an architecture or workflow); leave bullets, columns and rows empty.
- notes: 2 to 4 sentences of speaker notes that help the student explain the slide in the viva.
- For unused fields of a slide, give empty arrays."""

REPORT_SYSTEM = COMMON_RULES + """

You write the project report for this review as a list of blocks that is built into a Word document (in the college's Word template when one is given).

Template mapping (only when a template description is given; otherwise keep_blocks 0 and no fills):
- keep_blocks: how many leading template blocks to keep - usually the cover page and any certificate or declaration page. Everything after them is replaced by your blocks. Use 0 to replace the whole body.
- fills: new text for kept paragraphs that are fields (project title, names and roll numbers, guide, department, year). Do not list fixed college text.

Blocks:
- Chapters as heading1 ("1. Introduction"), sections as heading2 ("1.1 Problem Statement"), then paragraphs and bullets. Start each chapter after the first with a page_break block. Begin with an Abstract (heading1 + paragraph) before Chapter 1.
- Tables: type table with columns and rows; text holds the caption (for example "Table 2.1 Literature survey"). For other block types leave columns and rows empty.
- Paragraphs of 80 to 180 words. Formal, specific to this project."""

REPORT_LENGTH = {
    "first": "Chapters: Introduction, Literature Survey, System Analysis (existing and proposed system, requirements), System Design (architecture, modules, data design), Work Plan, References. About 3,000-4,000 words.",
    "second": "Chapters: Introduction, Literature Survey, System Analysis, System Design, Implementation (modules and features built so far, technologies, key algorithms), Testing (so far), Conclusion and Remaining Work, References. About 4,000-5,500 words.",
    "third": "The complete final report. Chapters: Introduction, Literature Survey, System Analysis, System Design, Implementation, Testing (test cases table), Results and Discussion, Conclusion and Future Enhancements, References. About 5,000-7,000 words.",
}


def project_brief(team: dict, stage_key: str, project_notes: str = "") -> str:
    st = BY_KEY[stage_key]
    members = [f"{m.get('name', '').strip()} ({m.get('roll', '').strip()})" for m in team.get("members", [])]
    feats = [f["text"] for f in team.get("features") or [] if not f.get("removed")]
    today = date.today()
    year = f"{today.year}-{str(today.year + 1)[2:]}" if today.month >= 6 else f"{today.year - 1}-{str(today.year)[2:]}"
    lines = [
        f"Review: {st['label']}",
        f"Project title: {team.get('title', '')}",
        f"Domain: {team.get('domain') or 'not given'}",
        f"Technology: {team.get('tech_stack') or 'not fixed yet - suggest a suitable stack'}",
        f"Description: {team.get('description', '')}",
        f"Team members (name and roll number): {', '.join(members)}",
        f"Guide: {team.get('guide') or 'not given'}",
        f"Degree: {team.get('degree') or 'not given'}",
        f"Department: {team.get('department') or 'not given'}",
        f"College: {team.get('college') or 'not given'}",
        f"Academic year: {year}; today's date: {today.strftime('%d %B %Y')}",
    ]
    if feats:
        lines += ["Features:", *[f"- {f}" for f in feats]]
    if project_notes.strip():
        lines += ["", "<implementation_notes>", project_notes.strip()[:14000], "</implementation_notes>"]
    return "\n".join(lines)


async def _structured(system: str, content: list, schema: dict, max_tokens: int, effort: str | None = None) -> dict:
    from ..agent.runner import manager  # shares the Anthropic client

    s = get_settings()
    model = s.content_model()
    params: dict = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": content}],
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort or s.portal_effort, "format": {"type": "json_schema", "schema": schema}},
    }
    if s.claude_use_fallbacks and model in FALLBACK_MODELS:
        params["betas"] = ["server-side-fallback-2026-07-01"]
        params["fallbacks"] = "default"
    async with manager.client.beta.messages.stream(**params) as stream:
        msg = await stream.get_final_message()
    if msg.stop_reason == "refusal":
        raise ContentError("The content could not be written for this project. Edit the project description and try again.")
    if msg.stop_reason == "max_tokens":
        raise ContentError("The content was too long and got cut off. Try again with shorter instructions.")
    text = next((b.text for b in msg.content if b.type == "text"), "")
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise ContentError(f"The generated content could not be read ({e}).") from e


def _user_content(paper_blocks: list, text: str) -> list:
    return [*paper_blocks, {"type": "text", "text": text}]


async def plan_deck(team: dict, stage_key: str, template_info: dict | None, notes: str,
                    instructions: str, paper_blocks: list) -> dict:
    st = BY_KEY[stage_key]
    parts = [
        "<project>", project_brief(team, stage_key, notes), "</project>", "",
        f"Outline for the {st['label']}: {st['outline']}", "",
        "<template>", json.dumps(template_info, ensure_ascii=False) if template_info else
        "No template: the default design is used. Use -1 for every index and id.", "</template>",
    ]
    if paper_blocks:
        parts += ["", "The team's base papers are attached above; use them for the literature survey and references."]
    if instructions.strip():
        parts += ["", "<counsellor_instructions>", instructions.strip(), "</counsellor_instructions>"]
    return await _structured(DECK_SYSTEM, _user_content(paper_blocks, "\n".join(parts)), DECK_SCHEMA, 32000)


async def plan_report(team: dict, stage_key: str, template_info: dict | None, notes: str,
                      instructions: str, paper_blocks: list) -> dict:
    parts = [
        "<project>", project_brief(team, stage_key, notes), "</project>", "",
        f"Report scope: {REPORT_LENGTH.get(stage_key, REPORT_LENGTH['first'])}", "",
        "<template>", json.dumps(template_info, ensure_ascii=False) if template_info else
        "No Word template: a cover page is added automatically. Use keep_blocks 0 and no fills.", "</template>",
    ]
    if paper_blocks:
        parts += ["", "The team's base papers are attached above; use them for the literature survey and references."]
    if instructions.strip():
        parts += ["", "<counsellor_instructions>", instructions.strip(), "</counsellor_instructions>"]
    return await _structured(REPORT_SYSTEM, _user_content(paper_blocks, "\n".join(parts)), REPORT_SCHEMA, 64000)
