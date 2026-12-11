import io
import re
import zipfile
from datetime import datetime


def slugify(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text or "").strip("-").lower()
    return s[:60] or "project"


def build_zip(files: dict[str, str], root_folder: str) -> bytes:
    """Zip the project under a single top-level folder. Shell scripts get the executable bit."""
    buf = io.BytesIO()
    now = datetime.now().timetuple()[:6]
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(files):
            info = zipfile.ZipInfo(f"{root_folder}/{path}", date_time=now)
            info.compress_type = zipfile.ZIP_DEFLATED
            mode = 0o755 if path.endswith((".sh", "mvnw", "gradlew")) else 0o644
            info.external_attr = (0o100000 | mode) << 16
            zf.writestr(info, files[path].encode("utf-8"))
    return buf.getvalue()


def read_zip(data: bytes) -> dict[str, str]:
    """Inverse of build_zip: strips the top-level folder."""
    out: dict[str, str] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename.split("/", 1)[1] if "/" in info.filename else info.filename
            out[name] = zf.read(info).decode("utf-8", errors="replace")
    return out
