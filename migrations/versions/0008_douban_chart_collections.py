"""Douban curated chart collection entries cache table."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import ENUM

revision = "0008_douban_chart_collections"
down_revision = "0007_douban_wish_sync"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    if "douban_chart_entries" in inspect(connection).get_table_names():
        return
    values = ("movie", "tv", "anime", "documentary")
    media_type = (
        ENUM(*values, name="mediatype", create_type=False)
        if connection.dialect.name == "postgresql"
        else sa.Enum(*values, name="mediatype")
    )
    op.create_table(
        "douban_chart_entries",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("chart_key", sa.String(64), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("douban_id", sa.String(64), nullable=False),
        sa.Column("title", sa.String(512), nullable=False),
        sa.Column("year", sa.Integer()),
        sa.Column("rating", sa.Float()),
        sa.Column("media_type", media_type, nullable=False),
        sa.Column("tmdb_id", sa.String(64)),
        sa.Column(
            "media_item_id",
            sa.String(64),
            sa.ForeignKey("media_items.id", ondelete="SET NULL"),
        ),
        sa.Column("poster_url", sa.String(1024)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "chart_key", "douban_id", name="uq_douban_chart_entry_subject"
        ),
    )
    op.create_index("ix_douban_chart_entries_chart_key", "douban_chart_entries", ["chart_key"])
    op.create_index("ix_douban_chart_entries_douban_id", "douban_chart_entries", ["douban_id"])
    op.create_index("ix_douban_chart_entries_tmdb_id", "douban_chart_entries", ["tmdb_id"])
    op.create_index(
        "ix_douban_chart_entries_media_item_id", "douban_chart_entries", ["media_item_id"]
    )
    op.create_index(
        "ix_douban_chart_key_rank", "douban_chart_entries", ["chart_key", "rank"]
    )


def downgrade():
    raise RuntimeError("Restore a verified backup before removing Douban chart collection entries")
