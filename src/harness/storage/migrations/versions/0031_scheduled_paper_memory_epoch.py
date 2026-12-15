"""Fence prepared personal paper notices against settings changes."""
import sqlalchemy as sa
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = depends_on = None


def _suppress_pending_personal_papers():
    op.execute("""
        UPDATE scheduled_task_runs
        SET web_notice = CASE WHEN web_status = 'scheduled' THEN false ELSE web_notice END,
            web_status = CASE WHEN web_status = 'scheduled' THEN 'suppressed' ELSE web_status END,
            feishu_status = CASE WHEN NOT ready THEN feishu_status
                WHEN first_attempt_at IS NULL THEN 'suppressed' ELSE 'manual_confirmation_required' END,
            ready = false, claim_token = NULL
        WHERE kind = 'paper_search' AND (web_status = 'scheduled' OR ready)
          AND EXISTS (
              SELECT 1 FROM jsonb_array_elements(notice_sources) AS source
              WHERE coalesce(source->'_paper'->>'digest', '') <> ''
          )
    """)


def upgrade():
    op.add_column("dialogue_profiles",
                  sa.Column("memory_epoch", sa.BigInteger(), server_default=sa.text("0"), nullable=False))
    _suppress_pending_personal_papers()


def downgrade():
    _suppress_pending_personal_papers()
    op.drop_column("dialogue_profiles", "memory_epoch")
