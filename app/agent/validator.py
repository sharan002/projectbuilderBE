"""Static checks that a generated project will run with nothing but Docker.

The agent may only finish when `validate()` reports no errors. These checks catch the
mistakes that most often break `docker compose up --build` on a student's laptop:
missing Dockerfiles, COPY of files that don't exist, `npm ci` without a lockfile,
syntax errors, imports of files or packages that are not there, and so on.
"""

from __future__ import annotations

import fnmatch
import json
import posixpath
import re
from dataclasses import dataclass, field

import yaml

COMPOSE_NAMES = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")

NODE_BUILTINS = {
    "assert", "async_hooks", "buffer", "child_process", "cluster", "console", "constants", "crypto",
    "dgram", "dns", "domain", "events", "fs", "http", "http2", "https", "inspector", "module", "net",
    "os", "path", "perf_hooks", "process", "punycode", "querystring", "readline", "repl", "stream",
    "string_decoder", "timers", "tls", "trace_events", "tty", "url", "util", "v8", "vm", "worker_threads",
    "zlib", "test",
}
JS_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte")
RESOLVE_SUFFIXES = (
    "", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte", ".json", ".css", ".scss",
    "/index.js", "/index.jsx", "/index.ts", "/index.tsx", "/index.vue",
)
JSON_WITH_COMMENTS = ("tsconfig", "jsconfig", ".eslintrc", "devcontainer", ".vscode/", "settings.json")
PLACEHOLDER_RE = re.compile(
    r"(TODO|FIXME|your code here|implement (this|me|later)|\.\.\. ?rest of|placeholder implementation|not implemented)",
    re.IGNORECASE,
)
IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[\w*{}\s,$]+?\s+from\s+)?|export\s+[\w*{}\s,$]+?\s+from\s+|require\(\s*|import\(\s*)['"]([^'"\n]+)['"]"""
)


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def render(self) -> str:
        out = []
        if self.errors:
            out.append(f"ERRORS ({len(self.errors)}) - must be fixed before finishing:")
            out += [f"  - {e}" for e in self.errors]
        else:
            out.append("No blocking errors found.")
        if self.warnings:
            out.append(f"WARNINGS ({len(self.warnings)}) - review and fix if relevant:")
            out += [f"  - {w}" for w in self.warnings[:40]]
        return "\n".join(out)


def _exists_dir(files: dict[str, str], d: str) -> bool:
    d = d.strip("/")
    if d in ("", "."):
        return True
    return any(p.startswith(d + "/") for p in files)


def _join(base: str, rel: str) -> str:
    base = "" if base in (".", "") else base
    return posixpath.normpath(posixpath.join(base, rel)) if rel else (base or ".")


def _check_compose(files: dict[str, str], r: Report) -> list[tuple[str, str]]:
    """Returns (context_dir, dockerfile_path) pairs for services that build an image."""
    compose_path = next((n for n in COMPOSE_NAMES if n in files), None)
    if not compose_path:
        r.errors.append("No docker-compose.yml at the project root. Students run the project with `docker compose up --build`.")
        return []
    try:
        data = yaml.safe_load(files[compose_path]) or {}
    except yaml.YAMLError as e:
        r.errors.append(f"{compose_path} is not valid YAML: {e}")
        return []
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, dict) or not services:
        r.errors.append(f"{compose_path} has no `services`.")
        return []
    if isinstance(data, dict) and "version" in data:
        r.warnings.append(f"{compose_path}: the top-level `version` key is obsolete in Compose v2; remove it.")

    builds: list[tuple[str, str]] = []
    host_ports: dict[str, str] = {}
    for name, svc in services.items():
        if not isinstance(svc, dict):
            r.errors.append(f"Service `{name}` in {compose_path} is not a mapping.")
            continue
        build = svc.get("build")
        if build is None and not svc.get("image"):
            r.errors.append(f"Service `{name}` has neither `build` nor `image`.")
        if build is not None:
            if isinstance(build, str):
                ctx, dockerfile = build, "Dockerfile"
            elif isinstance(build, dict):
                ctx, dockerfile = str(build.get("context", ".")), str(build.get("dockerfile", "Dockerfile"))
            else:
                r.errors.append(f"Service `{name}`: unsupported `build` value.")
                continue
            ctx = posixpath.normpath(ctx.replace("\\", "/"))
            if not _exists_dir(files, ctx):
                r.errors.append(f"Service `{name}`: build context `{ctx}` does not exist.")
                continue
            df = _join(ctx, dockerfile)
            if df not in files:
                r.errors.append(f"Service `{name}`: Dockerfile `{df}` does not exist.")
                continue
            builds.append((ctx, df))

        env_files = svc.get("env_file")
        if env_files:
            for ef in env_files if isinstance(env_files, list) else [env_files]:
                required = True
                if isinstance(ef, dict):
                    required = ef.get("required", True)
                    ef = ef.get("path", "")
                ef = posixpath.normpath(str(ef).replace("\\", "/"))
                if required and ef not in files:
                    r.errors.append(
                        f"Service `{name}` uses env_file `{ef}`, which is not in the project. Students won't create it - "
                        "put defaults under `environment:` instead, or include the file."
                    )

        deps = svc.get("depends_on") or []
        dep_names = list(deps.keys()) if isinstance(deps, dict) else list(deps)
        for d in dep_names:
            if d not in services:
                r.errors.append(f"Service `{name}` depends on unknown service `{d}`.")

        for port in svc.get("ports") or []:
            spec = str(port.get("published", "")) if isinstance(port, dict) else str(port)
            parts = spec.split(":")
            if len(parts) >= 2:
                host = parts[-2]
                if host in host_ports:
                    r.errors.append(f"Host port {host} is published by both `{host_ports[host]}` and `{name}`.")
                host_ports[host] = name

        for vol in svc.get("volumes") or []:
            src = vol.get("source", "") if isinstance(vol, dict) else str(vol).split(":")[0]
            if src.startswith("./") or src.startswith("../"):
                rel = posixpath.normpath(src)
                if rel.startswith(".."):
                    r.errors.append(f"Service `{name}` mounts `{src}`, outside the project folder.")
                elif rel not in files and not _exists_dir(files, rel):
                    r.warnings.append(f"Service `{name}` bind-mounts `{src}`, which is not in the project.")
                elif build is not None:
                    r.warnings.append(
                        f"Service `{name}` bind-mounts `{src}` over its built image. This can hide installed "
                        "dependencies (e.g. node_modules); prefer no source bind mounts for student delivery."
                    )
    return builds


def _check_dockerfile(files: dict[str, str], ctx: str, df: str, r: Report) -> None:
    text = files[df]
    lines = []
    buf = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        lines.append(buf + line)
        buf = ""
    if buf:
        lines.append(buf)
    instr = [l for l in lines if not l.upper().startswith("ARG ")]
    if not instr or not instr[0].upper().startswith("FROM "):
        r.errors.append(f"{df}: the first instruction must be FROM.")

    has_lock = any(
        _join(ctx, n) in files for n in ("package-lock.json", "npm-shrinkwrap.json")
    )
    ctx_files = [p for p in files if ctx == "." or p.startswith(ctx + "/")]
    for l in lines:
        up = l.upper()
        if up.startswith("RUN ") and re.search(r"\bnpm ci\b", l) and not has_lock:
            r.errors.append(f"{df}: uses `npm ci` but there is no package-lock.json in `{ctx}`. Use `npm install` instead.")
        if up.startswith("RUN ") and re.search(r"\byarn install\b.*--frozen-lockfile", l) and _join(ctx, "yarn.lock") not in files:
            r.errors.append(f"{df}: `yarn install --frozen-lockfile` without yarn.lock. Drop the flag or use npm install.")
        if up.startswith(("COPY ", "ADD ")):
            tokens = l.split()[1:]
            if any(t.startswith("--from") for t in tokens):
                continue
            tokens = [t for t in tokens if not t.startswith("--")]
            if tokens and tokens[0].startswith("["):
                try:
                    tokens = json.loads(" ".join(tokens))
                except json.JSONDecodeError:
                    continue
            if len(tokens) < 2:
                continue
            for src in tokens[:-1]:
                if "$" in src or src.startswith("http"):
                    continue
                rel = _join(ctx, src.lstrip("/"))
                if rel in (".", ctx):
                    continue
                if any(ch in src for ch in "*?["):
                    if not any(fnmatch.fnmatch(p, rel) for p in ctx_files):
                        r.errors.append(f"{df}: `{l}` matches no files in the build context.")
                elif rel not in files and not _exists_dir(files, rel):
                    r.errors.append(f"{df}: `{l}` copies `{src}`, which does not exist in build context `{ctx}`.")


def _nearest_package_json(files: dict[str, str], path: str) -> tuple[str, dict] | None:
    d = posixpath.dirname(path)
    while True:
        cand = _join(d, "package.json") if d else "package.json"
        if cand in files:
            try:
                return cand, json.loads(files[cand])
            except json.JSONDecodeError:
                return None
        if not d or d == ".":
            return None
        d = posixpath.dirname(d)


def _check_js_imports(files: dict[str, str], r: Report) -> None:
    alias_prefixes = ("@/", "~/", "#", "virtual:", "/")
    for path, content in files.items():
        if not path.endswith(JS_EXTS) or ".config." in path or path.endswith(".d.ts"):
            continue
        pkg = _nearest_package_json(files, path)
        deps = set()
        if pkg:
            data = pkg[1]
            for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                deps |= set((data.get(key) or {}).keys())
        for spec in set(IMPORT_RE.findall(content)):
            if spec.startswith("."):
                base = posixpath.normpath(posixpath.join(posixpath.dirname(path), spec))
                clean = base.split("?")[0]
                if not any((clean + s) in files for s in RESOLVE_SUFFIXES):
                    r.errors.append(f"{path}: imports `{spec}`, which does not exist.")
                continue
            if spec.startswith(alias_prefixes) or spec.startswith("node:") or "://" in spec:
                continue
            parts = spec.split("/")
            name = "/".join(parts[:2]) if spec.startswith("@") else parts[0]
            if name in NODE_BUILTINS or not pkg:
                continue
            if name not in deps:
                r.errors.append(f"{path}: imports package `{name}`, which is not listed in {pkg[0]}.")


# Import name -> distribution name (normalised) where they differ.
PY_IMPORT_TO_DIST = {
    "jwt": "pyjwt", "jose": "python_jose", "dotenv": "python_dotenv", "multipart": "python_multipart",
    "yaml": "pyyaml", "bs4": "beautifulsoup4", "pil": "pillow", "sklearn": "scikit_learn",
    "cv2": "opencv_python", "dateutil": "python_dateutil", "docx": "python_docx", "pptx": "python_pptx",
    "mysqldb": "mysqlclient", "psycopg2": "psycopg2", "rest_framework": "djangorestframework",
    "corsheaders": "django_cors_headers", "socketio": "python_socketio", "crypto": "pycryptodome",
    "serial": "pyserial", "telegram": "python_telegram_bot", "magic": "python_magic", "fitz": "pymupdf",
    "google": "", "mysql": "mysql_connector_python", "pymysql": "pymysql",
    "email_validator": "email_validator", "pydantic_settings": "pydantic_settings", "websockets": "websockets",
}
# Packages other packages pull in, so importing them without listing them is fine.
PY_TRANSITIVE = {
    "fastapi": {"starlette", "pydantic", "typing_extensions", "anyio", "pydantic_core"},
    "flask": {"werkzeug", "jinja2", "itsdangerous", "click", "markupsafe", "blinker"},
    "django": {"asgiref", "sqlparse"},
    "pymongo": {"bson", "gridfs"},
    "motor": {"pymongo", "bson", "gridfs"},
    "uvicorn": {"click", "h11"},
    "scikit_learn": {"numpy", "scipy", "joblib", "threadpoolctl"},
    "pandas": {"numpy", "dateutil", "pytz"},
    "matplotlib": {"numpy", "pil", "dateutil"},
    "seaborn": {"numpy", "pandas", "matplotlib"},
    "streamlit": {"numpy", "pandas", "altair", "requests", "pil", "pyarrow", "click", "protobuf", "tornado"},
    "requests": {"urllib3", "idna", "certifi", "charset_normalizer"},
    "httpx": {"anyio", "idna", "certifi", "httpcore", "sniffio"},
    "python_jose": {"ecdsa", "rsa", "pyasn1"},
    "flask_sqlalchemy": {"sqlalchemy", "flask"},
    "flask_cors": {"flask"},
    "flask_login": {"flask", "werkzeug"},
    "flask_jwt_extended": {"flask", "jwt", "werkzeug"},
    "pydantic": {"typing_extensions", "pydantic_core"},
    "tensorflow": {"numpy", "keras", "h5py"},
    "transformers": {"numpy", "requests", "tqdm", "yaml", "huggingface_hub"},
    "nltk": {"tqdm", "click", "joblib", "regex"},
    "djangorestframework": {"django"},
    "passlib": set(),
    "gunicorn": {"packaging"},
    "sqlmodel": {"sqlalchemy", "pydantic"},
    "xgboost": {"numpy", "scipy"},
    "plotly": {"packaging"},
}


def _norm_dist(name: str) -> str:
    return re.sub(r"[-.]+", "_", name.strip().lower())


def _requirements(text: str) -> set[str] | None:
    names = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("-"):
            return None  # -r / -e / --index-url: too indirect to check reliably
        names.add(_norm_dist(re.split(r"[=<>~!\[ ;@]", line, maxsplit=1)[0]))
    return names


def _check_py_imports(files: dict[str, str], r: Report) -> None:
    import ast
    import sys

    stdlib = {m.lower() for m in getattr(sys, "stdlib_module_names", ())} | {"__future__"}
    req_dirs = {posixpath.dirname(p): p for p in files if posixpath.basename(p) == "requirements.txt"}
    if not req_dirs:
        return
    # Any folder or module name in the project counts as local.
    local = set()
    for p in files:
        parts = p.split("/")
        local.update(x.lower() for x in parts[:-1])
        if p.endswith(".py"):
            local.add(parts[-1][:-3].lower())
    reported: set[tuple[str, str]] = set()
    for path, content in files.items():
        if not path.endswith(".py"):
            continue
        d = posixpath.dirname(path)
        req_path = None
        while True:
            if d in req_dirs:
                req_path = req_dirs[d]
                break
            if not d:
                break
            d = posixpath.dirname(d)
        if req_path is None:
            continue
        reqs = _requirements(files[req_path])
        if reqs is None:
            continue
        provided = set(reqs)
        for dist in reqs:
            provided |= PY_TRANSITIVE.get(dist, set())
        try:
            tree = ast.parse(content)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for full in names:
                top = full.split(".")[0].lower()
                if top in stdlib or top in local or top.startswith("_"):
                    continue
                dist = PY_IMPORT_TO_DIST.get(top, top)
                if not dist or dist in provided or top in provided:
                    continue
                if dist == "opencv_python" and provided & {"opencv_python_headless", "opencv_contrib_python"}:
                    continue
                if dist == "psycopg2" and "psycopg2_binary" in provided:
                    continue
                key = (req_path, top)
                if key in reported:
                    continue
                reported.add(key)
                r.warnings.append(
                    f"{path}: imports `{top}` but {req_path} has no matching package "
                    f"(expected `{dist.replace('_', '-')}`); the container will fail at startup unless it is installed."
                )


def validate(files: dict[str, str]) -> Report:
    r = Report()
    if not files:
        r.errors.append("The project has no files.")
        return r

    readme = next((p for p in files if p.lower() == "readme.md"), None)
    if not readme:
        r.errors.append("README.md is missing at the project root.")
    else:
        text = files[readme]
        if len(text) < 800:
            r.errors.append("README.md is too short - include overview, features, setup with Docker, usage and troubleshooting.")
        if "docker compose" not in text.lower() and "docker-compose" not in text.lower():
            r.errors.append("README.md must explain how to run the project with `docker compose up --build`.")

    for ctx, df in _check_compose(files, r):
        _check_dockerfile(files, ctx, df, r)

    for path, content in files.items():
        lower = path.lower()
        if lower.endswith(".py"):
            try:
                compile(content, path, "exec")
            except SyntaxError as e:
                r.errors.append(f"{path}: Python syntax error on line {e.lineno}: {e.msg}")
        elif lower.endswith(".json") and not any(k in lower for k in JSON_WITH_COMMENTS):
            try:
                json.loads(content)
            except json.JSONDecodeError as e:
                r.errors.append(f"{path}: invalid JSON ({e.msg} at line {e.lineno}).")
        elif lower.endswith((".yml", ".yaml")):
            try:
                list(yaml.safe_load_all(content))
            except yaml.YAMLError as e:
                r.errors.append(f"{path}: invalid YAML: {str(e).splitlines()[0]}")
        if lower.endswith((".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go", ".php", ".rb", ".cs", ".vue")):
            hits = [i + 1 for i, line in enumerate(content.splitlines()) if PLACEHOLDER_RE.search(line)]
            if hits:
                r.warnings.append(f"{path}: possible placeholder/unfinished code on line(s) {hits[:5]}.")
        if lower.endswith("package.json") and lower.count("/") <= 3:
            try:
                data = json.loads(content)
                if isinstance(data, dict) and not data.get("scripts"):
                    r.warnings.append(f"{path}: has no `scripts` section.")
            except json.JSONDecodeError:
                pass

    _check_js_imports(files, r)
    _check_py_imports(files, r)
    return r
