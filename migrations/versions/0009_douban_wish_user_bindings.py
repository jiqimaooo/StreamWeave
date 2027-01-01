"""Per-Emby-user Douban wish bindings table and user-scoped wish items constraint."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0009_douban_wish_user_bindings"
down_revision = "0008_douban_chart_collections"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    inspector = inspect(connection)
    tables = set(inspector.get_table_names())

    if "douban_wish_bindings" not in tables:
        op.create_table(
            "douban_wish_bindings",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("emby_user_id", sa.String(128), nullable=False),
            sa.Column("emby_user_name", sa.String(256), nullable=False, server_default=""),
            sa.Column("douban_user_id", sa.String(128)),
            sa.Column("douban_nickname", sa.String(256)),
            sa.Column("douban_cookie_encrypted", sa.Text()),
            sa.Column("emby_collection_id", sa.String(64)),
            sa.Column("emby_collection_name", sa.String(256)),
            sa.Column(
                "auto_subscribe",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("true"),
            ),
            sa.Column(
                "sync_removals",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("true"),
            ),
            sa.Column("max_items", sa.Integer(), nullable=False, server_default="500"),
            sa.Column("last_sync_status", sa.String(32)),
            sa.Column("last_sync_channel", sa.String(32)),
            sa.Column("last_sync_error", sa.Text()),
            sa.Column("last_sync_warnings", sa.Text()),
            sa.Column("last_sync_summary", sa.Text()),
            sa.Column("last_synced_at", sa.DateTime(timezone=True)),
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
            sa.UniqueConstraint("emby_user_id", name="uq_douban_wish_binding_emby_user"),
        )
        op.create_index(
            "ix_douban_wish_bindings_douban_user",
            "douban_wish_bindings",
            ["douban_user_id"],
        )
        op.create_index(
            "ix_douban_wish_bindings_collection",
            "douban_wish_bindings",
            ["emby_collection_id"],
        )
    else:
        binding_columns = {
            col["name"] for col in inspector.get_columns("douban_wish_bindings")
        }
        if "last_sync_summary" not in binding_columns:
            op.add_column(
                "douban_wish_bindings",
                sa.Column("last_sync_summary", sa.Text()),
            )

    if "douban_wish_items" in tables:
        columns = {col["name"] for col in inspector.get_columns("douban_wish_items")}
        unique_names = {
            uc.get("name")
            for uc in inspector.get_unique_constraints("douban_wish_items")
            if uc.get("name")
        }
        index_names = {
            idx.get("name")
            for idx in inspector.get_indexes("douban_wish_items")
            if idx.get("name")
        }

        if connection.dialect.name == "sqlite":
            with op.batch_alter_table("douban_wish_items", recreate="always") as batch_op:
                if "emby_user_id" not in columns:
                    batch_op.add_column(
                        sa.Column(
                            "emby_user_id",
                            sa.String(128),
                            nullable=False,
                            server_default="",
                        )
                    )
                if "uq_douban_wish_user_subject" in unique_names:
                    batch_op.drop_constraint("uq_douban_wish_user_subject", type_="unique")
                if "uq_douban_wish_emby_user_subject" not in unique_names:
                    batch_op.create_unique_constraint(
                        "uq_douban_wish_emby_user_subject",
                        ["emby_user_id", "douban_user_id", "douban_id"],
                    )
        else:
            if "emby_user_id" not in columns:
                op.add_column(
                    "douban_wish_items",
                    sa.Column(
                        "emby_user_id",
                        sa.String(128),
                        nullable=False,
                        server_default="",
                    ),
                )
            if "uq_douban_wish_user_subject" in unique_names:
                op.drop_constraint(
                    "uq_douban_wish_user_subject",
                    "douban_wish_items",
                    type_="unique",
                )
            if "uq_douban_wish_emby_user_subject" not in unique_names:
                op.create_unique_constraint(
                    "uq_douban_wish_emby_user_subject",
                    "douban_wish_items",
                    ["emby_user_id", "douban_user_id", "douban_id"],
                )

        # Refresh index inspection after possible SQLite table recreation.
        inspector = inspect(connection)
        index_names = {
            idx.get("name")
            for idx in inspector.get_indexes("douban_wish_items")
            if idx.get("name")
        }
        if "ix_douban_wish_items_emby_user_id" not in index_names:
            op.create_index(
                "ix_douban_wish_items_emby_user_id",
                "douban_wish_items",
                ["emby_user_id"],
            )
        if "ix_douban_wish_emby_status" not in index_names:
            op.create_index(
                "ix_douban_wish_emby_status",
                "douban_wish_items",
                ["emby_user_id", "status"],
            )


def downgrade():
    raise RuntimeError(
        "Restore a verified backup before removing per-user Douban wish bindings"
    )
