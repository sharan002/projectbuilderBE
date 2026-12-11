"""Offline tests for the harness pieces that don't need Claude or MongoDB.

Run from the backend folder:  python -m pytest -q   (or: python tests/test_core.py)
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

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
        out = await execute_tool("edit_file", {"path": "a/b.txt", "old_text": "world", "new_text": "there"}, ws, checker)
        assert not out.is_error and ws.files["a/b.txt"] == "hello\nthere"
        out = await execute_tool("write_file", {"path": "a/b.txt"}, ws, checker)  # missing content
        assert out.is_error and "INVALID_INPUT" in out.content
        out = await execute_tool("write_file", {"path": "../evil", "content": "x"}, ws, checker)
        assert out.is_error
        out = await execute_tool("finish", {"summary": "done"}, ws, checker)
        assert out.is_error and "rejected" in out.content  # no README/compose yet
        for p, c in GOOD.items():
            await ws.write(p, c)
        out = await execute_tool("finish", {"summary": "done"}, ws, checker)
        assert not out.is_error and out.finished_summary == "done"
        data = build_zip(ws.files, "demo")
        assert read_zip(data) == ws.files

    asyncio.run(scenario())


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
