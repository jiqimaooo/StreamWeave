"""Database models for StreamWeave."""

from __future__ import annotations

from typing import Optional, List

import enum
import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from internal.db.base import Base


def _uuid() -> str:
    return str(uuid.uuid4())


class MediaType(str, enum.Enum):
    movie = "movie"
    tv = "tv"
    anime = "anime"
    documentary = "documentary"


class ItemStatus(str, enum.Enum):
    active = "active"
    inactive = "inactive"
    unmatched = "unmatched"
    invalid = "invalid"


class SourceStatus(str, enum.Enum):
    available = "available"
    invalid = "invalid"
    unknown = "unknown"


class CopyStatus(str, enum.Enum):
    ready = "ready"
    missing = "missing"
    verifying = "verifying"


class JobStatus(str, enum.Enum):
    pending = "pending"
    running = "running"
    success = "success"
    failed = "failed"
    cancelled = "cancelled"


class PlaybackStatus(str, enum.Enum):
    requested = "requested"
    redirect = "redirect"
    waiting = "waiting"
    failed = "failed"
    timeout = "timeout"


class CatalogTargetStatus(str, enum.Enum):
    pending = "pending"
    not_found = "not_found"
    matched = "matched"
    skipped = "skipped"


class DirectedSearchJobStatus(str, enum.Enum):
    queued = "queued"
    running = "running"
    success = "success"
    failed = "failed"
    cancelled = "cancelled"
    expired = "expired"
    partial = "partial"
    interrupted = "interrupted"


class DirectedSearchResultStatus(str, enum.Enum):
    verified = "verified"
    invalid = "invalid"
    unconfirmed = "unconfirmed"
    applied = "applied"


class AnimeMatchStatus(str, enum.Enum):
    pending = "pending"
    matched = "matched"
    unmatched = "unmatched"


