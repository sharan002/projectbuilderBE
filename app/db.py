from pymongo import ASCENDING, DESCENDING, AsyncMongoClient

from .config import get_settings

_client: AsyncMongoClient | None = None


def get_db():
    global _client
    if _client is None:
        s = get_settings()
        _client = AsyncMongoClient(s.mongo_url, tz_aware=True)
    return _client[get_settings().mongo_db]


async def init_db() -> None:
    db = get_db()
    await db.files.create_index([("project_id", ASCENDING), ("path", ASCENDING)], unique=True)
    await db.messages.create_index([("project_id", ASCENDING), ("created_at", ASCENDING)])
    await db.runs.create_index([("project_id", ASCENDING), ("started_at", DESCENDING)])
    await db.run_events.create_index([("run_id", ASCENDING), ("seq", ASCENDING)], unique=True)
    await db.versions.create_index([("project_id", ASCENDING), ("version", DESCENDING)], unique=True)
    await db.projects.create_index([("updated_at", DESCENDING)])
    await db.attachments.create_index([("project_id", ASCENDING), ("created_at", ASCENDING)])
    # student portal
    await db.teams.create_index([("phone", ASCENDING)], unique=True)
    await db.teams.create_index([("updated_at", DESCENDING)])
    await db.catalog.create_index([("domain", ASCENDING), ("title", ASCENDING)])


async def close_db() -> None:
    global _client
    if _client is not None:
        await _client.close()
        _client = None
