"""Add draft_sources, ai_error_reason columns and needs_owner enum value to email_messages.

Revision ID: 0003_draft_sources_needs_owner
Revises: 0002_bonus_features
Create Date: 2026-12-12
"""
from alembic import op

revision = "0003_draft_sources_needs_owner"
down_revision = "0002_bonus_features"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TYPE emailmessagestatus ADD VALUE IF NOT EXISTS 'needs_owner';
    """)
    op.execute("""
        ALTER TABLE email_messages
        ADD COLUMN IF NOT EXISTS draft_sources TEXT,
        ADD COLUMN IF NOT EXISTS ai_error_reason TEXT;
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE email_messages
        DROP COLUMN IF EXISTS ai_error_reason,
        DROP COLUMN IF EXISTS draft_sources;
    """)
