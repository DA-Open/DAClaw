"""Remember report warning pause and the acknowledged versions."""
from alembic import op
from sqlalchemy import MetaData

from harness.storage.report_input_update_schema import report_input_update_table

revision = "0024"
down_revision = "0023"
branch_labels = depends_on = None


def upgrade():
    report_input_update_table(MetaData()).create(op.get_bind())


def downgrade():
    op.drop_table("dialogue_report_input_updates")
