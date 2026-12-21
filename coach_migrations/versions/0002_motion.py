"""Add local motion analyses and private, time-aligned skeletal measurements."""

import sqlalchemy as sa
from alembic import op

revision = "0002_motion"
down_revision = "0001_coach"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "analyses", sa.Column("analysis_mode", sa.String(), nullable=False, server_default="coach")
    )
    op.add_column(
        "analyses", sa.Column("use_mimo", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.add_column("analyses", sa.Column("progress", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("analyses", sa.Column("skeleton_key", sa.String(), nullable=True))
    op.add_column("analyses", sa.Column("template_name", sa.String(80), nullable=True))
    op.create_table(
        "motion_tracks",
        sa.Column(
            "analysis_id", sa.String(), sa.ForeignKey("analyses.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column(
            "owner_id", sa.String(), sa.ForeignKey("principals.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column("segments", sa.JSON(), nullable=False),
        sa.Column("frames", sa.LargeBinary(), nullable=False),
    )
    op.create_index("ix_motion_tracks_owner_id", "motion_tracks", ["owner_id"])


def downgrade():
    op.drop_table("motion_tracks")
    for column in ("template_name", "skeleton_key", "progress", "use_mimo", "analysis_mode"):
        op.drop_column("analyses", column)
