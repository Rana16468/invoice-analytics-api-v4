from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase

from .config import settings

_client: AsyncIOMotorClient | None = None


def get_db() -> AsyncIOMotorDatabase:
    """Lazy singleton (serverless friendly). tz_aware so $dateTrunc results keep tzinfo."""
    global _client
    if _client is None:
        _client = AsyncIOMotorClient(
            settings.database_url,
            tz_aware=True,
            maxPoolSize=10,
            serverSelectionTimeoutMS=8000,
        )
    return _client[settings.db_name] if settings.db_name else _client.get_default_database()


def close_db() -> None:
    global _client
    if _client is not None:
        _client.close()
        _client = None
