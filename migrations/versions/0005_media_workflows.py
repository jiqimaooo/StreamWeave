"""Persistent watchlist, title-specific rejections, and operational inbox."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import ENUM

revision = "0005_media_workflows"
down_revision = "0004_application_owner"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    existing = set(inspect(connection).get_table_names())
    if "watchlist_entries" not in existing:
        op.create_table(
            "watchlist_entries",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("target_id", sa.String(64), sa.ForeignKey("catalog_targets.id", ondelete="CASCADE"), nullable=False, unique=True),
            sa.Column("paused", sa.Boolean(), nullable=False),
            sa.Column("last_notified_item_id", sa.String(64)),
            sa.Column("last_requested_at", sa.DateTime(timezone=True)),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
    if "resource_rejections" not in existing:
        values = ("movie", "tv", "anime", "documentary")
        media_type = ENUM(*values, name="mediatype", create_type=False) if connection.dialect.name == "postgresql" else sa.Enum(*values, name="mediatype")
        op.create_table(
            "resource_rejections",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("media_type", media_type, nullable=False),
            sa.Column("tmdb_id", sa.String(64), nullable=False),
            sa.Column("share_url", sa.Text(), nullable=False),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("media_type", "tmdb_id", "share_url", name="uq_resource_rejection_identity"),
        )
    if "incidents" not in existing:
        op.create_table(
            "incidents",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("dedup_key", sa.String(256), nullable=False, unique=True),
            sa.Column("fingerprint", sa.String(128), nullable=False),
            sa.Column("kind", sa.String(64), nullable=False),
            sa.Column("severity", sa.String(16), nullable=False),
            sa.Column("title", sa.String(512), nullable=False),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("context", sa.Text(), nullable=False),
            sa.Column("action_path", sa.String(1024)),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("occurrences", sa.Integer(), nullable=False),
            sa.Column("first_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("resolved_at", sa.DateTime(timezone=True)),
            sa.Column("notification_status", sa.String(16), nullable=False),
            sa.Column("notification_attempts", sa.Integer(), nullable=False),
            sa.Column("notification_error", sa.Text()),
            sa.Column("next_notification_at", sa.DateTime(timezone=True)),
            sa.Column("notified_at", sa.DateTime(timezone=True)),
        )
        op.create_index("ix_incidents_kind", "incidents", ["kind"])
        op.create_index("ix_incidents_status", "incidents", ["status"])


def downgrade():
    raise RuntimeError("Restore a verified backup before removing workflow history")
