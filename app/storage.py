"""File storage for the portal: Amazon S3 (USE_S3=true) or a local folder.

Keys look like  teams/<team_id>/<review>/<kind>/<random>-<filename>. With S3 they are stored
under S3_PREFIX in S3_BUCKET; downloads are short-lived presigned URLs.
"""

from __future__ import annotations

import asyncio
import mimetypes
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi.responses import FileResponse, RedirectResponse, Response

from .config import get_settings

CONTENT_TYPES = {
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pdf": "application/pdf",
    ".zip": "application/zip",
}


def safe_name(name: str) -> str:
    name = (name or "file").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" .") or "file"
    return name[:120]


def content_type_for(name: str) -> str:
    ext = Path(name).suffix.lower()
    return CONTENT_TYPES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"


def file_ref(key: str, name: str, size: int, by: str = "") -> dict:
    return {"key": key, "name": name, "size": size, "content_type": content_type_for(name),
            "at": datetime.now(timezone.utc).isoformat(), "by": by}


class Storage:
    def __init__(self):
        s = get_settings()
        self.s3 = s.use_s3
        self.prefix = s.s3_prefix.strip("/")
        self.bucket = s.s3_bucket
        self.root = Path(s.storage_dir)
        self._client = None
        if self.s3 and not self.bucket:
            raise RuntimeError("USE_S3 is true but S3_BUCKET is empty.")

    @property
    def client(self):
        if self._client is None:
            import boto3

            self._client = boto3.client("s3", region_name=get_settings().s3_region)
        return self._client

    def _s3_key(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if self.root.resolve() not in path.parents:
            raise ValueError("Invalid storage key")
        return path

    @staticmethod
    def new_key(*parts: str, filename: str) -> str:
        clean = [re.sub(r"[^A-Za-z0-9_-]+", "-", p).strip("-") for p in parts if p]
        return "/".join([*clean, f"{uuid.uuid4().hex[:12]}-{safe_name(filename)}"])

    async def put(self, key: str, data: bytes, filename: str) -> None:
        ctype = content_type_for(filename)
        if self.s3:
            await asyncio.to_thread(self.client.put_object, Bucket=self.bucket, Key=self._s3_key(key),
                                    Body=data, ContentType=ctype)
        else:
            path = self._path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(path.write_bytes, data)

    async def get(self, key: str) -> bytes:
        if self.s3:
            obj = await asyncio.to_thread(self.client.get_object, Bucket=self.bucket, Key=self._s3_key(key))
            return await asyncio.to_thread(obj["Body"].read)
        return await asyncio.to_thread(self._path(key).read_bytes)

    async def delete(self, key: str) -> None:
        try:
            if self.s3:
                await asyncio.to_thread(self.client.delete_object, Bucket=self.bucket, Key=self._s3_key(key))
            else:
                self._path(key).unlink(missing_ok=True)
        except Exception:  # noqa: BLE001 - a missing object is not worth failing a request
            pass

    async def download_response(self, ref: dict) -> Response:
        """A response that downloads the file: a redirect to a presigned S3 URL, or the local file."""
        name = safe_name(ref.get("name") or "file")
        disposition = f"attachment; filename=\"{name}\"; filename*=UTF-8''{quote(name)}"
        if self.s3:
            url = await asyncio.to_thread(
                self.client.generate_presigned_url, "get_object",
                Params={"Bucket": self.bucket, "Key": self._s3_key(ref["key"]),
                        "ResponseContentDisposition": disposition,
                        "ResponseContentType": ref.get("content_type") or content_type_for(name)},
                ExpiresIn=300,
            )
            return RedirectResponse(url, status_code=302)
        path = self._path(ref["key"])
        if not path.exists():
            return Response("File not found", status_code=404)
        return FileResponse(path, media_type=ref.get("content_type") or content_type_for(name),
                            headers={"Content-Disposition": disposition})


_storage: Storage | None = None


def get_storage() -> Storage:
    global _storage
    if _storage is None:
        _storage = Storage()
    return _storage
