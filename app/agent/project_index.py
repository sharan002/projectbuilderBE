"""A compact map of a project: one line per file with its key symbols.

Sent at the start of change/plan/ask runs so Claude knows where things live without
calling list_files and reading file after file. Outlines are extracted with regexes (no
tokens spent) and cached by content hash, so unchanged files are never re-parsed.
"""

from __future__ import annotations

import hashlib
import json
import re

_CACHE: dict[tuple[str, str], str] = {}
_CACHE_MAX = 20000
MAX_OUTLINE_CHARS = 180

_PY_DEF = re.compile(r"^(?:async\s+)?def\s+([A-Za-z_]\w*)|^class\s+([A-Za-z_]\w*)", re.M)
_PY_ROUTE = re.compile(r"""@\w+\.(get|post|put|patch|delete|route|websocket)\(\s*['"]([^'"]*)['"]""")
_JS_EXPORT = re.compile(
    r"^export\s+(?:default\s+)?(?:async\s+)?(?:function\*?|class|const|let|var)\s+([A-Za-z_$][\w$]*)", re.M
)
_JS_FUNC = re.compile(r"^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)|^const\s+([A-Z][\w$]*)\s*=\s*\(", re.M)
_JS_ROUTE = re.compile(r"""\b(?:router|app|api)\.(get|post|put|patch|delete|use)\(\s*['"`]([^'"`]*)['"`]""")
_JAVA_CLASS = re.compile(r"\b(?:class|interface|enum|record)\s+([A-Z]\w*)")
_JAVA_ROUTE = re.compile(r"@(Get|Post|Put|Patch|Delete|Request)Mapping\(\s*(?:value\s*=\s*|path\s*=\s*)?\"([^\"]*)\"")
_PHP_FUNC = re.compile(r"\bfunction\s+([A-Za-z_]\w*)")
_MD_HEAD = re.compile(r"^#{1,2}\s+(.+)$", re.M)
_SQL_TABLE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"]?(\w+)", re.I)
_HTML_TITLE = re.compile(r"<title>([^<]{1,80})</title>", re.I)
_FROM = re.compile(r"^FROM\s+(\S+)", re.M | re.I)


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()


def _uniq(items) -> list[str]:
    seen, out = set(), []
    for it in items:
        if it and it not in seen:
            seen.add(it)
            out.append(it)
    return out


def _outline(path: str, content: str) -> str:
    lower = path.lower()
    name = lower.rsplit("/", 1)[-1]
    parts: list[str] = []
    if lower.endswith(".py"):
        routes = [f"{m[0].upper()} {m[1]}" for m in _PY_ROUTE.findall(content)]
        defs = [a or b for a, b in _PY_DEF.findall(content)]
        parts = (["routes: " + ", ".join(_uniq(routes))] if routes else []) + _uniq(defs)
    elif lower.endswith((".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte")):
        routes = [f"{m[0].upper()} {m[1]}" for m in _JS_ROUTE.findall(content)]
        names = _JS_EXPORT.findall(content) + [a or b for a, b in _JS_FUNC.findall(content)]
        parts = (["routes: " + ", ".join(_uniq(routes))] if routes else []) + _uniq(names)
    elif lower.endswith((".java", ".kt")):
        routes = [f"{m[0].upper()} {m[1]}" for m in _JAVA_ROUTE.findall(content)]
        parts = (["routes: " + ", ".join(_uniq(routes))] if routes else []) + _uniq(_JAVA_CLASS.findall(content))
    elif lower.endswith(".php"):
        parts = _uniq(_PHP_FUNC.findall(content))
    elif name == "package.json":
        try:
            data = json.loads(content)
            deps = list((data.get("dependencies") or {}).keys())
            scripts = list((data.get("scripts") or {}).keys())
            parts = (["deps: " + ", ".join(deps)] if deps else []) + (["scripts: " + ", ".join(scripts)] if scripts else [])
        except (json.JSONDecodeError, AttributeError):
            parts = ["(invalid JSON)"]
    elif name == "requirements.txt":
        parts = [re.split(r"[=<>~!\[ ;]", line.strip(), maxsplit=1)[0] for line in content.splitlines()
                 if line.strip() and not line.strip().startswith(("#", "-"))]
    elif name in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
        try:
            import yaml

            data = yaml.safe_load(content) or {}
            for svc, cfg in (data.get("services") or {}).items():
                cfg = cfg or {}
                ports = ",".join(str(p) for p in (cfg.get("ports") or []))
                src = cfg.get("image") or "build"
                parts.append(f"{svc}({src}{' ' + ports if ports else ''})")
        except Exception:  # noqa: BLE001 - the validator reports YAML errors
            parts = ["(invalid YAML)"]
    elif name == "dockerfile" or name.endswith(".dockerfile"):
        parts = _FROM.findall(content)
    elif lower.endswith(".md"):
        parts = [h.strip() for h in _MD_HEAD.findall(content)]
    elif lower.endswith(".sql"):
        parts = ["tables: " + ", ".join(_uniq(_SQL_TABLE.findall(content)))] if _SQL_TABLE.search(content) else []
    elif lower.endswith((".html", ".htm")):
        parts = _HTML_TITLE.findall(content)[:1]
    text = "; ".join(p for p in parts if p)
    return text if len(text) <= MAX_OUTLINE_CHARS else text[: MAX_OUTLINE_CHARS - 1] + "…"


def outline(path: str, content: str) -> str:
    key = (path, sha1(content))
    hit = _CACHE.get(key)
    if hit is None:
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.clear()
        hit = _CACHE[key] = _outline(path, content)
    return hit


def project_map(files: dict[str, str], max_chars: int = 24000) -> str:
    """One line per file: `path (N lines) - outline`. Falls back to bare paths past max_chars."""
    if not files:
        return "(no files yet)"
    lines, used, bare = [], 0, []
    for path in sorted(files):
        content = files[path]
        n = content.count("\n") + (0 if content.endswith("\n") or not content else 1)
        o = outline(path, content)
        line = f"{path} ({n} lines){' - ' + o if o else ''}"
        if used + len(line) > max_chars:
            bare.append(path)
            continue
        lines.append(line)
        used += len(line) + 1
    if bare:
        lines.append(f"(+{len(bare)} more files, outline omitted: {', '.join(bare[:200])})")
    return "\n".join(lines)
