"""Douban personal wish list synchronization table."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import ENUM

revision = "0007_douban_wish_sync"
down_revision = "0006_playback_repair"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    if "douban_wish_items" in inspect(connection).get_table_names():
        return
    values = ("movie", "tv", "anime", "documentary")
    media_type = (
        ENUM(*values, name="mediatype", create_type=False)
        if connection.dialect.name == "postgresql"
        else sa.Enum(*values, name="mediatype")
    )
    op.create_table(
        "douban_wish_items",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("douban_user_id", sa.String(128), nullable=False),
        sa.Column("douban_id", sa.String(64), nullable=False),
        sa.Column("title", sa.String(512), nullable=False),
        sa.Column("original_title", sa.String(512)),
        sa.Column("year", sa.Integer()),
        sa.Column("douban_type", sa.String(16), nullable=False, server_default="unknown"),
        sa.Column("douban_url", sa.String(1024)),
        sa.Column("poster_url", sa.String(1024)),
        sa.Column("wish_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("tmdb_id", sa.String(64)),
        sa.Column("media_type", media_type),
        sa.Column("match_status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("match_error", sa.Text()),
        sa.Column("match_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_match_at", sa.DateTime(timezone=True)),
        sa.Column(
            "media_item_id",
            sa.String(64),
            sa.ForeignKey("media_items.id", ondelete="SET NULL"),
        ),
        sa.Column(
            "watchlist_entry_id",
            sa.String(64),
            sa.ForeignKey("watchlist_entries.id", ondelete="SET NULL"),
        ),
        sa.Column(
            "managed_watchlist",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("emby_item_id", sa.String(64)),
        sa.Column(
            "in_emby_collection",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("emby_synced_at", sa.DateTime(timezone=True)),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("removed_at", sa.DateTime(timezone=True)),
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
            "douban_user_id", "douban_id", name="uq_douban_wish_user_subject"
        ),
    )
    op.create_index("ix_douban_wish_items_douban_user_id", "douban_wish_items", ["douban_user_id"])
    op.create_index("ix_douban_wish_items_status", "douban_wish_items", ["status"])
    op.create_index("ix_douban_wish_items_tmdb_id", "douban_wish_items", ["tmdb_id"])
    op.create_index("ix_douban_wish_items_match_status", "douban_wish_items", ["match_status"])
    op.create_index("ix_douban_wish_items_media_item_id", "douban_wish_items", ["media_item_id"])
    op.create_index(
        "ix_douban_wish_items_watchlist_entry_id", "douban_wish_items", ["watchlist_entry_id"]
    )
    op.create_index(
        "ix_douban_wish_items_in_emby_collection", "douban_wish_items", ["in_emby_collection"]
    )
    op.create_index(
        "ix_douban_wish_user_status", "douban_wish_items", ["douban_user_id", "status"]
    )
    op.create_index("ix_douban_wish_tmdb", "douban_wish_items", ["media_type", "tmdb_id"])


def downgrade():
    raise RuntimeError("Restore a verified backup before removing Douban wish sync history")
