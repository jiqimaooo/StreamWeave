"""Compatibility upgrades for pre-versioned databases (revision 1 only)."""
from sqlalchemy import inspect, text

def _ensure_columns(
    conn,
    table_name: str,
    columns: dict[str, str],
) -> None:
    if conn.dialect.name == "postgresql":
        for column_name, column_type in columns.items():
            conn.execute(
                text(
                    f"ALTER TABLE {table_name} "
                    f"ADD COLUMN IF NOT EXISTS {column_name} {column_type}"
                )
            )
        return

    existing = {column["name"] for column in inspect(conn).get_columns(table_name)}
    for column_name, column_type in columns.items():
        if column_name not in existing:
            conn.execute(
                text(
                    f"ALTER TABLE {table_name} "
                    f"ADD COLUMN {column_name} {column_type}"
                )
            )



def upgrade_legacy(conn):
    if conn.dialect.name == "postgresql":
        # Older deployments created role_name as VARCHAR(512).  TMDB's
        # character field can contain a long list of segment roles, so
        # widen it idempotently before the worker persists new credits.
        role_name_limit = conn.scalar(
            text(
                "SELECT character_maximum_length "
                "FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = 'media_credits' "
                "AND column_name = 'role_name'"
            )
        )
        if role_name_limit is not None:
            conn.execute(
                text(
                    "ALTER TABLE media_credits "
                    "ALTER COLUMN role_name TYPE TEXT"
                )
            )
        # Directed search jobs created before auto type detection carried a
        # NOT NULL media_type.  NULL now means "let the user confirm the
        # type when picking a metadata candidate", so relax idempotently.
        media_type_nullable = conn.scalar(
            text(
                "SELECT is_nullable "
                "FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = 'directed_search_jobs' "
                "AND column_name = 'media_type'"
            )
        )
        if media_type_nullable == "NO":
            conn.execute(
                text(
                    "ALTER TABLE directed_search_jobs "
                    "ALTER COLUMN media_type DROP NOT NULL"
                )
            )
    if conn.dialect.name in {"postgresql", "sqlite"}:
        _ensure_columns(
            conn,
            "task_states",
            {
                "schedule_type": "VARCHAR(16)",
                "schedule_time": "VARCHAR(5)",
                "interval_minutes": "INTEGER",
                "schedule_start_at": "TIMESTAMP WITH TIME ZONE"
                if conn.dialect.name == "postgresql"
                else "DATETIME",
                "cron_expression": "VARCHAR(128)",
                "cancel_requested": "BOOLEAN NOT NULL DEFAULT FALSE",
                "task_config": "TEXT",
                "result_detail": "TEXT",
                "run_payload": "TEXT",
            },
        )
        _ensure_columns(
            conn,
            "search_source_channels",
            {"last_message_id": "BIGINT"},
        )
        _ensure_columns(
            conn,
            "directed_search_jobs",
            {
                "selected_result_ids": "TEXT",
                "scope": "VARCHAR(16) NOT NULL DEFAULT 'item'",
                "target_episode_id": "VARCHAR(64)",
            },
        )
        _ensure_columns(
            conn,
            "directed_search_results",
            {"coverage_detail": "TEXT"},
        )
        _ensure_columns(
            conn,
            "media_items",
            {
                "tagline": "TEXT",
                "premiere_date": "DATE",
                "genres": "TEXT",
                "countries": "TEXT",
                "studios": "TEXT",
                "rating": "DOUBLE PRECISION"
                if conn.dialect.name == "postgresql"
                else "REAL",
                "vote_count": "INTEGER",
                "runtime_minutes": "INTEGER",
                "certification": "VARCHAR(64)",
                "original_language": "VARCHAR(16)",
                "external_ids": "TEXT",
            },
        )
        _ensure_columns(
            conn,
            "media_sources",
            {"source_channel": "VARCHAR(256)"},
        )
        _ensure_columns(
            conn,
            "media_files",
            {
                "health_status": "VARCHAR(16) NOT NULL DEFAULT 'unknown'",
                "health_detail": "TEXT",
                "health_checked_at": "TIMESTAMP WITH TIME ZONE"
                if conn.dialect.name == "postgresql"
                else "DATETIME",
            },
        )
        _ensure_columns(
            conn,
            "media_episodes",
            {
                "air_date": "DATE",
                "runtime_minutes": "INTEGER",
                "rating": "DOUBLE PRECISION"
                if conn.dialect.name == "postgresql"
                else "REAL",
                "vote_count": "INTEGER",
                "still_path": "VARCHAR(1024)",
                "tmdb_id": "VARCHAR(64)",
            },
        )
    if conn.dialect.name == "postgresql":
        source_rank_exists = conn.scalar(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = 'catalog_targets' "
                "AND column_name = 'source_rank'"
            )
        )
        if source_rank_exists is None:
            conn.execute(
                text(
                    "ALTER TABLE catalog_targets "
                    "ADD COLUMN source_rank INTEGER"
                )
            )
        collection_ranks_exists = conn.scalar(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = 'catalog_targets' "
                "AND column_name = 'collection_ranks'"
            )
        )
        if collection_ranks_exists is None:
            conn.execute(
                text(
                    "ALTER TABLE catalog_targets "
                    "ADD COLUMN collection_ranks TEXT"
                )
            )
    if conn.dialect.name in {"postgresql", "sqlite"}:
        # create_all does not add a new index to an existing table. Keep the
        # Keep the runtime schema safe for existing installations.
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "uq_personal_copies_ready_media_file "
                "ON personal_copies (media_file_id) WHERE status = 'ready'"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_directed_search_jobs_target_episode_id "
                "ON directed_search_jobs (target_episode_id)"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_search_index_entry_id "
                "ON search_index_terms (entry_id)"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_media_episodes_tmdb_id "
                "ON media_episodes (tmdb_id)"
            )
        )
