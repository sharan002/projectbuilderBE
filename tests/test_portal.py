"""Offline tests for the student portal: PPT and report building, sessions, stages, feature deltas.

Needs python-pptx and python-docx (see requirements.txt). No Claude, MongoDB or S3.
Run from the backend folder:  python tests/test_portal.py
"""

import io
import os
import struct
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.portal import pptgen, reportgen  # noqa: E402
from app.portal.service import default_instruction, feature_delta  # noqa: E402
from app.portal.stages import STAGE_KEYS, empty_review  # noqa: E402


def png(w=40, h=20, rgb=(200, 30, 30)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def college_template() -> bytes:
    """A typical college template: logo + college name on every slide, fields on the title slide."""
    from pptx import Presentation
    from pptx.util import Inches, Pt

    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
    blank = prs.slide_layouts[6]
    for i in range(2):
        s = prs.slides.add_slide(blank)
        s.shapes.add_picture(io.BytesIO(png()), Inches(0.3), Inches(0.2), Inches(1.2), Inches(0.8))
        hdr = s.shapes.add_textbox(Inches(1.7), Inches(0.25), Inches(10), Inches(0.7))
        hdr.text_frame.text = "ABC COLLEGE OF ENGINEERING"
        hdr.text_frame.paragraphs[0].runs[0].font.size = Pt(24)
        if i == 0:
            t = s.shapes.add_textbox(Inches(1), Inches(2.5), Inches(11), Inches(1))
            t.text_frame.text = "PROJECT TITLE"
            t.text_frame.paragraphs[0].runs[0].font.size = Pt(36)
            m = s.shapes.add_textbox(Inches(1), Inches(4), Inches(6), Inches(2))
            m.text_frame.text = "Team members:\nName (Roll no)"
            g = s.shapes.add_textbox(Inches(8), Inches(4), Inches(4), Inches(2))
            g.text_frame.text = "Guide: Name"
        else:
            t = s.shapes.add_textbox(Inches(0.5), Inches(1.2), Inches(12), Inches(0.8))
            t.text_frame.text = "Slide heading"
            b = s.shapes.add_textbox(Inches(0.5), Inches(2.1), Inches(12), Inches(4.6))
            b.text_frame.text = "Content goes here"
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()


def ids(info, slide, text):
    return next(s["shape_id"] for s in info["slides"][slide]["shapes"] if s["text"].startswith(text))


def test_describe_and_build_deck():
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    data = college_template()
    info = pptgen.describe_template(data)
    assert info["slide_count"] == 2
    kinds = {s["kind"] for s in info["slides"][0]["shapes"]}
    assert "picture" in kinds and "text box" in kinds

    plan = {
        "title_slide": {"source_slide": 0, "remove_shape_ids": [],
                        "fills": [{"shape_id": ids(info, 0, "PROJECT TITLE"), "text": "Smart Library System"},
                                  {"shape_id": ids(info, 0, "Team members"), "text": "Team members:\nAsha (21CS001)\nRavi (21CS002)"},
                                  {"shape_id": ids(info, 0, "Guide"), "text": "Guide: Dr. K. Mala"}],
                        "title": "Smart Library System", "subtitle_lines": []},
        "content_layout": {"source_slide": 1, "title_shape_id": ids(info, 1, "Slide heading"),
                           "body_shape_id": ids(info, 1, "Content goes here"), "remove_shape_ids": []},
        "slides": [
            {"title": "Abstract", "kind": "bullets", "bullets": [{"text": "Libraries need faster lending.", "level": 0},
                                                                 {"text": "Fines are computed by hand.", "level": 1}],
             "columns": [], "rows": [], "nodes": [], "notes": "Explain the problem."},
            {"title": "Literature Survey", "kind": "table", "bullets": [], "columns": ["Author", "Title", "Limitation"],
             "rows": [["Smith 2019", "RFID libraries", "Costly tags"]], "nodes": [], "notes": ""},
            {"title": "Architecture", "kind": "diagram", "bullets": [], "columns": [], "rows": [],
             "nodes": ["Browser", "React UI", "FastAPI", "MongoDB"], "notes": ""},
            {"title": "Thank You", "kind": "bullets", "bullets": [], "columns": [], "rows": [], "nodes": [], "notes": ""},
        ],
    }
    out = pptgen.build_deck(data, plan)
    prs = Presentation(io.BytesIO(out))
    slides = list(prs.slides)
    assert len(slides) == 5, len(slides)  # title + 4, the two sample slides removed
    for s in slides:  # letterhead copied onto every slide
        assert any(sh.shape_type == MSO_SHAPE_TYPE.PICTURE for sh in s.shapes)
        assert any(sh.has_text_frame and sh.text_frame.text == "ABC COLLEGE OF ENGINEERING" for sh in s.shapes)
    texts = lambda s: " | ".join(sh.text_frame.text for sh in s.shapes if sh.has_text_frame)  # noqa: E731
    assert "Smart Library System" in texts(slides[0]) and "Ravi (21CS002)" in texts(slides[0])
    assert "PROJECT TITLE" not in texts(slides[0])
    assert "Abstract" in texts(slides[1]) and "Fines are computed by hand." in texts(slides[1])
    assert "Content goes here" not in texts(slides[1])
    assert slides[1].notes_slide.notes_text_frame.text == "Explain the problem."
    assert any(sh.has_table for sh in slides[2].shapes)
    assert sum(1 for sh in slides[3].shapes if sh.shape_type == MSO_SHAPE_TYPE.AUTO_SHAPE) == 4
    assert "Content goes here" not in texts(slides[4])
    # images must survive a save/re-open round trip
    pic = next(sh for sh in slides[4].shapes if sh.shape_type == MSO_SHAPE_TYPE.PICTURE)
    assert pic.image.blob.startswith(b"\x89PNG")


def test_build_deck_without_template_or_fields():
    from pptx import Presentation

    plan = {"title_slide": {"source_slide": -1, "fills": [], "remove_shape_ids": [], "title": "Crop Yield Prediction",
                            "subtitle_lines": ["Zeroth Review", "Asha (21CS001)"]},
            "content_layout": {"source_slide": -1, "title_shape_id": -1, "body_shape_id": -1, "remove_shape_ids": []},
            "slides": [{"title": "Objectives", "kind": "bullets", "bullets": [{"text": "Predict yield", "level": 0}],
                        "columns": [], "rows": [], "nodes": [], "notes": ""}]}
    prs = Presentation(io.BytesIO(pptgen.build_deck(None, plan)))
    assert len(prs.slides) == 2
    all_text = " ".join(sh.text_frame.text for s in prs.slides for sh in s.shapes if sh.has_text_frame)
    assert "Crop Yield Prediction" in all_text and "Predict yield" in all_text

    # a one-slide letterhead with no usable fields: text boxes are added in the free area
    data = college_template()
    info = pptgen.describe_template(data)
    plan["title_slide"]["source_slide"] = 1
    plan["title_slide"]["remove_shape_ids"] = [ids(info, 1, "Slide heading"), ids(info, 1, "Content goes here")]
    plan["content_layout"] = {"source_slide": 1, "title_shape_id": -1, "body_shape_id": -1,
                              "remove_shape_ids": plan["title_slide"]["remove_shape_ids"]}
    prs = Presentation(io.BytesIO(pptgen.build_deck(data, plan)))
    first = " ".join(sh.text_frame.text for sh in prs.slides[0].shapes if sh.has_text_frame)
    assert "Crop Yield Prediction" in first and "Slide heading" not in first


def test_fit_size_shrinks_long_text():
    short = pptgen.fit_size([(0, "Short")], 9144000, 3000000)
    long = pptgen.fit_size([(0, "word " * 60)] * 6, 9144000, 3000000)
    assert short == 24 and long < short


def docx_template() -> bytes:
    from docx import Document

    doc = Document()
    doc.sections[0].header.paragraphs[0].text = "ABC COLLEGE OF ENGINEERING - Letterhead"
    doc.add_paragraph("PROJECT TITLE")
    doc.add_paragraph("Submitted by NAME (ROLL)")
    doc.add_paragraph("Sample chapter text to be replaced")
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def test_build_report_in_template():
    from docx import Document

    data = docx_template()
    info = reportgen.describe_docx(data)
    assert info["header_text"] and info["blocks"][0]["text"] == "PROJECT TITLE"
    plan = {"keep_blocks": 2, "fills": [{"index": 0, "text": "SMART LIBRARY SYSTEM"},
                                        {"index": 1, "text": "Submitted by Asha (21CS001)"}],
            "blocks": [{"type": "heading1", "text": "Abstract", "columns": [], "rows": []},
                       {"type": "paragraph", "text": "This project automates lending.", "columns": [], "rows": []},
                       {"type": "bullet", "text": "Fine calculation", "columns": [], "rows": []},
                       {"type": "table", "text": "Table 2.1 Survey", "columns": ["Author", "Year"], "rows": [["Smith", "2019"]]}]}
    doc = Document(io.BytesIO(reportgen.build_report(data, plan, {})))
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "SMART LIBRARY SYSTEM" in text and "Asha (21CS001)" in text and "This project automates lending." in text
    assert "Sample chapter text" not in text and "PROJECT TITLE" not in text
    assert doc.sections[0].header.paragraphs[0].text.startswith("ABC COLLEGE")
    assert len(doc.tables) == 1


def test_build_report_without_template():
    from docx import Document

    plan = {"keep_blocks": 0, "fills": [], "blocks": [{"type": "heading1", "text": "1. Introduction", "columns": [], "rows": []}]}
    cover = {"title": "Crop Yield", "review": "First Review Report", "members": ["Asha (21CS001)"], "guide": "Dr. Mala",
             "college": "ABC College", "department": "CSE", "year": "2026"}
    doc = Document(io.BytesIO(reportgen.build_report(None, plan, cover)))
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "CROP YIELD" in text and "Dr. Mala" in text and "1. Introduction" in text


def test_sessions_and_passwords():
    import asyncio

    from app import auth

    auth._secret = b"test-secret"
    token = auth.sign({"role": "student", "sub": "t1", "exp": 4102444800})
    assert auth.verify(token)["sub"] == "t1"
    assert auth.verify(token[:-2] + "xx") is None
    assert auth.verify(auth.sign({"role": "student", "sub": "t1", "exp": 1})) is None
    h = auth.hash_password("correct horse")
    assert auth.check_password("correct horse", h) and not auth.check_password("wrong", h)
    asyncio.run(asyncio.sleep(0))


def test_feature_delta_and_instructions():
    team = {"title": "Library", "description": "A library system for colleges",
            "reviews": {k: empty_review() for k in STAGE_KEYS},
            "features": [{"id": "c0", "text": "Login", "own": False, "removed": False},
                         {"id": "c1", "text": "Fines", "own": False, "removed": True},
                         {"id": "u1", "text": "QR issue", "own": True, "removed": False}]}
    added, removed = feature_delta(team, "second")
    assert added == ["Login", "QR issue"] and removed == ["Fines"]
    text = default_instruction(team, "second", is_new_build=False, copied=True)
    assert "QR issue (added by the team)" in text and "Fines" in text and '"Library"' in text
    team["reviews"]["second"]["features_snapshot"] = ["Login", "QR issue"]
    team["features"].append({"id": "u2", "text": "Email alerts", "own": True, "removed": False})
    added, removed = feature_delta(team, "third")
    assert added == ["Email alerts"] and removed == []
    assert "Email alerts" in default_instruction(team, "third", is_new_build=False, copied=True)

    # Modifications: after a released round, the next request is compared with that round's features.
    from app.portal.stages import modification_count
    team["reviews"]["third"].update({"status": "approved", "student_note": "Add alerts"})
    assert modification_count(team) == 1  # a team from before the counter counts its one request
    team["modifications"] = {"count": 1, "history": [{"n": 1, "features_snapshot": ["Login", "QR issue", "Email alerts"]}]}
    team["reviews"]["third"] = {**empty_review(), "student_note": "Dark mode please", "request_no": 2}
    added, removed = feature_delta(team, "third")
    assert added == [] and removed == []
    text = default_instruction(team, "third", is_new_build=False, copied=True)
    assert "Modification request #2" in text and "Dark mode please" in text


def test_full_report_builder():
    import io
    from docx import Document
    from app.portal import figures, reportgen
    from app.portal.report import clean_sections, word_targets

    para = "The proposed system records attendance and stores it for analysis by the department. " * 10
    sections = clean_sections({"sections": [
        {"heading": "Overview", "blocks": [
            {"type": "paragraph", "text": para}, {"type": "bullet", "text": "Role-based login"},
            {"type": "subheading", "text": "Scope"},
            {"type": "table", "text": "Requirements", "columns": ["Item", "Detail"], "rows": [["RAM", "8 GB"]]},
            {"type": "table", "text": "Broken", "columns": ["Only one"], "rows": [["x"]]},  # dropped: one column
            {"type": "figure", "text": "Architecture", "figure_kind": "layers", "nodes": [],
             "groups": [{"name": "UI", "items": ["React"]}, {"name": "API", "items": ["FastAPI"]}]},
            {"type": "figure", "text": "Flow", "figure_kind": "flow", "nodes": ["A", "B", "C", "D", "E"], "groups": []}]}]})
    assert [b["type"] for b in sections[0]["blocks"]] == ["paragraph", "bullet", "subheading", "table", "figure", "figure"]
    plan = {"keep_blocks": 0, "fills": [], "kept_pages": [], "abstract": para, "keywords": ["attendance"],
            "acknowledgement": para, "abbreviations": [{"abbr": "API", "full": "Application Programming Interface"}],
            "references": ["A. Rao, \"Attendance systems,\" IEEE Access, 2021."],
            "chapters": [{"title": "Introduction", "sections": sections}, {"title": "Design", "sections": sections}],
            "appendix": [{"path": "app/main.py", "code": "print('hi')\nprint('bye')"}]}
    items = reportgen.body_items(plan)
    assert items[0] == ("h1", "1. INTRODUCTION") and ("h2", "2.1 Overview") in items and ("h3", "1.1.1 Scope") in items
    assert any(i[0] == "table" and i[1] == "Table 2.1: Requirements" for i in items)
    assert any(i[0] == "figure" and i[1] == "Figure 1.2: Flow" for i in items)
    assert reportgen.estimate_pages(plan) >= 10
    for b in (s for s in sections[0]["blocks"] if s["type"] == "figure"):
        assert abs(len(figures.render(b)) > 1000)
    cover = {"title": "Smart Attendance", "review": "Final Project Report", "members": ["Asha (1)"], "guide": "Dr. Rao",
             "degree": "B.E.", "department": "CSE", "college": "ABC College", "year": "2026", "academic_year": "2026-27"}
    data = reportgen.build_full_report(None, plan, cover, {"author": "Asha", "title": "Smart Attendance"})
    doc = Document(io.BytesIO(data))
    text = "\n".join(p.text for p in doc.paragraphs)
    for needed in ("BONAFIDE CERTIFICATE", "DECLARATION", "ACKNOWLEDGEMENT", "ABSTRACT", "TABLE OF CONTENTS",
                   "LIST OF TABLES", "LIST OF FIGURES", "LIST OF ABBREVIATIONS", "1. INTRODUCTION", "REFERENCES",
                   "APPENDIX A: SAMPLE CODE", "Table 1.1: Requirements", "Figure 2.2: Flow"):
        assert needed in text, needed
    xml = doc.element.xml
    assert 'TOC \\o "1-3"' in xml and 'Table Caption,1' in xml and 'Figure Caption,1' in xml
    assert len(doc.sections) == 2 and len(doc.inline_shapes) == 4
    assert doc.core_properties.author == "Asha" and "python" not in (doc.core_properties.comments or "")
    assert word_targets([{"title": "Introduction", "sections": [1] * 5}, {"title": "Conclusion", "sections": [1] * 5}], 4000)[0] > 2000


def test_previews_of_review_files():
    from app.portal import preview
    from app.services.zipper import build_zip

    plan = {"title_slide": {"source_slide": -1, "fills": [], "remove_shape_ids": [], "title": "Crop Yield Prediction",
                            "subtitle_lines": ["Zeroth Review"]},
            "content_layout": {"source_slide": -1, "title_shape_id": -1, "body_shape_id": -1, "remove_shape_ids": []},
            "slides": [{"title": "Objectives", "kind": "bullets", "bullets": [{"text": "Predict yield", "level": 0}],
                        "columns": [], "rows": [], "nodes": [], "notes": "Say this slowly"},
                       {"title": "Survey", "kind": "table", "bullets": [], "columns": ["Author", "Method"],
                        "rows": [["Rao 2021", "CNN"]], "nodes": [], "notes": ""}]}
    deck = preview.preview("deck.pptx", pptgen.build_deck(None, plan))
    assert deck["kind"] == "ppt" and deck["slide_count"] == 3
    assert [s["title"] for s in deck["slides"]][1:] == ["Objectives", "Survey"]
    assert "Predict yield" in deck["slides"][1]["lines"] and deck["slides"][1]["notes"] == "Say this slowly"
    assert deck["slides"][2]["tables"][0][1] == ["Rao 2021", "CNN"]

    rplan = {"keep_blocks": 0, "fills": [], "blocks": [
        {"type": "heading1", "text": "1. Introduction", "columns": [], "rows": []},
        {"type": "paragraph", "text": "Farmers need yield estimates.", "columns": [], "rows": []}]}
    cover = {"title": "Crop Yield", "review": "First Review Report", "members": ["Asha (21CS001)"], "guide": "Dr. Mala",
             "college": "ABC College", "department": "CSE", "year": "2026"}
    rep = preview.preview("r.docx", reportgen.build_report(None, rplan, cover))
    heads = [b["text"] for b in rep["blocks"] if b["type"] == "heading"]
    assert rep["kind"] == "report" and "1. Introduction" in heads and rep["words"] > 5

    z = preview.preview("p.zip", build_zip({"README.md": "# Crop app\nRun docker compose up", "app/main.py": "x = 1\n"}, "crop"))
    assert z["kind"] == "zip" and z["file_count"] == 2 and {f["path"] for f in z["files"]} == {"README.md", "app/main.py"}
    assert z["readme"].startswith("# Crop app")
    assert preview.preview("paper.pdf", b"%PDF")["kind"] == "none"


def _request(headers: dict):
    from starlette.requests import Request

    return Request({"type": "http", "method": "GET", "path": "/", "query_string": b"",
                    "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]})


def test_crm_identity_downloads_and_sso():
    import base64
    import hashlib
    import hmac
    import json
    import time

    from app import auth
    from app.config import get_settings

    s = get_settings()
    old = (s.crm_integration_secret, s.counsellor_password_login, s.counsellor_downloads, s.crm_api_url)
    try:
        s.crm_integration_secret, s.counsellor_password_login, s.counsellor_downloads = "shared-secret", "auto", False
        s.crm_api_url = ""
        assert s.crm_enabled() and not s.password_login_enabled() and not s.student_gate_enabled()
        s.crm_api_url = "http://crm:4000"
        assert s.student_gate_enabled()

        # the CRM acting for a counsellor: no downloads; for an admin: downloads
        who = auth.integration_identity(_request({"X-Integration-Key": "shared-secret", "X-Crm-User": "priya",
                                                  "X-Crm-Name": "Priya%20S", "X-Crm-Role": "user"}))
        assert who["sub"] == "crm:priya" and who["name"] == "Priya S" and not auth.can_download(who)
        admin = auth.integration_identity(_request({"X-Integration-Key": "shared-secret", "X-Crm-Role": "admin"}))
        assert auth.can_download(admin)
        assert auth.integration_identity(_request({"X-Integration-Key": "wrong", "X-Crm-Role": "admin"})) is None
        assert auth.integration_identity(_request({})) is None
        # password-login counsellors are restricted too, unless COUNSELLOR_DOWNLOADS=true
        assert not auth.can_download({"role": "counsellor", "sub": "old"})
        s.counsellor_downloads = True
        assert auth.can_download({"role": "counsellor", "sub": "old"})

        # an SSO token as the CRM (Node) mints it
        def node_token(payload, secret="shared-secret"):
            body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
            mac = base64.urlsafe_b64encode(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()).decode().rstrip("=")
            return f"{body}.{mac}"

        good = {"u": "admin1", "n": "Admin", "r": "admin", "nonce": "n1", "exp": int(time.time()) + 60}
        assert auth.verify_crm_token(node_token(good))["u"] == "admin1"
        assert auth.verify_crm_token(node_token(good, "other")) is None
        assert auth.verify_crm_token(node_token({**good, "exp": 1})) is None
        assert auth.verify_crm_token(node_token({**good, "nonce": ""})) is None
    finally:
        s.crm_integration_secret, s.counsellor_password_login, s.counsellor_downloads, s.crm_api_url = old
    assert s.password_login_enabled() == (not s.crm_enabled())



def test_suggestion_cleanup():
    from app.portal import suggest

    raw = {"ideas": [
        {"title": "  Smart   Parking Finder ", "intro": "Finds free parking spots using camera feeds and a mobile app."},
        {"title": "smart parking finder", "intro": "Duplicate title in another case, dropped."},
        {"title": "Old Idea", "intro": "Shown before, so it is dropped from the list."},
        {"title": "X", "intro": "Title too short."},
        "not a dict",
    ]}
    ideas = suggest.clean_ideas(raw, ["Old idea"])
    assert ideas == [{"title": "Smart Parking Finder", "intro": "Finds free parking spots using camera feeds and a mobile app.",
                      "domain": "General"}]
    assert len(suggest.clean_ideas({"ideas": [{"title": "t" * 500, "intro": "long enough intro"}]}, [])[0]["title"]) == 200
    # the domain Claude gives is kept, unless the students typed one
    one = {"ideas": [{"title": "Crop Disease Detector", "intro": "Detects leaf diseases from photos.", "domain": " IoT "}]}
    assert suggest.clean_ideas(one, [])[0]["domain"] == "IoT"
    assert suggest.clean_ideas(one, [], "Agriculture")[0]["domain"] == "Agriculture"

    # project ideas need a domain, a department or a description; the prompt carries only what was given
    from fastapi import HTTPException
    for bad in ({}, {"domain": "x"}, {"description": "too short"}, {"degree": "B.E.", "interests": "apps"}):
        try:
            suggest.idea_brief(**bad)
            raise AssertionError(f"accepted {bad}")
        except HTTPException as e:
            assert e.status_code == 422
    brief = suggest.idea_brief(degree="B.E.", department="  Civil   Engineering ")
    prompt = suggest.idea_prompt(brief, ["Old idea"])
    assert "<department>Civil Engineering</department>" in prompt and "<degree>B.E.</degree>" in prompt
    assert "<domain>" not in prompt and "- Old idea" in prompt
    assert suggest.idea_brief(description="An app that reminds farmers when to water crops")["idea"]
    assert suggest.idea_brief(domain="Healthcare")["domain"] == "Healthcare"
    # 15 ideas per browser every 4 hours, shown 5 at a time
    assert (suggest.IDEA_BATCH, suggest.IDEA_LIMIT, suggest.IDEA_WINDOW.total_seconds()) == (5, 15, 4 * 3600)
    assert suggest.ASK_COUNT >= suggest.IDEA_BATCH

    # an own project needs only a title and description; domain and tech stack are optional
    from app.portal.common import OwnProject
    own = OwnProject(title="Crop Water Planner", description="Plans irrigation from weather data.")
    assert (own.domain, own.tech_stack) == ("", "")
    assert OwnProject(title="abc", description="0123456789", tech_stack="FastAPI, React").tech_stack == "FastAPI, React"

    feats = suggest.clean_features({"features": ["Export reports as PDF.", "User sign-in", "user  SIGN-in", "ok", "- Admin dashboard"]},
                                   ["User sign-in"])
    assert feats == ["Export reports as PDF", "Admin dashboard"]

    a = {"domain": "IoT", "title": "T", "description": "D", "tech_stack": ""}
    assert suggest.feature_key(a) == suggest.feature_key(dict(a))
    assert suggest.feature_key(a) != suggest.feature_key({**a, "title": "Other"})

    lim = suggest.RateLimiter(2, 60)
    assert lim.allow("x") and lim.allow("x") and not lim.allow("x") and lim.allow("y")


def test_project_assistant_context_and_tools():
    """The assistant sees only released files: decks, reports and the project ZIP of approved rounds."""
    import asyncio
    from datetime import datetime

    from pptx import Presentation
    from docx import Document

    from app.portal import assistant
    from app.services.zipper import build_zip

    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[1])
    s.shapes.title.text = "System Architecture"
    s.placeholders[1].text = "React frontend talks to a FastAPI backend"
    buf = io.BytesIO(); prs.save(buf); deck = buf.getvalue()
    doc = Document(); doc.add_heading("1. Introduction", 1); doc.add_paragraph("Attendance is marked by face recognition.")
    buf = io.BytesIO(); doc.save(buf); report = buf.getvalue()
    project = build_zip({"README.md": "# Smart Attendance\nRun docker compose up", "backend/app.py": "def mark_attendance(student):\n    return True\n"}, "smart")
    blobs = {"k/deck": deck, "k/report": report, "k/zip": project, "k/secret_deck": deck}

    class FakeStorage:
        async def get(self, key):
            return blobs[key]

    assistant.get_storage = lambda: FakeStorage()
    ref = lambda key, name: {"key": key, "name": name, "size": 1}
    reviews = {k: empty_review() for k in STAGE_KEYS}
    reviews["zeroth"].update(status="approved", approved_at=datetime(2026, 12, 1), outputs={"ppt": ref("k/deck", "z.pptx")})
    reviews["second"].update(status="approved", outputs={"report": ref("k/report", "r.docx"), "zip": ref("k/zip", "p.zip")})
    reviews["first"].update(status="submitted", outputs={"ppt": ref("k/secret_deck", "f.pptx")})  # not released yet
    team = {"_id": "t1", "title": "Smart Attendance", "members": [{"name": "Priya", "roll": "21CS01"}], "reviews": reviews,
            "features": [{"id": "c0", "text": "Face recognition sign-in", "own": False, "removed": False}]}

    assert [r["label"] for r in assistant.released(team)] == ["Zeroth Review", "Second Review"]
    context, files = asyncio.run(assistant.build_context(team))
    assert "System Architecture" in context and "face recognition" in context and "backend/app.py" in context
    assert "Face recognition sign-in" in context and "First Review: submitted" in context
    assert "k/secret_deck" not in str(assistant._text_cache.keys())   # the unapproved deck was never read

    out, err = assistant.run_tool("read_project_file", {"path": "./backend/app.py"}, files)
    assert not err and "mark_attendance" in out
    out, err = assistant.run_tool("search_project", {"query": "MARK_ATT"}, files)
    assert not err and out.startswith("backend/app.py:1:")
    assert assistant.run_tool("read_project_file", {"path": "missing.py"}, files)[1]

    # nothing released: no files, and the context says the code isn't available yet
    bare = {**team, "reviews": {k: empty_review() for k in STAGE_KEYS}}
    context, files = asyncio.run(assistant.build_context(bare))
    assert files == {} and "has not been released" in context

    hist = assistant._history(assistant.AssistantRequest(messages=[
        {"role": "assistant", "content": "Hi!"}, {"role": "user", "content": "What is my project?"}]))
    assert hist == [{"role": "user", "content": "What is my project?"}]


def test_counsellor_notification_payload():
    """Submitting a review tells the CRM in the background; nothing is sent without the integration."""
    import asyncio

    from app import crm

    sent = []

    async def fake_post(payload):
        sent.append(payload)

    crm._post_notify = fake_post
    team = {"crm_lead_id": "L1", "phone": "9876543210", "title": "T", "members": [{"name": "Priya"}]}

    class On:
        crm_api_url = "http://crm"
        def crm_enabled(self):
            return True

    class Off(On):
        def crm_enabled(self):
            return False

    async def go(settings, t):
        crm.get_settings = lambda: settings
        crm.notify_counsellor(t, "review_submitted", review="First Review", note="")
        await asyncio.sleep(0)

    asyncio.run(go(Off(), team))
    asyncio.run(go(On(), {**team, "crm_lead_id": None}))   # not linked to a lead or counsellor
    assert sent == []
    asyncio.run(go(On(), team))
    assert sent and sent[0]["event"] == "review_submitted" and sent[0]["lead_id"] == "L1" and sent[0]["student"] == "Priya"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
