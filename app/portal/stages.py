"""The four reviews and what each one produces."""

STAGES = [
    {
        "key": "zeroth", "label": "Zeroth Review",
        "report": False, "project": False, "features": False,
        "outline": (
            "Title slide; Abstract; Introduction and problem statement; Objectives; Literature survey "
            "(a table: author and year, title, method, limitation - use the team's base papers when provided); "
            "Existing system and its drawbacks; Proposed system and its advantages; Planned modules (one line each); "
            "Hardware and software requirements (table); Work plan / timeline (table); References; Thank you."
        ),
    },
    {
        "key": "first", "label": "First Review",
        "report": True, "project": False, "features": False,
        "outline": (
            "Title slide; Abstract; Problem statement; Objectives; Literature survey (table); Existing vs proposed "
            "system; System architecture (diagram); Module description; Data flow / use case description; "
            "Technology stack; Progress so far and plan for the next review; References; Thank you."
        ),
    },
    {
        "key": "second", "label": "Second Review",
        "report": True, "project": True, "features": True,
        "outline": (
            "Title slide; Abstract; Problem and objectives (recap); System architecture (diagram); Modules and the "
            "features implemented (from the feature list); Database design (table of main collections/tables); "
            "Implementation details and key algorithms; Output screens described in words; Testing done so far; "
            "Remaining work; References; Thank you."
        ),
    },
    {
        "key": "third", "label": "Third Review",
        "report": True, "project": True, "features": True,
        "outline": (
            "Title slide; Abstract; Objectives; System architecture (diagram); Complete module list; Implementation "
            "highlights; Testing (table of test cases: id, description, expected, result); Results and discussion; "
            "Conclusion; Future enhancements; References; Thank you."
        ),
    },
]

STAGE_KEYS = [s["key"] for s in STAGES]
BY_KEY = {s["key"]: s for s in STAGES}

# Review status: open -> submitted -> approved; "returned" sends it back to the team with a note.
EDITABLE = ("open", "returned")


def empty_review() -> dict:
    return {
        "status": "open",
        "template": None,          # college PPT template (.pptx)
        "report_template": None,   # optional Word template (.docx) for the report
        "want_report": False,
        "student_note": "",
        "submitted_at": None,
        "outputs": {},             # ppt / report / zip, released to the team only after approval
        "jobs": {},                # generation status per output: {status, error, at}
        "features_snapshot": None,
        "project_version": None,
        "counsellor_note": "",
        "approved_at": None,
        "approved_by": None,
    }


def stage_index(key: str) -> int:
    return STAGE_KEYS.index(key)
