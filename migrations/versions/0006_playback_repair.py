"""Durable playback failure repair queue."""

from alembic import op
import sqlalchemy as sa

revision = "0006_playback_repair"
down_revision = "0005_media_workflows"
branch_labels = None
depends_on = None


def upgrade():
    # The baseline can adopt a development/legacy database created by the
    # current model metadata, which already includes this table and indexes.
    if "playback_repair_jobs" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "playback_repair_jobs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("media_file_id", sa.String(64), sa.ForeignKey("media_files.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("phase", sa.String(16), nullable=False),
        sa.Column("search_job_id", sa.String(64)),
        sa.Column("staged_file_id", sa.String(64)),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("run_owner", sa.String(128)),
        sa.Column("error", sa.Text()),
        sa.Column("result", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_playback_repair_jobs_status", "playback_repair_jobs", ["status"])
    op.create_index("ix_playback_repair_jobs_next_retry_at", "playback_repair_jobs", ["next_retry_at"])


def downgrade():
    raise RuntimeError("Restore a verified backup before removing repair history")
