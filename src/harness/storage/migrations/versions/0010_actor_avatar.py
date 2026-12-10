"""Store nullable, normalized personal avatars."""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("dialogue_profiles", sa.Column("avatar", sa.Text()))


def downgrade():
    op.drop_column("dialogue_profiles", "avatar")
