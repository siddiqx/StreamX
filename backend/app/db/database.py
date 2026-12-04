"""Database configuration and asynchronous session factory."""

from typing import AsyncGenerator
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base

from app.config.settings import settings

# Async engine for SQLite
engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    pool_size=30,
    max_overflow=50,
    connect_args={"check_same_thread": False, "timeout": 30} if "sqlite" in settings.DATABASE_URL else {},
)

if "sqlite" in settings.DATABASE_URL:
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)

Base = declarative_base()


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Dependency that provides an asynchronous database session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


def _migrate_schema_sync(connection):
    """Safely apply column additions and indexes for existing SQLite databases."""
    res = connection.exec_driver_sql("PRAGMA table_info(media)").fetchall()
    existing_cols = {row[1] for row in res}
    if existing_cols:
        if "metadata_entity_id" not in existing_cols:
            connection.exec_driver_sql("ALTER TABLE media ADD COLUMN metadata_entity_id INTEGER REFERENCES metadata_entities(id) ON DELETE SET NULL")
        if "metadata_status" not in existing_cols:
            connection.exec_driver_sql("ALTER TABLE media ADD COLUMN metadata_status VARCHAR(32) DEFAULT 'PENDING'")
        if "metadata_confidence" not in existing_cols:
            connection.exec_driver_sql("ALTER TABLE media ADD COLUMN metadata_confidence FLOAT")
        if "metadata_locked" not in existing_cols:
            connection.exec_driver_sql("ALTER TABLE media ADD COLUMN metadata_locked BOOLEAN DEFAULT 0")
        if "poster_override" not in existing_cols:
            connection.exec_driver_sql("ALTER TABLE media ADD COLUMN poster_override VARCHAR(1024)")
        if "backdrop_override" not in existing_cols:
            connection.exec_driver_sql("ALTER TABLE media ADD COLUMN backdrop_override VARCHAR(1024)")
        if "media_type" not in existing_cols:
            connection.exec_driver_sql("ALTER TABLE media ADD COLUMN media_type VARCHAR(32)")
        if "season" not in existing_cols:
            connection.exec_driver_sql("ALTER TABLE media ADD COLUMN season INTEGER")
        if "episode" not in existing_cols:
            connection.exec_driver_sql("ALTER TABLE media ADD COLUMN episode INTEGER")
        if "quality" not in existing_cols:
            connection.exec_driver_sql("ALTER TABLE media ADD COLUMN quality VARCHAR(64)")
        if "release_group" not in existing_cols:
            connection.exec_driver_sql("ALTER TABLE media ADD COLUMN release_group VARCHAR(128)")
        if "series_key" not in existing_cols:
            connection.exec_driver_sql("ALTER TABLE media ADD COLUMN series_key VARCHAR(256)")

        # Create indexes if they do not exist
        connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_media_metadata_entity_id ON media (metadata_entity_id)")
        connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_media_series_key ON media (series_key)")
        connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_media_metadata_status ON media (metadata_status)")
        connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_media_media_type ON media (media_type)")
        connection.exec_driver_sql("UPDATE media SET series_key = 'canonical_' || (SELECT provider FROM metadata_entities WHERE metadata_entities.id = media.metadata_entity_id) || '_' || (SELECT provider_id FROM metadata_entities WHERE metadata_entities.id = media.metadata_entity_id) WHERE series_key IS NULL AND metadata_entity_id IS NOT NULL")

    res = connection.exec_driver_sql("PRAGMA table_info(telegram_transfers)").fetchall()
    transfer_cols = {row[1] for row in res}
    if transfer_cols:
        if "error_category" not in transfer_cols:
            connection.exec_driver_sql("ALTER TABLE telegram_transfers ADD COLUMN error_category VARCHAR(64)")
        if "forwarded_chat_id" not in transfer_cols:
            connection.exec_driver_sql("ALTER TABLE telegram_transfers ADD COLUMN forwarded_chat_id BIGINT")
        if "forwarded_message_id" not in transfer_cols:
            connection.exec_driver_sql("ALTER TABLE telegram_transfers ADD COLUMN forwarded_message_id BIGINT")
        if "scheduled_retry_at" not in transfer_cols:
            connection.exec_driver_sql("ALTER TABLE telegram_transfers ADD COLUMN scheduled_retry_at DATETIME")
        if "started_at" not in transfer_cols:
            connection.exec_driver_sql("ALTER TABLE telegram_transfers ADD COLUMN started_at DATETIME")
        if "completed_at" not in transfer_cols:
            connection.exec_driver_sql("ALTER TABLE telegram_transfers ADD COLUMN completed_at DATETIME")
        if "is_deleted" not in transfer_cols:
            connection.exec_driver_sql("ALTER TABLE telegram_transfers ADD COLUMN is_deleted BOOLEAN DEFAULT 0")
        connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_telegram_transfers_error_category ON telegram_transfers (error_category)")
        connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_telegram_transfers_forwarded_chat_id ON telegram_transfers (forwarded_chat_id)")
        connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_telegram_transfers_scheduled_retry_at ON telegram_transfers (scheduled_retry_at)")
        connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_telegram_transfers_is_deleted ON telegram_transfers (is_deleted)")

    res_ent = connection.exec_driver_sql("PRAGMA table_info(metadata_entities)").fetchall()
    existing_ent_cols = {row[1] for row in res_ent}
    if existing_ent_cols:
        if "category" not in existing_ent_cols:
            connection.exec_driver_sql("ALTER TABLE metadata_entities ADD COLUMN category VARCHAR(64)")
        if "original_language" not in existing_ent_cols:
            connection.exec_driver_sql("ALTER TABLE metadata_entities ADD COLUMN original_language VARCHAR(32)")
        if "origin_country" not in existing_ent_cols:
            connection.exec_driver_sql("ALTER TABLE metadata_entities ADD COLUMN origin_country VARCHAR(64)")
        connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_metadata_entities_category ON metadata_entities (category)")


async def init_db() -> None:
    """Initialize database tables and run safe migrations."""
    # Ensure all models are registered with Base.metadata
    from app.db import models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_migrate_schema_sync)