class MediaItem(Base):
    __tablename__ = "media_items"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    media_type: Mapped[MediaType] = mapped_column(Enum(MediaType), index=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    original_title: Mapped[Optional[str]] = mapped_column(String(512))
    year: Mapped[Optional[int]] = mapped_column(Integer)
    overview: Mapped[Optional[str]] = mapped_column(Text)
    tagline: Mapped[Optional[str]] = mapped_column(Text)
    premiere_date: Mapped[Optional[date]] = mapped_column(Date)
    genres: Mapped[Optional[str]] = mapped_column(Text)  # JSON list
    countries: Mapped[Optional[str]] = mapped_column(Text)  # JSON list
    studios: Mapped[Optional[str]] = mapped_column(Text)  # JSON list
    rating: Mapped[Optional[float]] = mapped_column(Float)
    vote_count: Mapped[Optional[int]] = mapped_column(Integer)
    runtime_minutes: Mapped[Optional[int]] = mapped_column(Integer)
    certification: Mapped[Optional[str]] = mapped_column(String(64))
    original_language: Mapped[Optional[str]] = mapped_column(String(16))
    external_ids: Mapped[Optional[str]] = mapped_column(Text)  # JSON object
    poster_path: Mapped[Optional[str]] = mapped_column(String(1024))
    backdrop_path: Mapped[Optional[str]] = mapped_column(String(1024))
    tmdb_id: Mapped[Optional[str]] = mapped_column(String(64))
    status: Mapped[ItemStatus] = mapped_column(
        Enum(ItemStatus), default=ItemStatus.active, index=True
    )
    demo_data: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    extra_meta: Mapped[Optional[str]] = mapped_column(Text)  # JSON string
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    episodes: Mapped[List[MediaEpisode]] = relationship(back_populates="media_item")
    files: Mapped[List[MediaFile]] = relationship(back_populates="media_item")
    credits: Mapped[List[MediaCredit]] = relationship(
        back_populates="media_item", cascade="all, delete-orphan"
    )


class CatalogTarget(Base):
    """Metadata-only target waiting for a verified Quark resource."""

    __tablename__ = "catalog_targets"
    __table_args__ = (
        UniqueConstraint("media_type", "tmdb_id", name="uq_catalog_target_tmdb"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    source: Mapped[str] = mapped_column(String(64), default="manual", index=True)
    source_rank: Mapped[Optional[int]] = mapped_column(Integer)
    collection_ranks: Mapped[Optional[str]] = mapped_column(Text)
    media_type: Mapped[MediaType] = mapped_column(Enum(MediaType), index=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    year: Mapped[Optional[int]] = mapped_column(Integer)
    tmdb_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[CatalogTargetStatus] = mapped_column(
        Enum(CatalogTargetStatus), default=CatalogTargetStatus.pending, index=True
    )
    search_attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_searched_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    next_search_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), index=True
    )
    matched_media_item_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("media_items.id", ondelete="SET NULL"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class WatchlistEntry(Base):
    """A user subscription to the existing catalog supplement queue."""

    __tablename__ = "watchlist_entries"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    target_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("catalog_targets.id", ondelete="CASCADE"), unique=True
    )
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    last_notified_item_id: Mapped[Optional[str]] = mapped_column(String(64))
    last_requested_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DoubanWishBinding(Base):
    """Per-Emby-user Douban 'wish' account binding and isolated BoxSet state."""

    __tablename__ = "douban_wish_bindings"
    __table_args__ = (
        UniqueConstraint("emby_user_id", name="uq_douban_wish_binding_emby_user"),
        Index("ix_douban_wish_bindings_douban_user", "douban_user_id"),
        Index("ix_douban_wish_bindings_collection", "emby_collection_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    emby_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    emby_user_name: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    douban_user_id: Mapped[Optional[str]] = mapped_column(String(128))
    douban_nickname: Mapped[Optional[str]] = mapped_column(String(256))
    douban_cookie_encrypted: Mapped[Optional[str]] = mapped_column(Text)
    emby_collection_id: Mapped[Optional[str]] = mapped_column(String(64))
    emby_collection_name: Mapped[Optional[str]] = mapped_column(String(256))
    auto_subscribe: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true")
    )
    sync_removals: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true")
    )
    max_items: Mapped[int] = mapped_column(Integer, default=500, server_default="500")
    last_sync_status: Mapped[Optional[str]] = mapped_column(String(32))
    last_sync_channel: Mapped[Optional[str]] = mapped_column(String(32))
    last_sync_error: Mapped[Optional[str]] = mapped_column(Text)
    last_sync_warnings: Mapped[Optional[str]] = mapped_column(Text)  # JSON list
    last_sync_summary: Mapped[Optional[str]] = mapped_column(Text)  # JSON dict
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class DoubanWishItem(Base):
    """Synced Douban personal 'wish' entry with cached TMDB and Emby collection state."""

    __tablename__ = "douban_wish_items"
    __table_args__ = (
        UniqueConstraint(
            "emby_user_id",
            "douban_user_id",
            "douban_id",
            name="uq_douban_wish_emby_user_subject",
        ),
        Index("ix_douban_wish_user_status", "douban_user_id", "status"),
        Index("ix_douban_wish_emby_status", "emby_user_id", "status"),
        Index("ix_douban_wish_tmdb", "media_type", "tmdb_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    emby_user_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default="", server_default="", index=True
    )
    douban_user_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    douban_id: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    original_title: Mapped[Optional[str]] = mapped_column(String(512))
    year: Mapped[Optional[int]] = mapped_column(Integer)
    douban_type: Mapped[str] = mapped_column(String(16), default="unknown")
    douban_url: Mapped[Optional[str]] = mapped_column(String(1024))
    poster_url: Mapped[Optional[str]] = mapped_column(String(1024))
    wish_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)

    tmdb_id: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    media_type: Mapped[Optional[MediaType]] = mapped_column(Enum(MediaType))
    match_status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    match_error: Mapped[Optional[str]] = mapped_column(Text)
    match_attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_match_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    media_item_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("media_items.id", ondelete="SET NULL"), index=True
    )
    watchlist_entry_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("watchlist_entries.id", ondelete="SET NULL"), index=True
    )
    managed_watchlist: Mapped[bool] = mapped_column(Boolean, default=False)
    emby_item_id: Mapped[Optional[str]] = mapped_column(String(64))
    in_emby_collection: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    emby_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    removed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class DoubanChartEntry(Base):
    """Cached Douban curated chart/genre ranking item and TMDB/library mapping."""

    __tablename__ = "douban_chart_entries"
    __table_args__ = (
        UniqueConstraint("chart_key", "douban_id", name="uq_douban_chart_entry_subject"),
        Index("ix_douban_chart_key_rank", "chart_key", "rank"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    chart_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    douban_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    year: Mapped[Optional[int]] = mapped_column(Integer)
    rating: Mapped[Optional[float]] = mapped_column(Float)
    media_type: Mapped[MediaType] = mapped_column(Enum(MediaType), nullable=False)
    tmdb_id: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    media_item_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("media_items.id", ondelete="SET NULL"), index=True
    )
    poster_url: Mapped[Optional[str]] = mapped_column(String(1024))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ResourceRejection(Base):
    """A title-specific rejection; it does not invalidate the share globally."""

    __tablename__ = "resource_rejections"
    __table_args__ = (
        UniqueConstraint("media_type", "tmdb_id", "share_url", name="uq_resource_rejection_identity"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    media_type: Mapped[MediaType] = mapped_column(Enum(MediaType))
    tmdb_id: Mapped[str] = mapped_column(String(64))
    share_url: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Incident(Base):
    """Deduplicated, actionable operational issue and its delivery state."""

    __tablename__ = "incidents"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    dedup_key: Mapped[str] = mapped_column(String(256), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(64), index=True)
    severity: Mapped[str] = mapped_column(String(16), default="error")
    title: Mapped[str] = mapped_column(String(512))
    message: Mapped[str] = mapped_column(Text)
    context: Mapped[str] = mapped_column(Text, default="{}")
    action_path: Mapped[Optional[str]] = mapped_column(String(1024))
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    occurrences: Mapped[int] = mapped_column(Integer, default=1)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    notification_status: Mapped[str] = mapped_column(String(16), default="disabled")
    notification_attempts: Mapped[int] = mapped_column(Integer, default=0)
    notification_error: Mapped[Optional[str]] = mapped_column(Text)
    next_notification_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class PlaybackRepairJob(Base):
    """One durable repair per playback entry, independent of bulk task pauses."""

    __tablename__ = "playback_repair_jobs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    media_file_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("media_files.id", ondelete="CASCADE"), unique=True
    )
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    phase: Mapped[str] = mapped_column(String(16), default="current")
    search_job_id: Mapped[Optional[str]] = mapped_column(String(64))
    staged_file_id: Mapped[Optional[str]] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    run_owner: Mapped[Optional[str]] = mapped_column(String(128))
    error: Mapped[Optional[str]] = mapped_column(Text)
    result: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class DirectedSearchJob(Base):
    """A user initiated, non-scheduled search that has no catalog side effects."""

    __tablename__ = "directed_search_jobs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    # NULL 表示"自动识别"：由用户在确认媒体条目时定型（见 select-media）。
    media_type: Mapped[Optional[MediaType]] = mapped_column(Enum(MediaType), index=True)
    year: Mapped[Optional[int]] = mapped_column(Integer)
    media_item_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("media_items.id", ondelete="SET NULL"), index=True
    )
    mode: Mapped[str] = mapped_column(String(16), default="new")
    # ``item`` keeps the existing whole-title workflow. ``episode`` limits
    # discovery and application to one already known TV/anime episode.
    scope: Mapped[str] = mapped_column(String(16), default="item")
    target_episode_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("media_episodes.id", ondelete="SET NULL"), index=True
    )
    tmdb_id: Mapped[Optional[str]] = mapped_column(String(64))
    anilist_id: Mapped[Optional[str]] = mapped_column(String(64))
    status: Mapped[DirectedSearchJobStatus] = mapped_column(
        Enum(DirectedSearchJobStatus), default=DirectedSearchJobStatus.queued, index=True
    )
    phase: Mapped[str] = mapped_column(String(128), default="排队等待")
    completed: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[Optional[str]] = mapped_column(Text)
    metadata_candidates: Mapped[Optional[str]] = mapped_column(Text)
    selected_result_id: Mapped[Optional[str]] = mapped_column(String(64))
    selected_result_ids: Mapped[Optional[str]] = mapped_column(Text)
    confirmation_token: Mapped[Optional[str]] = mapped_column(String(128))
    run_owner: Mapped[Optional[str]] = mapped_column(String(128))
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    results: Mapped[List[DirectedSearchResult]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )


