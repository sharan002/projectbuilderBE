"""Optional real build check: runs `docker compose build` on the generated project.

Only used when ENABLE_DOCKER_BUILD_CHECK=true and the Docker socket is mounted into the
backend container. Building runs the project's Dockerfiles, so enable this only on a
machine you control.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import uuid


def docker_available() -> bool:
    return shutil.which("docker") is not None and (
        os.path.exists("/var/run/docker.sock") or bool(os.environ.get("DOCKER_HOST"))
    )


async def _run(cmd: list[str], cwd: str, timeout: int) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, f"Timed out after {timeout}s"
    return proc.returncode or 0, out.decode("utf-8", errors="replace")


async def compose_build(files: dict[str, str], timeout: int) -> tuple[bool, str]:
    project = f"apbcheck{uuid.uuid4().hex[:10]}"
    tmp = tempfile.mkdtemp(prefix="apb-")
    try:
        for path, content in files.items():
            full = os.path.join(tmp, *path.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8", newline="\n") as f:
                f.write(content)
            if path.endswith(".sh"):
                os.chmod(full, 0o755)
        code, out = await _run(["docker", "compose", "-p", project, "build", "--progress", "plain"], tmp, timeout)
        await _run(["docker", "compose", "-p", project, "down", "--rmi", "local", "-v"], tmp, 120)
        tail = out[-6000:]
        if code == 0:
            return True, "docker compose build succeeded."
        return False, f"docker compose build FAILED (exit {code}). Last output:\n{tail}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
