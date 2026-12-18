"""The four reviews and what each one produces.

The last stage (key "third", kept for stored data) is "Modifications": after the Second Review the team
can ask for changes (new or removed features and a note) any number of times. Each request is counted;
the counsellor first accepts it (only then can the project be rebuilt), then releases the updated files.
After a release the team can start another request; the released round moves to the team's
modification history (team.modifications.history)."""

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
        "key": "third", "label": "Modifications",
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
        # Modifications only: the request being worked on.
        "request_no": None,          # which request this is (1, 2, ...)
        "request_status": None,      # pending -> accepted (project may be rebuilt); returned when sent back
        "request_added": [],         # features the request adds / removes, at the time it was sent
        "request_removed": [],
        "accepted_at": None,
        "accepted_by": None,
    }


def stage_index(key: str) -> int:
    return STAGE_KEYS.index(key)


MOD_KEY = "third"   # the Modifications stage


def modification_count(team: dict) -> int:
    """How many modification requests the team has sent (teams from before the counter count their one request)."""
    stored = int((team.get("modifications") or {}).get("count") or 0)
    if not stored and ((team.get("reviews") or {}).get(MOD_KEY) or {}).get("status") in ("submitted", "returned", "approved"):
        return 1
    return stored


def feature_baseline(team: dict) -> list[str]:
    """The feature list the team's project had before the current modification request: the last
    released modification, else the Second Review build."""
    for h in reversed((team.get("modifications") or {}).get("history") or []):
        if h.get("features_snapshot") is not None:
            return h["features_snapshot"]
    return ((team.get("reviews") or {}).get("second") or {}).get("features_snapshot") or []
