"""Offline tests for the harness pieces that don't need Claude or MongoDB.

Run from the backend folder:  python -m pytest -q   (or: python tests/test_core.py)
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.agent.project_index import project_map  # noqa: E402
from app.agent.prompts import build_initial_message  # noqa: E402
from app.agent.tools import execute_tool  # noqa: E402
from app.agent.validator import validate  # noqa: E402
from app.agent.workspace import Workspace, WorkspaceError, normalize_path  # noqa: E402
from app.services.zipper import build_zip, read_zip  # noqa: E402

README = "# Demo\n\nRun with `docker compose up --build`.\n" + ("Lorem ipsum dolor sit amet. " * 40)

GOOD = {
    "README.md": README,
    "docker-compose.yml": """services:
  mongo:
    image: mongo:7
    volumes: [mongo_data:/data/db]
  backend:
    build: ./backend
    environment:
      MONGO_URL: mongodb://mongo:27017
    depends_on: [mongo]
  frontend:
    build:
      context: ./frontend
    ports: ["3000:80"]
    depends_on: [backend]
volumes:
  mongo_data:
""",
    "backend/Dockerfile": "FROM python:3.12-slim\nWORKDIR /app\nCOPY requirements.txt .\nRUN pip install -r requirements.txt\nCOPY app ./app\nCMD [\"uvicorn\", \"app.main:app\"]\n",
    "backend/requirements.txt": "fastapi==0.115.0\n",
    "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
    "frontend/Dockerfile": "FROM node:20-alpine AS build\nWORKDIR /app\nCOPY package*.json ./\nRUN npm install\nCOPY . .\nRUN npm run build\n\nFROM nginx:1.27-alpine\nCOPY --from=build /app/dist /usr/share/nginx/html\n",
    "frontend/package.json": '{"name":"web","scripts":{"build":"vite build"},"dependencies":{"react":"18.3.1","react-dom":"18.3.1"},"devDependencies":{"vite":"5.4.0"}}',
    "frontend/src/main.jsx": "import React from 'react'\nimport { createRoot } from 'react-dom/client'\nimport App from './App'\nimport './index.css'\n",
    "frontend/src/App.jsx": "export default function App() { return null }\n",
    "frontend/src/index.css": "body{}\n",
}


def test_good_project_passes():
    r = validate(GOOD)
    assert r.ok, r.render()


def test_common_mistakes_are_caught():
    bad = dict(GOOD)
    bad["frontend/Dockerfile"] = GOOD["frontend/Dockerfile"].replace("npm install", "npm ci")
    bad["frontend/src/main.jsx"] += "import axios from 'axios'\nimport Nav from './components/Nav'\n"
    bad["backend/app/main.py"] = "def broken(:\n"
    bad["backend/Dockerfile"] = GOOD["backend/Dockerfile"].replace("COPY app ./app", "COPY src ./src")
    del bad["README.md"]
    text = validate(bad).render()
    for needle in ("npm ci", "axios", "./components/Nav", "syntax error", "COPY src", "README.md is missing"):
        assert needle in text, (needle, text)


def test_missing_compose_and_env_file():
    files = {k: v for k, v in GOOD.items() if k != "docker-compose.yml"}
    assert "No docker-compose.yml" in validate(files).render()
    files = dict(GOOD)
    files["docker-compose.yml"] = GOOD["docker-compose.yml"].replace("    depends_on: [mongo]", "    env_file: .env\n    depends_on: [mongo]")
    assert "env_file" in validate(files).render()


def test_path_safety():
    assert normalize_path("./backend\\app/main.py") == "backend/app/main.py"
    for bad in ("../x", "/etc/passwd", "C:/x", "a/../../b", "frontend/node_modules/x.js", ""):
        try:
            normalize_path(bad)
        except WorkspaceError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def test_tools_and_zip_roundtrip():
    async def scenario():
        written = {}

        async def on_write(p, c):
            written[p] = c

        ws = Workspace({}, on_write=on_write)

        async def checker(final):
            r = validate(ws.files)
            return r.ok, r.render()

        out = await execute_tool("write_file", {"path": "a/b.txt", "content": "hello\r\nworld"}, ws, checker)
        assert not out.is_error and written["a/b.txt"] == "hello\nworld"
        out = await execute_tool("edit_file", {"path": "a/b.txt", "edits": [{"old_text": "world", "new_text": "there"}]}, ws, checker)
        assert not out.is_error and ws.files["a/b.txt"] == "hello\nthere"
        out = await execute_tool("write_file", {"path": "a/b.txt"}, ws, checker)  # missing content
        assert out.is_error and "INVALID_INPUT" in out.content
        out = await execute_tool("write_file", {"path": "../evil", "content": "x"}, ws, checker)
        assert out.is_error
        cov = [{"requirement": "API", "files": ["backend/app/main.py"]}]
        out = await execute_tool("finish", {"summary": "done", "coverage": cov, "notes": "n"}, ws, checker)
        assert out.is_error and "rejected" in out.content  # no README/compose yet
        for p, c in GOOD.items():
            await ws.write(p, c)
        out = await execute_tool("finish", {"summary": "done", "coverage": [], "notes": "n"}, ws, checker)
        assert out.is_error and "coverage is empty" in out.content
        bad = [{"requirement": "Login", "files": ["backend/app/auth.py"]}]
        out = await execute_tool("finish", {"summary": "done", "coverage": bad, "notes": "n"}, ws, checker)
        assert out.is_error and "does not exist" in out.content
        out = await execute_tool("finish", {"summary": "done", "coverage": cov, "notes": "arch"}, ws, checker)
        assert not out.is_error and out.finished == {"summary": "done", "coverage": cov, "notes": "arch", "title": ""}
        data = build_zip(ws.files, "demo")
        assert read_zip(data) == ws.files

    asyncio.run(scenario())


def test_read_dedup_ranges_search_and_multi_edit():
    async def scenario():
        ws = Workspace({"src/app.js": "const a = 1\nconst b = 2\nexport default a\n"})

        async def checker(final):
            return True, "ok"

        first = await execute_tool("read_file", {"path": "src/app.js"}, ws, checker)
        assert "const a = 1" in first.content and first.detail is None
        again = await execute_tool("read_file", {"path": "src/app.js"}, ws, checker)
        assert "unchanged" in again.content and again.detail == "cached" and ws.reads_saved == 1
        part = await execute_tool("read_file", {"path": "src/app.js", "start_line": 2, "end_line": 2}, ws, checker)
        assert part.content.endswith("const b = 2") and "lines 2-2" in part.content

        # Multi-edit is all-or-nothing: a missing snippet leaves the file untouched.
        bad = await execute_tool("edit_file", {"path": "src/app.js", "edits": [
            {"old_text": "const a = 1", "new_text": "const a = 10"},
            {"old_text": "nope", "new_text": "x"}]}, ws, checker)
        assert bad.is_error and "const a = 1" in ws.files["src/app.js"]
        # ...and the next full read returns the file again rather than the cached pointer.
        reread = await execute_tool("read_file", {"path": "src/app.js"}, ws, checker)
        assert "const a = 1" in reread.content
        ok = await execute_tool("edit_file", {"path": "src/app.js", "edits": [
            {"old_text": "const a = 1", "new_text": "const a = 10"},
            {"old_text": "const b = 2", "new_text": "const b = 20"}]}, ws, checker)
        assert not ok.is_error and ws.files["src/app.js"].startswith("const a = 10\nconst b = 20")
        after_edit = await execute_tool("read_file", {"path": "src/app.js"}, ws, checker)
        assert "const a = 10" in after_edit.content  # edited files are re-sent in full

        await execute_tool("write_file", {"path": "src/util.js", "content": "export function helper() {}\n"}, ws, checker)
        written = await execute_tool("read_file", {"path": "src/util.js"}, ws, checker)
        assert "unchanged" in written.content  # Claude wrote it, so it already has it

        found = await execute_tool("search_files", {"pattern": "const [ab]", "path_prefix": "src/"}, ws, checker)
        assert "src/app.js:1:" in found.content and "src/app.js:2:" in found.content
        literal = await execute_tool("search_files", {"pattern": "helper("}, ws, checker)  # invalid regex -> literal
        assert "src/util.js:1:" in literal.content

        todos = await execute_tool("update_todos", {"todos": [
            {"content": "API", "status": "completed"}, {"content": "UI", "status": "in_progress"}]}, ws, checker)
        assert todos.todos and todos.detail == "1/2"

        # Read-only modes refuse write tools.
        blocked = await execute_tool("write_file", {"path": "x.txt", "content": "x"}, ws, checker, mode="plan")
        assert blocked.is_error and "not available" in blocked.content and "x.txt" not in ws.files

    asyncio.run(scenario())


def test_project_map_and_initial_messages():
    files = {
        **GOOD,
        "backend/app/routes.py": "from fastapi import APIRouter\nrouter = APIRouter()\n\n@router.get('/books')\n"
                                 "def list_books():\n    return []\n\nclass Book:\n    pass\n",
        "frontend/src/App.jsx": "export default function App() { return null }\nfunction Header() {}\n",
        "frontend/package.json": '{"dependencies": {"react": "18.3.1", "axios": "1.7.0"}, "scripts": {"build": "vite build"}}',
    }
    m = project_map(files)
    assert "backend/app/routes.py (9 lines) - routes: GET /books; list_books; Book" in m
    assert "frontend/src/App.jsx" in m and "App" in m and "Header" in m
    assert "deps: react, axios" in m
    assert "mongo(mongo:7)" in m and "frontend(build 3000:80)" in m
    small = project_map(files, max_chars=120)
    assert "outline omitted" in small

    project = {"title": "Library", "description": "A library app with books.", "tech_stack": "React"}
    edit = build_initial_message(project, m, "Add fines", "edit", ["v1: initial build"], has_files=True, notes="Uses FastAPI.")
    assert "<architecture_notes>" in edit and "<project_map>" in edit and "<change_request>\nAdd fines" in edit
    plan_new = build_initial_message(project, "", "", "plan", [], has_files=False)
    assert "Plan this new project" in plan_new and "PLAN MODE" in plan_new and "<project_map>" not in plan_new
    build = build_initial_message(project, "", "", "build", [], has_files=False, approved_plan="1. Do X")
    assert "<approved_plan>" in build and "Build this project end to end" in build
    ask = build_initial_message(project, m, "How does login work?", "ask", [], has_files=True)
    assert "<question>" in ask and "QUESTION MODE" in ask
    chat = build_initial_message(project, m, "yes, do that", "chat", [], has_files=True,
                                 recent=["Counsellor: can we add fines?", "AI: Yes - shall I add them?"])
    assert "<counsellor_message>\nyes, do that" in chat and "<recent_conversation>" in chat
    assert "Decide what the counsellor wants" in chat and "no proper title" not in chat
    untitled = build_initial_message({**project, "auto_title": True, "tech_stack": ""}, "", "", "build", [], has_files=False)
    assert "include a short `title`" in untitled and "choose a suitable, beginner-friendly stack" in untitled


def test_python_imports_vs_requirements():
    files = dict(GOOD)
    files["backend/app/main.py"] = (
        "import os\nimport jwt\nfrom fastapi import FastAPI\nfrom pydantic import BaseModel\n"
        "from app.models import Book\nimport pandas\napp = FastAPI()\n"
    )
    files["backend/app/models.py"] = "class Book: pass\n"
    r = validate(files)
    text = " ".join(r.warnings)
    assert "imports `jwt`" in text and "pyjwt" in text
    assert "imports `pandas`" in text
    assert "imports `pydantic`" not in text and "imports `app`" not in text and "imports `os`" not in text
    files["backend/requirements.txt"] = "fastapi==0.115.0\nPyJWT==2.9.0\npandas==2.2.3\n"
    assert not [w for w in validate(files).warnings if "imports `" in w]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