class DirectedSearchApplication(Base):
    """Durable, confirmed application with resumable publication stages."""

    __tablename__ = "directed_search_applications"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    job_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("directed_search_jobs.id", ondelete="CASCADE"), index=True
    )
    confirmation_hash: Mapped[str] = mapped_column(String(64), unique=True)
    target_key: Mapped[str] = mapped_column(String(256))
    active_key: Mapped[Optional[str]] = mapped_column(String(256), unique=True)
    result_ids: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    run_owner: Mapped[Optional[str]] = mapped_column(String(64))
    phase: Mapped[str] = mapped_column(String(32), default="prepare")
    state: Mapped[str] = mapped_column(Text, default="{}")
    result: Mapped[Optional[str]] = mapped_column(Text)
    error: Mapped[Optional[str]] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class DirectedSearchResult(Base):
    """Read-only candidate details until the user explicitly applies one."""

    __tablename__ = "directed_search_results"
    __table_args__ = (
        UniqueConstraint("job_id", "share_url", "share_file_id", name="uq_directed_search_candidate"),
        Index("ix_directed_search_result_job_status", "job_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    job_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("directed_search_jobs.id", ondelete="CASCADE"), index=True
    )
    share_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    source_channel: Mapped[Optional[str]] = mapped_column(String(256))
    candidate_title: Mapped[str] = mapped_column(String(512), nullable=False)
    share_id: Mapped[Optional[str]] = mapped_column(String(256))
    share_file_id: Mapped[str] = mapped_column(String(256), default="")
    share_parent_id: Mapped[Optional[str]] = mapped_column(String(256))
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    relative_path: Mapped[Optional[str]] = mapped_column(String(2048))
    file_size: Mapped[Optional[int]] = mapped_column(BigInteger)
    parsed_specs: Mapped[Optional[str]] = mapped_column(Text)
    probe_status: Mapped[str] = mapped_column(String(32), default="not_requested")
    probe_data: Mapped[Optional[str]] = mapped_column(Text)
    semantic_score: Mapped[float] = mapped_column(Float, default=0)
    episode_map: Mapped[Optional[str]] = mapped_column(Text)
    coverage_status: Mapped[str] = mapped_column(String(32), default="unknown")
    coverage_detail: Mapped[Optional[str]] = mapped_column(Text)
    status: Mapped[DirectedSearchResultStatus] = mapped_column(
        Enum(DirectedSearchResultStatus), default=DirectedSearchResultStatus.unconfirmed, index=True
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    job: Mapped[DirectedSearchJob] = relationship(back_populates="results")


class AnimeCandidate(Base):
    """A bounded AniList candidate, independent from playable media sources."""

    __tablename__ = "anime_candidates"

    anilist_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    aliases: Mapped[Optional[str]] = mapped_column(Text)  # JSON list
    season: Mapped[Optional[str]] = mapped_column(String(16))
    season_year: Mapped[Optional[int]] = mapped_column(Integer)
    airing_status: Mapped[Optional[str]] = mapped_column(String(32))
    score: Mapped[Optional[int]] = mapped_column(Integer)
    popularity: Mapped[int] = mapped_column(Integer, default=0)
    media_format: Mapped[Optional[str]] = mapped_column(String(16))
    episode_count: Mapped[Optional[int]] = mapped_column(Integer)
    country_of_origin: Mapped[Optional[str]] = mapped_column(String(8))
    collections: Mapped[Optional[str]] = mapped_column(Text)  # JSON rank mapping
    tmdb_id: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    match_status: Mapped[AnimeMatchStatus] = mapped_column(
        Enum(AnimeMatchStatus), default=AnimeMatchStatus.pending, index=True
    )
    match_error: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SearchIndexEntry(Base):
    """Locally cached public-search result used before live source queries."""

    __tablename__ = "search_index_entries"
    __table_args__ = (
        UniqueConstraint("share_url", name="uq_search_index_share_url"),
        Index("ix_search_index_channel_message", "source_channel", "message_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    share_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    raw_title: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_text: Mapped[str] = mapped_column(String(1024), nullable=False)
    year: Mapped[Optional[int]] = mapped_column(Integer, index=True)
    quality_score: Mapped[int] = mapped_column(Integer, default=0, index=True)
    source_channel: Mapped[Optional[str]] = mapped_column(String(128), index=True)
    message_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(32), default="available", index=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    last_verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    terms: Mapped[List[SearchIndexTerm]] = relationship(
        back_populates="entry", cascade="all, delete-orphan"
    )


class SearchIndexTerm(Base):
    """Compact character n-gram inverted index for Chinese and Latin titles."""

    __tablename__ = "search_index_terms"
    __table_args__ = (
        Index("ix_search_index_term", "term"),
        Index("ix_search_index_entry_id", "entry_id"),
    )

    term: Mapped[str] = mapped_column(String(16), primary_key=True)
    entry_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("search_index_entries.id", ondelete="CASCADE"),
        primary_key=True,
    )

    entry: Mapped[SearchIndexEntry] = relationship(back_populates="terms")


class SearchSourceConfig(Base):
    """Selected search-source provider and its last synchronization state."""

    __tablename__ = "search_source_configs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default="default")
    provider: Mapped[str] = mapped_column(String(32), default="pansou", index=True)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_sync_error: Mapped[Optional[str]] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SearchSourceChannel(Base):
    """A configurable Telegram channel with persisted crawl-health metrics."""

    __tablename__ = "search_source_channels"
    __table_args__ = (
        UniqueConstraint("provider", "channel_id", name="uq_search_source_provider_channel"),
        Index("ix_search_source_provider_health", "provider", "enabled", "health_score"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    provider: Mapped[str] = mapped_column(String(32), index=True)
    channel_id: Mapped[str] = mapped_column(String(128), index=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    health_status: Mapped[str] = mapped_column(String(32), default="unknown", index=True)
    health_score: Mapped[int] = mapped_column(Integer, default=0, index=True)
    fetch_count: Mapped[int] = mapped_column(Integer, default=0)
    success_count: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    quark_links_found: Mapped[int] = mapped_column(Integer, default=0)
    average_latency_ms: Mapped[Optional[int]] = mapped_column(Integer)
    last_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_post_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_message_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class MediaEpisode(Base):
    __tablename__ = "media_episodes"
    __table_args__ = (
        UniqueConstraint(
            "media_item_id", "season_number", "episode_number", name="uq_episode"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    media_item_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("media_items.id", ondelete="CASCADE"), index=True
    )
    season_number: Mapped[int] = mapped_column(Integer, nullable=False)
    episode_number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[Optional[str]] = mapped_column(String(512))
    overview: Mapped[Optional[str]] = mapped_column(Text)
    air_date: Mapped[Optional[date]] = mapped_column(Date)
    runtime_minutes: Mapped[Optional[int]] = mapped_column(Integer)
    rating: Mapped[Optional[float]] = mapped_column(Float)
    vote_count: Mapped[Optional[int]] = mapped_column(Integer)
    still_path: Mapped[Optional[str]] = mapped_column(String(1024))
    tmdb_id: Mapped[Optional[str]] = mapped_column(String(64), index=True)

    media_item: Mapped[MediaItem] = relationship(back_populates="episodes")
    files: Mapped[List[MediaFile]] = relationship(back_populates="episode")
    credits: Mapped[List[MediaCredit]] = relationship(
        back_populates="episode", cascade="all, delete-orphan"
    )


class MediaPerson(Base):
    """A TMDB person reused by item- and episode-level credits."""

    __tablename__ = "media_people"

    tmdb_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    original_name: Mapped[Optional[str]] = mapped_column(String(512))
    profile_path: Mapped[Optional[str]] = mapped_column(String(1024))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    credits: Mapped[List[MediaCredit]] = relationship(back_populates="person")


class MediaCredit(Base):
    """A cast/crew association owned by exactly one item or episode."""

    __tablename__ = "media_credits"
    __table_args__ = (
        CheckConstraint(
            "(media_item_id IS NOT NULL AND episode_id IS NULL) OR "
            "(media_item_id IS NULL AND episode_id IS NOT NULL)",
            name="ck_media_credit_single_owner",
        ),
        Index("ix_media_credit_item_type", "media_item_id", "credit_type"),
        Index("ix_media_credit_episode_type", "episode_id", "credit_type"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    media_item_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("media_items.id", ondelete="CASCADE"), index=True
    )
    episode_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("media_episodes.id", ondelete="CASCADE"), index=True
    )
    person_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("media_people.tmdb_id", ondelete="CASCADE"), index=True
    )
    credit_type: Mapped[str] = mapped_column(String(32), nullable=False)
    # TMDB may join multiple segment characters into one value.  Keep this
    # unbounded so a long but valid character list cannot abort metadata sync.
    role_name: Mapped[Optional[str]] = mapped_column(Text)
    display_order: Mapped[int] = mapped_column(Integer, default=0)

    media_item: Mapped[Optional[MediaItem]] = relationship(back_populates="credits")
    episode: Mapped[Optional[MediaEpisode]] = relationship(back_populates="credits")
    person: Mapped[MediaPerson] = relationship(back_populates="credits")


class MediaFile(Base):
    __tablename__ = "media_files"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    media_item_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("media_items.id", ondelete="CASCADE"), index=True
    )
    episode_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("media_episodes.id", ondelete="SET NULL"), index=True
    )
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    logical_path: Mapped[Optional[str]] = mapped_column(String(1024))
    file_size: Mapped[Optional[int]] = mapped_column(BigInteger)
    resolution: Mapped[Optional[str]] = mapped_column(String(32))
    codec: Mapped[Optional[str]] = mapped_column(String(64))
    hdr_type: Mapped[Optional[str]] = mapped_column(String(32))
    health_status: Mapped[str] = mapped_column(String(16), default="unknown")
    health_detail: Mapped[Optional[str]] = mapped_column(Text)
    health_checked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    status: Mapped[ItemStatus] = mapped_column(
        Enum(ItemStatus), default=ItemStatus.active, index=True
    )
    demo_data: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    media_item: Mapped[MediaItem] = relationship(back_populates="files")
    episode: Mapped[Optional[MediaEpisode]] = relationship(back_populates="files")
    sources: Mapped[List[MediaSource]] = relationship(back_populates="media_file")
    copies: Mapped[List[PersonalCopy]] = relationship(back_populates="media_file")


class MediaSource(Base):
    __tablename__ = "media_sources"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    media_file_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("media_files.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[str] = mapped_column(String(64), default="quark")
    source_channel: Mapped[Optional[str]] = mapped_column(String(256))
    share_url: Mapped[Optional[str]] = mapped_column(String(2048))
    share_id: Mapped[Optional[str]] = mapped_column(String(256))
    share_file_id: Mapped[Optional[str]] = mapped_column(String(256))
    share_parent_id: Mapped[Optional[str]] = mapped_column(String(256))
    share_password: Mapped[Optional[str]] = mapped_column(String(128))
    priority: Mapped[int] = mapped_column(Integer, default=100)
    status: Mapped[SourceStatus] = mapped_column(
        Enum(SourceStatus), default=SourceStatus.available
    )
    demo_data: Mapped[bool] = mapped_column(Boolean, default=False)

    media_file: Mapped[MediaFile] = relationship(back_populates="sources")


class PersonalCopy(Base):
    __tablename__ = "personal_copies"
    __table_args__ = (
        Index(
            "uq_personal_copies_ready_media_file",
            "media_file_id",
            unique=True,
            postgresql_where=text("status = 'ready'"),
            sqlite_where=text("status = 'ready'"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    media_file_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("media_files.id", ondelete="CASCADE"), index=True
    )
    source_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("media_sources.id", ondelete="SET NULL")
    )
    quark_file_id: Mapped[str] = mapped_column(String(256), nullable=False)
    cleanup_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    quark_parent_id: Mapped[Optional[str]] = mapped_column(String(256))
    quark_path: Mapped[Optional[str]] = mapped_column(String(1024))
    fingerprint: Mapped[Optional[str]] = mapped_column(String(256), index=True)
    file_size: Mapped[Optional[int]] = mapped_column(BigInteger)
    status: Mapped[CopyStatus] = mapped_column(
        Enum(CopyStatus), default=CopyStatus.ready
    )
    last_verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_played_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    media_file: Mapped[MediaFile] = relationship(back_populates="copies")


class TransferJob(Base):
    __tablename__ = "transfer_jobs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    media_file_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("media_files.id", ondelete="CASCADE"), index=True
    )
    source_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("media_sources.id", ondelete="SET NULL")
    )
    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus), default=JobStatus.pending, index=True
    )
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    error_code: Mapped[Optional[str]] = mapped_column(String(64))
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    target_file_id: Mapped[Optional[str]] = mapped_column(String(256))
    target_path: Mapped[Optional[str]] = mapped_column(String(1024))
    external_transfer_id: Mapped[Optional[str]] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class PlaybackLog(Base):
    __tablename__ = "playback_logs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    media_file_id: Mapped[str] = mapped_column(String(64), index=True)
    transfer_job_id: Mapped[Optional[str]] = mapped_column(String(64))
    status: Mapped[PlaybackStatus] = mapped_column(Enum(PlaybackStatus))
    client_ip: Mapped[Optional[str]] = mapped_column(String(64))
    message: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SystemSetting(Base):
    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[Optional[str]] = mapped_column(Text)
    is_secret: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class TaskState(Base):
    __tablename__ = "task_states"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    label: Mapped[str] = mapped_column(String(128), nullable=False)
    schedule_type: Mapped[Optional[str]] = mapped_column(String(16))
    schedule_time: Mapped[Optional[str]] = mapped_column(String(5))
    interval_minutes: Mapped[Optional[int]] = mapped_column(Integer)
    schedule_start_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    cron_expression: Mapped[Optional[str]] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(32), default="idle", index=True)
    phase: Mapped[Optional[str]] = mapped_column(String(256))
    completed: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    success_count: Mapped[int] = mapped_column(Integer, default=0)
    failure_count: Mapped[int] = mapped_column(Integer, default=0)
    rate_per_hour: Mapped[Optional[int]] = mapped_column(Integer)
    eta_seconds: Mapped[Optional[int]] = mapped_column(Integer)
    rate_samples: Mapped[Optional[str]] = mapped_column(Text)
    task_config: Mapped[Optional[str]] = mapped_column(Text)
    result_detail: Mapped[Optional[str]] = mapped_column(Text)
    run_payload: Mapped[Optional[str]] = mapped_column(Text)
    run_owner: Mapped[Optional[str]] = mapped_column(String(128))
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    paused: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    run_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    retry_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    last_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    next_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SystemEvent(Base):
    __tablename__ = "system_events"
    __table_args__ = (
        Index("ix_system_events_created_level", "created_at", "level"),
        Index("ix_system_events_task_created", "task_key", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    level: Mapped[str] = mapped_column(String(16), default="info", index=True)
    module: Mapped[str] = mapped_column(String(64), index=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    task_key: Mapped[Optional[str]] = mapped_column(String(128), index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    actor: Mapped[Optional[str]] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(128))
    detail: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AdminUser(Base):
    __tablename__ = "admin_users"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    username: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
