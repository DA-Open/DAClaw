"""Store the authenticated actor's encrypted Feishu bot list."""

from alembic import op
import sqlalchemy as sa

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("dialogue_profiles", sa.Column("feishu_envelope", sa.LargeBinary()))


def downgrade():
    op.drop_column("dialogue_profiles", "feishu_envelope")
