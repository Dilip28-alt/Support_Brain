"""
Database configuration — SQLAlchemy async engine + pgvector.
"""
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool
from sqlalchemy import text
from app.config import get_settings
import logging
import os
import sys

logger = logging.getLogger(__name__)

settings = get_settings()

# Convert standard postgres:// to postgresql+asyncpg://
_db_url = settings.DATABASE_URL
if _db_url.startswith("postgresql://") or _db_url.startswith("postgres://"):
    _db_url = _db_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    _db_url = _db_url.replace("postgres://", "postgresql+asyncpg://", 1)

# Use NullPool only under pytest (where tests may create fresh event loops).
# In Uvicorn/production (single event loop), keep a warm async connection pool
# with statement_cache_size=0 (PgBouncer-safe) to avoid 2-3s TLS handshakes per query.
_is_testing = bool(os.getenv("PYTEST_CURRENT_TEST")) or ("pytest" in sys.modules)

if _is_testing:
    engine = create_async_engine(
        _db_url,
        echo=False,
        pool_pre_ping=True,
        poolclass=NullPool,
        connect_args={"statement_cache_size": 0},
    )
else:
    engine = create_async_engine(
        _db_url,
        echo=False,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
        pool_recycle=300,
        connect_args={"statement_cache_size": 0},
    )

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncSession:
    """FastAPI dependency — yields an async db session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def init_db():
    """Enable pgvector extension (idempotent) and ensure tables/columns exist."""
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector;"))
        await conn.execute(text("""
            ALTER TABLE email_messages 
            ADD COLUMN IF NOT EXISTS related_message_id UUID REFERENCES email_messages(id) ON DELETE SET NULL;
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_email_messages_related_message_id ON email_messages (related_message_id);
        """))
        try:
            await conn.execute(text("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_email_reply_outgoing 
                ON email_messages (related_message_id) 
                WHERE direction = 'outgoing';
            """))
        except Exception:
            pass
        try:
            await conn.execute(text("ALTER TYPE messagerole ADD VALUE IF NOT EXISTS 'owner';"))
        except Exception:
            pass
        try:
            # Re-attribute any legacy pending question owner replies that were saved as assistant
            await conn.execute(text("""
                UPDATE messages
                SET role = 'owner'
                FROM pending_questions pq
                WHERE messages.conversation_id = pq.conversation_id
                  AND messages.role = 'assistant'
                  AND messages.content = pq.owner_answer;
            """))
        except Exception:
            pass

        # Bonus Features (Steps 14-18) idempotent schema verification
        await conn.execute(text("""
            ALTER TABLE businesses
            ADD COLUMN IF NOT EXISTS confidence_threshold INTEGER NOT NULL DEFAULT 70,
            ADD COLUMN IF NOT EXISTS never_auto_send_words TEXT NOT NULL DEFAULT '[]',
            ADD COLUMN IF NOT EXISTS daily_summary_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            ADD COLUMN IF NOT EXISTS daily_summary_email VARCHAR(255);
        """))
        await conn.execute(text("""
            ALTER TABLE email_messages
            ADD COLUMN IF NOT EXISTS confidence_score INTEGER,
            ADD COLUMN IF NOT EXISTS auto_sent BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS sensitive_words_triggered TEXT,
            ADD COLUMN IF NOT EXISTS draft_sources TEXT,
            ADD COLUMN IF NOT EXISTS ai_error_reason TEXT;
        """))
        try:
            await conn.execute(text("ALTER TYPE emailmessagestatus ADD VALUE IF NOT EXISTS 'needs_owner';"))
        except Exception:
            pass
        await conn.execute(text("""
            ALTER TABLE pending_questions
            ADD COLUMN IF NOT EXISTS confidence_score INTEGER,
            ADD COLUMN IF NOT EXISTS flagged_sensitive_words TEXT,
            ADD COLUMN IF NOT EXISTS routing_reason VARCHAR(100);
        """))
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS daily_summary_logs (
                id UUID PRIMARY KEY,
                business_id UUID NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
                report_date VARCHAR(10) NOT NULL,
                trigger_type VARCHAR(20) NOT NULL,
                recipient_email VARCHAR(255) NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'pending',
                metrics_json TEXT,
                error_message TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                sent_at TIMESTAMPTZ
            );
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_daily_summary_logs_business_date
            ON daily_summary_logs (business_id, report_date);
        """))
        try:
            await conn.execute(text("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_summary_scheduled_once
                ON daily_summary_logs (business_id, report_date)
                WHERE trigger_type = 'scheduled' AND status IN ('pending', 'sent');
            """))
        except Exception:
            pass
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS chat_rate_limits (
                id UUID PRIMARY KEY,
                business_id UUID NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
                visitor_key VARCHAR(128) NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_chat_rate_limits_biz_visitor_time
            ON chat_rate_limits (business_id, visitor_key, created_at);
        """))
        logger.info("✅ Database schema verified.")
