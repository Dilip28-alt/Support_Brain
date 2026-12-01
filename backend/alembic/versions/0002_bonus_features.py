"""Add schema changes for Bonus Features (Steps 14-18):
- Confidence score & threshold settings
- Never-auto-send sensitive words & Pending flagging
- Knowledge gap routing reasons
- Daily summary logs (with duplicate prevention unique index)
- Chat spam guard shared rate limit table

Revision ID: 0002_bonus_features
Revises: 0001_initial
Create Date: 2026-12-01
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "0002_bonus_features"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. businesses: confidence threshold, never-auto-send words, daily summary settings
    op.execute("""
        ALTER TABLE businesses
        ADD COLUMN IF NOT EXISTS confidence_threshold INTEGER NOT NULL DEFAULT 70,
        ADD COLUMN IF NOT EXISTS never_auto_send_words TEXT NOT NULL DEFAULT '[]',
        ADD COLUMN IF NOT EXISTS daily_summary_enabled BOOLEAN NOT NULL DEFAULT TRUE,
        ADD COLUMN IF NOT EXISTS daily_summary_email VARCHAR(255);
    """)

    # 2. email_messages: confidence score, auto_sent flag, sensitive words triggered
    op.execute("""
        ALTER TABLE email_messages
        ADD COLUMN IF NOT EXISTS confidence_score INTEGER,
        ADD COLUMN IF NOT EXISTS auto_sent BOOLEAN NOT NULL DEFAULT FALSE,
        ADD COLUMN IF NOT EXISTS sensitive_words_triggered TEXT;
    """)

    # 3. pending_questions: confidence score, flagged sensitive words, routing reason
    op.execute("""
        ALTER TABLE pending_questions
        ADD COLUMN IF NOT EXISTS confidence_score INTEGER,
        ADD COLUMN IF NOT EXISTS flagged_sensitive_words TEXT,
        ADD COLUMN IF NOT EXISTS routing_reason VARCHAR(100);
    """)

    # 4. Normalize legacy 0.0-1.0 confidence scores in messages to 0-100 scale
    op.execute("""
        UPDATE messages
        SET confidence_score = ROUND(confidence_score * 100)
        WHERE confidence_score IS NOT NULL AND confidence_score > 0 AND confidence_score <= 1.0;
    """)

    # 5. daily_summary_logs table with duplicate-prevention partial unique index
    op.execute("""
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
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_daily_summary_logs_business_date
        ON daily_summary_logs (business_id, report_date);
    """)
    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_summary_scheduled_once
        ON daily_summary_logs (business_id, report_date)
        WHERE trigger_type = 'scheduled' AND status IN ('pending', 'sent');
    """)

    # 6. chat_rate_limits table for shared multi-worker sliding window spam guard
    op.execute("""
        CREATE TABLE IF NOT EXISTS chat_rate_limits (
            id UUID PRIMARY KEY,
            business_id UUID NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
            visitor_key VARCHAR(128) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_chat_rate_limits_biz_visitor_time
        ON chat_rate_limits (business_id, visitor_key, created_at);
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS chat_rate_limits;")
    op.execute("DROP TABLE IF EXISTS daily_summary_logs;")
    op.execute("""
        ALTER TABLE pending_questions
        DROP COLUMN IF EXISTS routing_reason,
        DROP COLUMN IF EXISTS flagged_sensitive_words,
        DROP COLUMN IF EXISTS confidence_score;
    """)
    op.execute("""
        ALTER TABLE email_messages
        DROP COLUMN IF EXISTS sensitive_words_triggered,
        DROP COLUMN IF EXISTS auto_sent,
        DROP COLUMN IF EXISTS confidence_score;
    """)
    op.execute("""
        ALTER TABLE businesses
        DROP COLUMN IF EXISTS daily_summary_email,
        DROP COLUMN IF EXISTS daily_summary_enabled,
        DROP COLUMN IF EXISTS never_auto_send_words,
        DROP COLUMN IF EXISTS confidence_threshold;
    """)
