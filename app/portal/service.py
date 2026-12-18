"""Portal logic shared by the student and counsellor routes: generation jobs and builder projects."""

from __future__ import annotations

import asyncio
import base64
import logging
import uuid
from datetime import datetime, timezone

from bson import Binary
from fastapi import HTTPException

from ..config import get_settings
from ..db import get_db
from ..services.zipper import build_zip, slugify
from ..storage import file_ref, get_storage
from . import content
from .stages import BY_KEY, MOD_KEY, STAGE_KEYS, empty_review, feature_baseline, modification_count, stage_index

log = logging.getLogger("portal")
_jobs: dict[str, asyncio.Task] = {}
MAX_PAPER_BYTES_TO_CLAUDE = 20 * 1024 * 1024


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso() -> str:
    return now().isoformat()


async def get_team(team_id: str) -> dict:
    team = await get_db().teams.find_one({"_id": team_id})
    if not team:
        raise HTTPException(404, "Team not found")
    for k in STAGE_KEYS:
        team.setdefault("reviews", {}).setdefault(k, empty_review())
    return team


def active_features(team: dict) -> list[str]:
    return [f["text"] for f in team.get("features") or [] if not f.get("removed")]


def review_template(team: dict, key: str, slot: str = "template") -> dict | None:
    """This review's template, or the most recent one from an earlier review."""
    for k in reversed(STAGE_KEYS[: stage_index(key) + 1]):
        ref = (team["reviews"].get(k) or {}).get(slot)
        if ref:
            return ref
    return None


async def set_review(team_id: str, key: str, fields: dict) -> None:
    update = {f"reviews.{key}.{k}": v for k, v in fields.items()}
    update["updated_at"] = now()
    await get_db().teams.update_one({"_id": team_id}, {"$set": update})


# ---------------------------------------------------------------- builder project context


async def project_notes(team: dict) -> str:
    """Implementation notes for content written in the second and third reviews."""
    pid = team.get("builder_project_id")
    if not pid:
        return ""
    db = get_db()
    project = await db.projects.find_one({"_id": pid})
    if not project:
        return ""
    parts = [f"Tech stack: {project.get('tech_stack') or 'see notes'}"]
    if project.get("agent_notes"):
        parts += ["Architecture notes:", project["agent_notes"]]
    readme = await db.files.find_one({"project_id": pid, "path": {"$regex": "^readme\\.md$", "$options": "i"}})
    if readme:
        parts += ["README:", readme["content"][:8000]]
    return "\n".join(parts)


async def paper_blocks(team: dict) -> list:
    """The team's base papers as PDF document blocks (within the request size limit)."""
    blocks, total = [], 0
    storage = get_storage()
    for paper in team.get("papers") or []:
        if paper.get("content_type") != "application/pdf" or total + paper["size"] > MAX_PAPER_BYTES_TO_CLAUDE:
            continue
        try:
            data = await storage.get(paper["key"])
        except Exception:  # noqa: BLE001
            log.warning("could not read paper %s", paper.get("key"))
            continue
        total += len(data)
        blocks.append({"type": "document", "title": paper["name"][:200],
                       "source": {"type": "base64", "media_type": "application/pdf",
                                  "data": base64.standard_b64encode(data).decode()}})
    return blocks


async def paper_files(team: dict) -> list[tuple[str, bytes]]:
    """The team's base papers as (name, PDF bytes), within the request size limit."""
    out, total = [], 0
    storage = get_storage()
    for paper in team.get("papers") or []:
        if paper.get("content_type") != "application/pdf" or total + paper["size"] > MAX_PAPER_BYTES_TO_CLAUDE:
            continue
        try:
            data = await storage.get(paper["key"])
        except Exception:  # noqa: BLE001
            log.warning("could not read paper %s", paper.get("key"))
            continue
        total += len(data)
        out.append((paper["name"][:200], data))
    return out


CODE_EXTS = (".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".php", ".go", ".cs", ".kt", ".dart", ".rb")
CODE_SKIP = ("test", "spec", "config", "setup", "migration", "seed", ".min.", "lock", "node_modules", "dist/", "build/",
             "__init__", "vite-env", "setupTests", "reportWebVitals")
CODE_RANK = ("main", "app", "server", "route", "model", "controller", "service", "api", "index", "views", "schema")


async def code_excerpts(team: dict, max_files: int = 6, max_lines: int = 90, total_lines: int = 480) -> list[dict]:
    """Key source files of the team's built project, for the report's code appendix."""
    pid = team.get("builder_project_id")
    if not pid:
        return []
    files = [f async for f in get_db().files.find({"project_id": pid}, {"path": 1, "content": 1})]
    picks = []
    for f in files:
        path = f["path"]
        low = path.lower()
        if not low.endswith(CODE_EXTS) or any(k in low for k in CODE_SKIP) or len(f["content"]) < 200:
            continue
        score = sum(3 for k in CODE_RANK if k in low.rsplit("/", 1)[-1]) - low.count("/")
        picks.append((score, path, f["content"]))
    picks.sort(key=lambda x: (-x[0], x[1]))
    out, used = [], 0
    for _score, path, content in picks[:max_files]:
        lines = content.replace("\r\n", "\n").split("\n")
        room = min(max_lines, total_lines - used)
        if room < 20:
            break
        chunk = lines[:room]
        if len(lines) > room:
            chunk.append("    ...")
        used += len(chunk)
        out.append({"path": path, "code": "\n".join(chunk).rstrip()})
    return out


def doc_meta(team: dict, what: str) -> dict:
    names = ", ".join(m.get("name", "") for m in team.get("members", []) if m.get("name"))
    return {"author": names, "title": team.get("title", ""), "subject": what}


# ---------------------------------------------------------------- presentation / report jobs


def job_running(team_id: str, key: str, what: str) -> bool:
    task = _jobs.get(f"{team_id}:{key}:{what}")
    return bool(task and not task.done())


async def start_job(team_id: str, key: str, what: str, instructions: str, by: str) -> None:
    if what not in ("ppt", "report"):
        raise HTTPException(400, "Unknown output.")
    if what == "report" and not BY_KEY[key]["report"]:
        raise HTTPException(400, f"The {BY_KEY[key]['label']} has no report.")
    if job_running(team_id, key, what):
        raise HTTPException(409, "This file is already being generated.")
    await get_team(team_id)
    await set_review(team_id, key, {f"jobs.{what}": {"status": "running", "at": iso(), "by": by,
                                                       "instructions": instructions[:4000], "error": None}})
    _jobs[f"{team_id}:{key}:{what}"] = asyncio.create_task(_run_job(team_id, key, what, instructions, by))


async def _run_job(team_id: str, key: str, what: str, instructions: str, by: str) -> None:
    from . import pptgen, reportgen

    storage = get_storage()
    try:
        team = await get_team(team_id)
        notes = await project_notes(team) if BY_KEY[key]["project"] else ""
        papers = await paper_blocks(team) if what == "ppt" else []
        title = slugify(team.get("title") or "project")
        if what == "ppt":
            ref = review_template(team, key)
            template = await storage.get(ref["key"]) if ref else None
            info = await asyncio.to_thread(pptgen.describe_template, template) if template else None
            plan = await content.plan_deck(team, key, info, notes, instructions, papers)
            data = await asyncio.to_thread(pptgen.build_deck, template, plan, doc_meta(team, "Project presentation"))
            name = f"{title}-{key}-review.pptx"
        else:
            from . import report as report_writer

            async def progress(text: str) -> None:
                await set_review(team_id, key, {f"jobs.{what}.progress": text[:200]})

            ref = review_template(team, key, "report_template")
            template = await storage.get(ref["key"]) if ref else None
            info = await asyncio.to_thread(reportgen.describe_docx, template) if template else None
            plan = await report_writer.write_report(team, key, info, notes, instructions, await paper_files(team),
                                                    progress, reportgen.estimate_pages)
            if BY_KEY[key]["project"]:
                plan["appendix"] = await code_excerpts(team)
            await progress("Building the Word document")
            data = await asyncio.to_thread(reportgen.build_full_report, template, plan, cover_info(team, key),
                                           doc_meta(team, "Project report"))
            name = f"{title}-{'final' if key == 'third' else key + '-review'}-report.docx"
        await save_output(team_id, key, what, data, name, by)
        await set_review(team_id, key, {f"jobs.{what}": {"status": "done", "at": iso(), "by": by, "error": None,
                                                           "instructions": instructions[:4000]}})
    except asyncio.CancelledError:
        await set_review(team_id, key, {f"jobs.{what}": {"status": "failed", "at": iso(), "by": by,
                                                           "error": "Stopped.", "instructions": instructions[:4000]}})
        raise
    except Exception as e:  # noqa: BLE001 - shown to the counsellor
        from .llm import AllProvidersFailed

        log.exception("generating %s for %s/%s failed", what, team_id, key)
        msg = str(e) if isinstance(e, (content.ContentError, AllProvidersFailed)) else f"{type(e).__name__}: {e}"
        await set_review(team_id, key, {f"jobs.{what}": {"status": "failed", "at": iso(), "by": by,
                                                           "error": msg[:600], "instructions": instructions[:4000]}})
    finally:
        _jobs.pop(f"{team_id}:{key}:{what}", None)


def cover_info(team: dict, key: str) -> dict:
    t = now()
    start = t.year if t.month >= 6 else t.year - 1
    return {
        "title": team.get("title", ""),
        "review": "Final Project Report" if key == "third" else f"{BY_KEY[key]['label']} Report",
        "members": [f"{m.get('name', '')} ({m.get('roll', '')})" for m in team.get("members", [])],
        "guide": team.get("guide", ""),
        "degree": team.get("degree", ""),
        "department": team.get("department", ""),
        "college": team.get("college", ""),
        "year": str(t.year),
        "academic_year": f"{start}-{str(start + 1)[2:]}",
        "month_year": t.strftime("%B %Y").upper(),
    }


async def save_output(team_id: str, key: str, what: str, data: bytes, name: str, by: str) -> dict:
    """Store a generated or uploaded output and replace the previous draft."""
    storage = get_storage()
    team = await get_team(team_id)
    old = (team["reviews"][key].get("outputs") or {}).get(what)
    skey = storage.new_key("teams", team_id, key, what, filename=name)
    await storage.put(skey, data, name)
    ref = file_ref(skey, name, len(data), by)
    await set_review(team_id, key, {f"outputs.{what}": ref})
    if old and old.get("key") != skey:
        await storage.delete(old["key"])
    return ref


async def recover_jobs() -> None:
    """After a restart, jobs that were running are marked failed so they can be retried."""
    db = get_db()
    async for team in db.teams.find({}, {"reviews": 1}):
        update = {}
        for k, review in (team.get("reviews") or {}).items():
            for what, job in (review.get("jobs") or {}).items():
                if job and job.get("status") == "running" and what != "project":
                    update[f"reviews.{k}.jobs.{what}.status"] = "failed"
                    update[f"reviews.{k}.jobs.{what}.error"] = "The server restarted. Generate again."
        if update:
            await db.teams.update_one({"_id": team["_id"]}, {"$set": update})


# ---------------------------------------------------------------- builder projects (second and third reviews)


async def ensure_builder_project(team: dict) -> tuple[dict, bool]:
    """The team's own builder project: a copy of the catalogue project, or a new empty one.

    Returns (project, is_new_build) - is_new_build is True when there are no files to start from.
    """
    db = get_db()
    if team.get("builder_project_id"):
        project = await db.projects.find_one({"_id": team["builder_project_id"]})
        if project:
            has_files = bool(await db.files.count_documents({"project_id": project["_id"]}, limit=1))
            return project, not has_files

    base = None
    if team.get("catalog_id"):
        entry = await db.catalog.find_one({"_id": team["catalog_id"]})
        if entry and entry.get("base_project_id"):
            base = await db.projects.find_one({"_id": entry["base_project_id"]})

    lead = (team.get("members") or [{}])[0].get("name", "")
    students = ", ".join(m.get("name", "") for m in team.get("members", []) if m.get("name"))
    project = {
        "_id": uuid.uuid4().hex,
        "title": team.get("title") or "Student project",
        "auto_title": False,
        "description": team.get("description") or team.get("title") or "Student project",
        "tech_stack": (base or {}).get("tech_stack") or team.get("tech_stack") or "",
        "extra_requirements": "",
        "student_name": students or lead,
        "status": "new",
        "active_run_id": None,
        "current_version": 0,
        "file_count": 0,
        "dirty": False,
        "last_summary": None,
        "last_error": None,
        "team_id": team["_id"],
        "source_project_id": base["_id"] if base else None,
        "created_at": now(),
        "updated_at": now(),
    }
    if len(project["description"]) < 10:
        project["description"] = f"{project['description']} - final-year student project"
    if base:
        project["agent_notes"] = base.get("agent_notes")
    await db.projects.insert_one(project)

    is_new = True
    if base:
        files = {f["path"]: f["content"] async for f in db.files.find({"project_id": base["_id"]})}
        if files:
            is_new = False
            await db.files.insert_many([{"project_id": project["_id"], "path": p, "content": c,
                                         "size": len(c.encode("utf-8")), "updated_at": now()} for p, c in files.items()])
            async for a in db.attachments.find({"project_id": base["_id"], "scope": "project"}):
                a["_id"] = uuid.uuid4().hex
                a["project_id"] = project["_id"]
                await db.attachments.insert_one(a)
            data = build_zip(files, slugify(project["title"]))
            summary = f"Copied from \"{base['title']}\" (v{base.get('current_version', 0)}) for this team."
            await db.versions.insert_one({"project_id": project["_id"], "version": 1, "run_id": None,
                                          "summary": summary, "created_at": now(), "file_count": len(files),
                                          "size": len(data), "zip": Binary(data) if len(data) <= 15 * 1024 * 1024 else None})
            await db.messages.insert_one({"_id": uuid.uuid4().hex, "project_id": project["_id"], "role": "assistant",
                                          "content": summary, "version": 1, "run_id": None, "created_at": now()})
            await db.projects.update_one({"_id": project["_id"]}, {"$set": {
                "current_version": 1, "file_count": len(files), "status": "ready", "last_summary": summary}})
    await db.teams.update_one({"_id": team["_id"]}, {"$set": {"builder_project_id": project["_id"], "updated_at": now()}})
    return await db.projects.find_one({"_id": project["_id"]}), is_new


async def copy_papers_to_project(team: dict, project_id: str) -> int:
    """Give the code builder the team's base papers: each PDF not copied yet becomes a brief attachment of
    the team's builder project, which a build reads. Stays within the builder's attachment limits.
    Returns how many were copied."""
    s, db, storage = get_settings(), get_db(), get_storage()
    present = [a async for a in db.attachments.find({"project_id": project_id, "scope": "project"},
                                                     {"team_paper_id": 1, "size": 1})]
    done = {a.get("team_paper_id") for a in present}
    count, total, copied = len(present), sum(a.get("size", 0) for a in present), 0
    for paper in team.get("papers") or []:
        if count >= s.max_attachments_per_run:
            break
        size = paper.get("size", 0)
        if (paper["id"] in done or paper.get("content_type") != "application/pdf"
                or size > s.max_attachment_mb * 1024 * 1024 or total + size > MAX_PAPER_BYTES_TO_CLAUDE):
            continue
        try:
            data = await storage.get(paper["key"])
        except Exception:  # noqa: BLE001 - a missing file must not stop the build
            log.warning("base paper %s of team %s could not be read", paper["id"], team["_id"])
            continue
        await db.attachments.insert_one({
            "_id": uuid.uuid4().hex, "project_id": project_id, "name": f"Base paper - {paper['name']}"[:200],
            "media_type": "application/pdf", "size": len(data), "scope": "project", "run_id": None, "data": data,
            "team_paper_id": paper["id"], "created_at": now()})
        count, total, copied = count + 1, total + len(data), copied + 1
    return copied


def feature_delta(team: dict, key: str) -> tuple[list[str], list[str]]:
    """Features added and removed since the previous project build (Second Review or last modification)."""
    current = active_features(team)
    if key != MOD_KEY:
        return current, [f["text"] for f in team.get("features") or [] if f.get("removed")]
    before = feature_baseline(team)
    return [f for f in current if f not in before], [f for f in before if f not in current]


# ---------------------------------------------------------------- modification requests


async def submit_modification(team: dict) -> None:
    """The team sends a modification request: counted, and waiting for the counsellor to accept it."""
    review = team["reviews"][MOD_KEY]
    added, removed = feature_delta(team, MOD_KEY)
    note = (review.get("student_note") or "").strip()
    if not added and not removed and len(note) < 5:
        raise HTTPException(400, "Add or remove at least one feature, or describe the modification you need in the note.")
    n = modification_count(team) + 1
    await get_db().teams.update_one({"_id": team["_id"]}, {"$set": {
        "modifications.count": n,
        **{f"reviews.{MOD_KEY}.{k}": v for k, v in {
            "status": "submitted", "submitted_at": now(), "counsellor_note": "", "request_no": n,
            "request_status": "pending", "request_added": added, "request_removed": removed,
            "accepted_at": None, "accepted_by": None}.items()},
        "updated_at": now()}})


async def accept_modification(team_id: str, note: str, by: str) -> None:
    """The counsellor accepts the request: from now on the project can be rebuilt for it."""
    team = await get_team(team_id)
    review = team["reviews"][MOD_KEY]
    if review["status"] != "submitted":
        raise HTTPException(409, "There is no modification request waiting to be accepted.")
    if review.get("request_status") == "accepted":
        return
    fields = {"request_status": "accepted", "accepted_at": now(), "accepted_by": by}
    if note.strip():
        fields["counsellor_note"] = note.strip()
    await set_review(team_id, MOD_KEY, fields)


def require_accepted(team: dict, key: str) -> None:
    if key == MOD_KEY and team["reviews"][MOD_KEY].get("request_status") != "accepted":
        raise HTTPException(409, "Accept the team's modification request first. The project is rebuilt only for an accepted request.")


async def start_new_modification(team: dict) -> None:
    """After a release, the team starts another request: the released round moves to the history."""
    review = team["reviews"][MOD_KEY]
    if review["status"] != "approved":
        raise HTTPException(409, "Your current modification request is still open.")
    if preparing(team_id_of(team), review):
        raise HTTPException(409, "The files for your last request are still being prepared. Try again when they are ready.")
    entry = {
        "n": review.get("request_no") or modification_count(team), "requested_at": review.get("submitted_at"),
        "note": review.get("student_note", ""), "added": review.get("request_added") or [],
        "removed": review.get("request_removed") or [], "accepted_at": review.get("accepted_at"),
        "accepted_by": review.get("accepted_by"), "approved_at": review.get("approved_at"),
        "approved_by": review.get("approved_by"), "counsellor_note": review.get("counsellor_note", ""),
        "outputs": review.get("outputs") or {}, "project_version": review.get("project_version"),
        "features_snapshot": review.get("features_snapshot") if review.get("features_snapshot") is not None
        else active_features(team),
    }
    fresh = empty_review()
    for k in ("template", "report_template", "want_report"):
        fresh[k] = review.get(k, fresh[k])
    update = {"$push": {"modifications.history": entry}, "$set": {f"reviews.{MOD_KEY}": fresh, "updated_at": now()}}
    if not (team.get("modifications") or {}).get("count"):
        update["$set"]["modifications.count"] = modification_count(team)
    await get_db().teams.update_one({"_id": team["_id"], f"reviews.{MOD_KEY}.status": "approved"}, update)


def default_instruction(team: dict, key: str, is_new_build: bool, copied: bool) -> str:
    feats = active_features(team)
    own = {f["text"] for f in team.get("features") or [] if f.get("own")}
    listing = "\n".join(f"- {f}{' (added by the team)' if f in own else ''}" for f in feats)
    if is_new_build:
        text = (f"Build this student project for the {BY_KEY[key]['label']}.\n\n"
                f"It must include these features:\n{listing or '- (no features listed: choose suitable ones)'}")
        if any(p.get("content_type") == "application/pdf" for p in team.get("papers") or []):
            text += ("\n\nThe team's base papers are attached. Where they fit this project, follow the method, "
                     "algorithms and datasets they describe, and name the papers in the README.")
        return text
    added, removed = feature_delta(team, key)
    if key == "second":
        lines = [f"Customise this project for a student team's {BY_KEY[key]['label']}."]
        if copied:
            lines.append(f"- Project title: \"{team.get('title')}\". Use it as the app's visible name, page titles "
                         "and README title.")
            lines.append(f"- Project description: {team.get('description')}")
        lines.append("- Make sure every feature below is fully implemented. Most already exist; implement only the "
                     "missing ones and keep the rest working.")
        lines.append(listing)
        if removed:
            lines.append("- Remove these features, which the team does not want:\n" + "\n".join(f"- {r}" for r in removed))
        lines.append("- Keep the README feature list in sync.")
        return "\n".join(lines)
    review = team["reviews"][MOD_KEY]
    note = (review.get("student_note") or "").strip()
    title = f"Modification request #{review.get('request_no') or modification_count(team) or 1} from the student team."
    if not added and not removed:
        text = (f"{title} The feature list is unchanged; apply the change the team describes below, keep every feature "
                "working end to end, and update the README.")
        return text + (f"\n\nThe team's request:\n{note}" if note else "") + "\n\nFeatures:\n" + listing
    lines = [title]
    if note:
        lines.append(f"The team's request:\n{note}")
    if added:
        lines.append("Add these features:\n" + "\n".join(f"- {a}" for a in added))
    if removed:
        lines.append("Remove these features:\n" + "\n".join(f"- {r}" for r in removed))
    lines.append("Keep everything else working and update the README.")
    return "\n\n".join(lines)


async def start_project_run(team_id: str, key: str, instruction: str, by: str) -> dict:
    from ..agent.runner import manager

    if not BY_KEY[key]["project"]:
        raise HTTPException(400, "Only the second and third reviews include the project.")
    team = await get_team(team_id)
    require_accepted(team, key)
    project, is_new = await ensure_builder_project(team)
    await copy_papers_to_project(team, project["_id"])
    db = get_db()
    if is_new:
        listing = "\n".join(f"- {f}" for f in active_features(team))
        await db.projects.update_one({"_id": project["_id"]}, {"$set": {
            "extra_requirements": f"Features the student team needs:\n{listing}"[:10000]}})
        project = await db.projects.find_one({"_id": project["_id"]})
    await db.projects.update_one({"_id": project["_id"]}, {"$set": {"portal_review": key}})
    try:
        run = await manager.start(project, "build" if is_new else "edit", instruction.strip())
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    await set_review(team_id, key, {
        "jobs.project": {"status": "running", "at": iso(), "by": by, "run_id": run["_id"], "error": None},
        "features_snapshot": active_features(team),
    })
    return run


async def attach_project_zip(team_id: str, key: str, version: int | None, by: str) -> dict:
    """Store a builder version's ZIP as this review's project deliverable."""
    team = await get_team(team_id)
    pid = team.get("builder_project_id")
    if not pid:
        raise HTTPException(400, "This team has no project yet. Generate the project first.")
    db = get_db()
    project = await db.projects.find_one({"_id": pid})
    if not project:
        raise HTTPException(404, "The team's project was deleted.")
    query = {"project_id": pid} if version is None else {"project_id": pid, "version": version}
    v = await db.versions.find_one(query, sort=[("version", -1)])
    if v and v.get("zip"):
        data, number = bytes(v["zip"]), v["version"]
    else:
        files = {f["path"]: f["content"] async for f in db.files.find({"project_id": pid})}
        if not files:
            raise HTTPException(400, "The project has no files yet.")
        data, number = build_zip(files, slugify(project["title"])), project.get("current_version", 0)
    name = f"{slugify(team.get('title') or project['title'])}-{key}-review-v{number}.zip"
    ref = await save_output(team_id, key, "zip", data, name, by)
    await set_review(team_id, key, {"project_version": number})
    return ref


async def on_builder_run_finished(project_id: str, run_id: str, status: str, version: int | None) -> None:
    """Runner hook: while a team review waits for its project, the next run that produces a version
    (including a retry or follow-up chat started in the builder) is attached to the review."""
    db = get_db()
    project = await db.projects.find_one({"_id": project_id}, {"team_id": 1, "portal_review": 1})
    if not project or not project.get("team_id") or not project.get("portal_review"):
        return
    team_id, key = project["team_id"], project["portal_review"]
    team = await db.teams.find_one({"_id": team_id}, {f"reviews.{key}.jobs.project": 1})
    job = (((team or {}).get("reviews") or {}).get(key) or {}).get("jobs", {}).get("project") or {}
    if status == "succeeded" and version:
        await db.projects.update_one({"_id": project_id}, {"$set": {"portal_review": None}})
        try:
            await attach_project_zip(team_id, key, version, job.get("by") or "")
            await set_review(team_id, key, {"jobs.project.status": "done", "jobs.project.at": iso(),
                                            "jobs.project.run_id": run_id, "jobs.project.error": None})
        except Exception as e:  # noqa: BLE001
            await set_review(team_id, key, {"jobs.project.status": "failed", "jobs.project.error": str(e)[:400]})
            return
        await start_pending(team_id, key)  # the presentation and report describe the built project
    elif status != "succeeded":
        await set_review(team_id, key, {"jobs.project.status": "failed", "jobs.project.at": iso(),
                                        "jobs.project.run_id": run_id,
                                        "jobs.project.error": f"The build run {status}. Open it in the builder and retry."})


# ---------------------------------------------------------------- automatic generation after approval
#
# The counsellor only approves. Approving starts everything the review produces: the project build
# (Second Review and modifications) and, once it is attached, the presentation and the report (when
# the team asked for one). Each file appears in the team's portal as soon as it is ready.


def team_id_of(team: dict) -> str:
    return team["_id"]


def preparing(team_id: str, review: dict) -> list[str]:
    """Outputs of an approved review that are still being made (ppt / report / zip)."""
    jobs, outputs = review.get("jobs") or {}, review.get("outputs") or {}
    out = []
    if (jobs.get("project") or {}).get("status") == "running":
        out.append("zip")
    for what in (review.get("auto") or {}).get("pending") or []:
        job = jobs.get(what) or {}
        if not outputs.get(what) and job.get("status") != "failed" and (jobs.get("project") or {}).get("status") != "failed":
            out.append(what)
    return list(dict.fromkeys(out))


def problems(review: dict) -> list[str]:
    """Outputs whose generation failed (the counsellor retries them)."""
    jobs = review.get("jobs") or {}
    return [("zip" if w == "project" else w) for w, j in jobs.items() if j and j.get("status") == "failed"]


async def project_mode(team: dict) -> tuple[bool, bool]:
    """(is_new_build, copied): what building the team's project will do (see default_instruction)."""
    db = get_db()
    if team.get("builder_project_id"):
        existing = await db.projects.find_one({"_id": team["builder_project_id"]}, {"_id": 1})
        if existing:
            return not await db.files.count_documents({"project_id": existing["_id"]}, limit=1), True
    if team.get("catalog_id"):
        entry = await db.catalog.find_one({"_id": team["catalog_id"]}, {"base_project_id": 1})
        if entry and entry.get("base_project_id") and await db.projects.find_one({"_id": entry["base_project_id"]}, {"_id": 1}):
            return False, True
    return True, False


async def auto_generate(team_id: str, key: str, by: str) -> None:
    """Start every missing output of an approved review (also used to retry after a failure)."""
    team = await get_team(team_id)
    st, review = BY_KEY[key], team["reviews"][key]
    outputs = review.get("outputs") or {}
    wanted = ["ppt"] + (["report"] if st["report"] and review.get("want_report") else [])
    fields = {"auto": {"pending": [w for w in wanted if not outputs.get(w)], "by": by, "at": iso()}}
    for what in wanted:  # a retry clears earlier failures
        if ((review.get("jobs") or {}).get(what) or {}).get("status") == "failed":
            fields[f"jobs.{what}"] = None
    await set_review(team_id, key, fields)
    if st["project"] and not outputs.get("zip"):
        if ((review.get("jobs") or {}).get("project") or {}).get("status") == "running":
            return
        is_new, copied = await project_mode(team)
        try:
            await start_project_run(team_id, key, default_instruction(team, key, is_new, copied), by)
        except HTTPException as e:
            await set_review(team_id, key, {"jobs.project": {"status": "failed", "at": iso(), "by": by, "error": str(e.detail)[:400]}})
        except Exception as e:  # noqa: BLE001
            log.exception("starting the project for %s/%s failed", team_id, key)
            await set_review(team_id, key, {"jobs.project": {"status": "failed", "at": iso(), "by": by,
                                                              "error": f"{type(e).__name__}: {e}"[:400]}})
        return
    await start_pending(team_id, key)


async def start_pending(team_id: str, key: str) -> None:
    """Start the presentation / report jobs an approval asked for that are not made yet."""
    team = await get_team(team_id)
    review = team["reviews"][key]
    auto = review.get("auto") or {}
    for what in auto.get("pending") or []:
        if (review.get("outputs") or {}).get(what) or job_running(team_id, key, what):
            continue
        try:
            await start_job(team_id, key, what, "", auto.get("by") or "")
        except HTTPException as e:
            await set_review(team_id, key, {f"jobs.{what}": {"status": "failed", "at": iso(), "error": str(e.detail)[:400]}})


async def delete_team_project(team: dict) -> None:
    """Remove the team's own builder project (a copy made for this team; catalogue projects are never touched)."""
    from ..agent.runner import manager

    db = get_db()
    pid = team.get("builder_project_id")
    project = await db.projects.find_one({"_id": pid}, {"team_id": 1}) if pid else None
    if not project or project.get("team_id") != team["_id"]:
        return
    await manager.cancel_project(pid)
    run_ids = [r["_id"] async for r in db.runs.find({"project_id": pid}, {"_id": 1})]
    await db.run_events.delete_many({"run_id": {"$in": run_ids}})
    for coll in ("files", "messages", "runs", "versions", "attachments"):
        await db[coll].delete_many({"project_id": pid})
    await db.projects.delete_one({"_id": pid})
