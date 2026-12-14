"""
SQLAlchemy ORM models for the Modular File Manager Application.

All models follow enterprise standards:
- UTC timezone-aware timestamps
- Proper foreign key relationships with cascades
- Indexed columns for query optimization
- Type hints for all fields
"""

from datetime import datetime, timezone
from enum import Enum as PyEnum
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    JSON,
)
from sqlalchemy.orm import DeclarativeBase, relationship
from sqlalchemy.sql import func, text


class Base(DeclarativeBase):
    """Base class for all ORM models."""
    pass


class UserRole(str, PyEnum):
    """User role enumeration for RBAC: USER < MANAGER < ADMIN."""
    ADMIN = "ADMIN"
    MANAGER = "MANAGER"  # USER plus the manager view (history, reports); set by admins only
    USER = "USER"


class WorkerStatus(str, PyEnum):
    """Worker status enumeration."""
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"  # set by an administrator only
    PENDING = "PENDING"
    OFFLINE = "OFFLINE"  # missed heartbeats; returns to ACTIVE on check-in


class OperationType(str, PyEnum):
    """File operation types."""
    COPY = "COPY"
    MOVE = "MOVE"
    DELETE = "DELETE"
    MKDIR = "MKDIR"
    PUSH = "PUSH"  # Copy to pathB + archive to pathC
    PULL = "PULL"  # Revert from pathB to original location
    UPDATE = "UPDATE"  # In-place rename/replace/add/delete inside an already-pushed catalog
    REPLACE = "REPLACE"  # Whole contents of a published catalog swapped for a Path A folder, old files backed up


class OperationStatus(str, PyEnum):
    """Operation execution status."""
    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    ROLLED_BACK = "ROLLED_BACK"


class CommandStatus(str, PyEnum):
    """Worker command execution status."""
    PENDING = "PENDING"
    SENT = "SENT"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"


class User(Base):
    """
    User model for authentication and authorization.

    Passwords are stored as Argon2 hashes. Role-based access control
    determines what operations users can perform.

    PolkaSQL auth users: Users authenticated via PolkaSQL/Sybase RFM_Auth API
    are created automatically with is_polka_auth=True and polka_user_id set.
    Their passwords are verified against the PolkaSQL API on each login.
    """
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(100), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    role = Column(Enum(UserRole), nullable=False, default=UserRole.USER)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    is_active = Column(Boolean, nullable=False, default=True)

    # PolkaSQL/Sybase authentication fields
    is_polka_auth = Column(Boolean, nullable=False, default=False, index=True)
    polka_user_id = Column(Integer, nullable=True, index=True)  # PolkaSQL worker ID (workers.indeks)

    # Relationships
    sessions = relationship(
        "Session",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    operations = relationship(
        "Operation",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    audit_logs = relationship(
        "AuditLog",
        back_populates="user",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<User(id={self.id}, username='{self.username}', role={self.role.value})>"


class Session(Base):
    """
    Session model for token-based authentication.

    HS256 signed tokens. Lifetime comes from the ``session_lifetime_days`` /
    ``session_remember_me_days`` config (see api.middleware.auth).
    """
    __tablename__ = "sessions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token = Column(String(512), unique=True, nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(Text, nullable=True)
    # Opened with "Remember me" (never for an admin)
    remember_me = Column(Boolean, nullable=False, default=False, server_default="false")
    # Last time the password was typed in this session (login or confirmation)
    reauthenticated_at = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    user = relationship("User", back_populates="sessions")

    def __repr__(self) -> str:
        return f"<Session(id={self.id}, user_id={self.user_id}, expires_at={self.expires_at})>"

    @property
    def is_expired(self) -> bool:
        """Check if session has expired."""
        return datetime.now(timezone.utc) > self.expires_at


class Worker(Base):
    """
    Worker model representing Windows service workers.

    Each worker has path prefixes for paths A, B, and C (archive), and uses
    public key authentication for secure communication.
    """
    __tablename__ = "workers"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), unique=True, nullable=False, index=True)
    hostname = Column(String(255), nullable=True)

    # Path prefixes for dual-pane operations and archive
    path_a_prefix = Column(String(500), nullable=True)
    path_b_prefix = Column(String(500), nullable=True)
    path_c_prefix = Column(String(500), nullable=True)

    # Public key for authentication (PEM format)
    public_key = Column(Text, nullable=False)

    status = Column(
        Enum(WorkerStatus),
        nullable=False,
        default=WorkerStatus.PENDING,
        index=True,
    )

    # Worker metadata
    version = Column(String(50), nullable=True)
    last_heartbeat = Column(DateTime(timezone=True), nullable=True, index=True)

    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    # Relationships
    operations = relationship(
        "Operation",
        secondary="operation_workers",
        back_populates="workers",
    )

    def __repr__(self) -> str:
        return f"<Worker(id={self.id}, name='{self.name}', status={self.status.value})>"


class WorkerCommand(Base):
    """
    Worker command model for pull-based command distribution.

    Commands are created by the API and polled by workers.
    Workers execute commands and report results back via response endpoint.
    """
    __tablename__ = "worker_commands"

    id = Column(Integer, primary_key=True, index=True)
    worker_id = Column(
        Integer,
        ForeignKey("workers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    operation_id = Column(
        Integer,
        ForeignKey("operations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    # Command details
    command = Column(String(50), nullable=False)  # copy, move, delete, mkdir, list, search, etc.
    source_path = Column(Text, nullable=True)
    dest_path = Column(Text, nullable=True)
    params_json = Column(JSON, nullable=True)  # Additional parameters

    # Status tracking
    status = Column(
        Enum(CommandStatus),
        nullable=False,
        default=CommandStatus.PENDING,
        index=True,
    )

    # Timing
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )
    sent_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    # Response data
    response_status = Column(String(20), nullable=True)  # success, failed, error
    response_message = Column(Text, nullable=True)
    response_data = Column(JSON, nullable=True)  # File count, size, error details, etc.
    error_msg = Column(Text, nullable=True)

    # Timeout management
    timeout_seconds = Column(Integer, nullable=False, default=300)  # 5 minutes default

    # Relationships
    worker = relationship("Worker")
    operation = relationship("Operation")

    # Indexes for polling queries
    __table_args__ = (
        Index("ix_worker_commands_worker_status", "worker_id", "status"),
        Index("ix_worker_commands_created_at", "created_at"),
    )

    def __repr__(self) -> str:
        return f"<WorkerCommand(id={self.id}, worker_id={self.worker_id}, command='{self.command}', status={self.status.value})>"


class Operation(Base):
    """
    Operation model tracking all file operations.

    Complete audit trail with user, workers, paths, status, and timing.
    Supports rollback and multi-worker coordination.
    """
    __tablename__ = "operations"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # Operation details
    type = Column(Enum(OperationType), nullable=False, index=True)
    source_path = Column(Text, nullable=False)
    dest_path = Column(Text, nullable=True)
    original_path = Column(Text, nullable=True)  # Original location for PULL operations
    archive_path = Column(Text, nullable=True)  # Archive location for PUSH operations

    # Status tracking
    status = Column(
        Enum(OperationStatus),
        nullable=False,
        default=OperationStatus.PENDING,
        index=True,
    )

    # Timing
    started_at = Column(DateTime(timezone=True), nullable=True, index=True)
    completed_at = Column(DateTime(timezone=True), nullable=True, index=True)

    # Error handling
    error_msg = Column(Text, nullable=True)
    rollback_operation_id = Column(
        Integer,
        ForeignKey("operations.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Additional metadata
    file_count = Column(Integer, nullable=True)
    total_size_bytes = Column(Integer, nullable=True)
    params_json = Column(JSON, nullable=True)

    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    # Relationships
    user = relationship("User", back_populates="operations")
    workers = relationship(
        "Worker",
        secondary="operation_workers",
        back_populates="operations",
    )
    audit_logs = relationship(
        "AuditLog",
        back_populates="operation",
        cascade="all, delete-orphan",
    )
    rollback_of = relationship(
        "Operation",
        remote_side=[id],
        foreign_keys=[rollback_operation_id],
    )

    # Indexes for common queries
    __table_args__ = (
        Index("ix_operations_user_status", "user_id", "status"),
        Index("ix_operations_created_at", "created_at"),
    )

    def __repr__(self) -> str:
        return f"<Operation(id={self.id}, type={self.type.value}, status={self.status.value})>"


class OperationWorker(Base):
    """
    Association table linking operations to workers.

    Supports multi-worker operations where multiple workers must
    coordinate to complete a single operation.
    """
    __tablename__ = "operation_workers"

    operation_id = Column(
        Integer,
        ForeignKey("operations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    worker_id = Column(
        Integer,
        ForeignKey("workers.id", ondelete="CASCADE"),
        primary_key=True,
    )

    # Worker-specific status
    worker_status = Column(
        Enum(OperationStatus),
        nullable=False,
        default=OperationStatus.PENDING,
    )
    worker_started_at = Column(DateTime(timezone=True), nullable=True)
    worker_completed_at = Column(DateTime(timezone=True), nullable=True)
    worker_error_msg = Column(Text, nullable=True)

    def __repr__(self) -> str:
        return f"<OperationWorker(op={self.operation_id}, worker={self.worker_id}, status={self.worker_status.value})>"


class AuditLog(Base):
    """
    Immutable audit log for all system actions.

    Every operation, authentication event, and configuration change
    is logged with full context for compliance and debugging.
    """
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    operation_id = Column(
        Integer,
        ForeignKey("operations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Event details
    action = Column(String(100), nullable=False, index=True)
    details_json = Column(JSON, nullable=True)

    # External API logging
    remote_api_sent = Column(Boolean, nullable=False, default=False)
    remote_api_sent_at = Column(DateTime(timezone=True), nullable=True)

    # Context
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(Text, nullable=True)

    timestamp = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )

    # Relationships
    user = relationship("User", back_populates="audit_logs")
    operation = relationship("Operation", back_populates="audit_logs")

    # Indexes for queries
    __table_args__ = (
        Index("ix_audit_logs_user_timestamp", "user_id", "timestamp"),
        Index("ix_audit_logs_action_timestamp", "action", "timestamp"),
    )

    def __repr__(self) -> str:
        return f"<AuditLog(id={self.id}, action='{self.action}', timestamp={self.timestamp})>"


class ConfigType(str, PyEnum):
    """Configuration value type enumeration."""
    STRING = "STRING"
    INT = "INT"
    JSON = "JSON"
    BOOLEAN = "BOOLEAN"


class Config(Base):
    """
    Configuration table for runtime parameters.

    All magic strings and tuneable parameters are stored here.
    Supports different value types with proper type casting.
    """
    __tablename__ = "config"

    key = Column(String(200), primary_key=True)
    value = Column(Text, nullable=False)
    type = Column(
        Enum(ConfigType),
        nullable=False,
        default=ConfigType.STRING,
    )
    description = Column(Text, nullable=True)

    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    def __repr__(self) -> str:
        return f"<Config(key='{self.key}', value='{self.value}', type={self.type.value})>"

    def get_typed_value(self):
        """Return value cast to the appropriate type."""
        if self.type == ConfigType.INT:
            return int(self.value)
        elif self.type == ConfigType.BOOLEAN:
            return self.value.lower() in ("true", "1", "yes")
        elif self.type == ConfigType.JSON:
            import json
            return json.loads(self.value)
        else:
            return self.value


class UserPreferences(Base):
    """
    User preferences for UI customization and behavior.

    Stores individual user settings like last visited paths,
    UI layout preferences, filters, etc.
    """
    __tablename__ = "user_preferences"

    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )

    # UI Preferences
    remember_last_paths = Column(Boolean, nullable=False, default=True)
    last_path_a = Column(String(1000), nullable=True)
    last_path_b = Column(String(1000), nullable=True)

    # Layout preferences
    ui_theme = Column(String(50), nullable=False, default="system")  # system, light, dark
    ui_language = Column(String(10), nullable=False, default="auto")  # "auto" or locale codes like "en-US", "pl-PL"
    pane_layout = Column(String(50), nullable=False, default="horizontal")  # horizontal, vertical

    # Additional settings (JSON for flexibility)
    custom_settings = Column(JSON, nullable=True)

    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    # Relationships
    user = relationship("User", backref="preferences")

    def __repr__(self) -> str:
        return f"<UserPreferences(user_id={self.user_id}, theme='{self.ui_theme}')>"


class UpdateUpload(Base):
    """
    A file uploaded through the WebUI for an UPDATE (replace or add).

    The bytes live on the API host under ``update_upload_dir/<id>``; the worker
    downloads them while the UPDATE runs. The row outlives the file as the
    audit record of what was uploaded (name, size, SHA-256) and by whom.

    Garbage collection deletes the file and sets ``deleted_at`` once the
    UPDATE it belongs to has finished, or once ``expires_at`` passes.
    """
    __tablename__ = "update_uploads"

    id = Column(String(32), primary_key=True)  # uuid4 hex, also the file name on disk
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    original_filename = Column(Text, nullable=False)
    size_bytes = Column(BigInteger, nullable=False)
    sha256 = Column(String(64), nullable=False)
    operation_id = Column(
        Integer,
        ForeignKey("operations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
    deleted_at = Column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<UpdateUpload(id={self.id}, filename={self.original_filename!r})>"


class PimEventStatus:
    """``pim_events.status`` values (plain strings, so adding one needs no enum migration)."""
    PENDING = "PENDING"      # waiting for its first or next delivery attempt
    DELIVERED = "DELIVERED"  # PIM answered 2xx
    FAILED = "FAILED"        # gave up after pim_retry_max_hours; can be retried by hand
    CANCELLED = "CANCELLED"  # stopped by a user (cancelled_by); can be sent again by hand


class PimEvent(Base):
    """
    Outbox row for one PIM ``ftp_event`` notification.

    Written in the same moment an operation completes and delivered by a
    background loop with exponential backoff, so a PIM or network outage, an
    API restart or a crash between completion and delivery loses nothing.
    Events of the same catalog are delivered in order.

    The event keeps what was true when the operation finished (event type,
    files, catalog, user). URL, token and payload template are read when each
    attempt is made, so fixing the configuration also fixes pending events.
    ``payload`` records the body last sent.
    """
    __tablename__ = "pim_events"

    id = Column(Integer, primary_key=True)
    operation_id = Column(
        Integer,
        ForeignKey("operations.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    operation_type = Column(String(16), nullable=False)
    event_type = Column(String(64), nullable=False)
    catalog_name = Column(Text, nullable=False, index=True)
    tg_id = Column(Text, nullable=True)
    files = Column(JSON, nullable=False, default=list)
    username = Column(Text, nullable=True)
    source_path = Column(Text, nullable=True)
    dest_path = Column(Text, nullable=True)

    status = Column(String(16), nullable=False, default=PimEventStatus.PENDING)
    attempts = Column(Integer, nullable=False, default=0)
    # Start of the retry window; reset by a manual retry
    queued_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    next_attempt_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_attempt_at = Column(DateTime(timezone=True), nullable=True)
    delivered_at = Column(DateTime(timezone=True), nullable=True)
    last_status_code = Column(Integer, nullable=True)
    last_error = Column(Text, nullable=True)
    payload = Column(JSON, nullable=True)
    # Who stopped delivery, and when (status CANCELLED); cleared by "send again"
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_pim_events_status_next_attempt", "status", "next_attempt_at"),
    )

    def __repr__(self) -> str:
        return f"<PimEvent(id={self.id}, operation_id={self.operation_id}, status={self.status})>"


class RemoteSyncStatus:
    """``remote_sync_checks.status`` values."""
    WAITING = "WAITING"      # PIM has not been told yet
    CHECKING = "CHECKING"    # polling the image URLs
    SYNCED = "SYNCED"        # every image is served
    TIMEOUT = "TIMEOUT"      # gave up after remote_sync_check_timeout_minutes
    CANCELLED = "CANCELLED"  # pulled before it synced, or stopped by a user (cancelled_by)

    ACTIVE = (WAITING, CHECKING)


class RemoteSyncCheck(Base):
    """
    Verification that a pushed catalog's images reached the public image host.

    One row per PUSH. An UPDATE of the catalog re-targets the row to the new
    file list; a PULL cancels it while it is still active. ``files`` holds
    ``{"name", "synced", "status_code"}`` per image file.
    """
    __tablename__ = "remote_sync_checks"

    id = Column(Integer, primary_key=True)
    operation_id = Column(
        Integer,
        ForeignKey("operations.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    catalog_name = Column(Text, nullable=False)
    status = Column(String(16), nullable=False, default=RemoteSyncStatus.CHECKING)
    files = Column(JSON, nullable=False, default=list)
    total_files = Column(Integer, nullable=False, default=0)
    synced_files = Column(Integer, nullable=False, default=0)
    # PIM event whose delivery starts the clock (the PUSH's, or the latest UPDATE's)
    wait_event_id = Column(
        Integer,
        ForeignKey("pim_events.id", ondelete="SET NULL"),
        nullable=True,
    )
    attempts = Column(Integer, nullable=False, default=0)
    started_at = Column(DateTime(timezone=True), nullable=True)
    next_check_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_checked_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    # Set when a user stopped the check (a PULL leaves them empty); cleared by "check again"
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_remote_sync_checks_status_next_check", "status", "next_check_at"),
    )

    def __repr__(self) -> str:
        return f"<RemoteSyncCheck(operation_id={self.operation_id}, status={self.status})>"


class DeviceAuthorizationRequest(Base):
    """
    Device authorization requests for OAuth device flow (RFC 8628).

    Used for Windows context menu integration and other device-based clients.
    Clients request a device code, user approves via browser, client polls for token.
    """
    __tablename__ = "device_authorization_requests"

    id = Column(Integer, primary_key=True, index=True)
    device_code = Column(String(64), unique=True, nullable=False, index=True)
    user_code = Column(String(16), unique=True, nullable=False, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    approved = Column(Boolean, nullable=False, default=False)
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    # Relationships
    user = relationship("User")

    def __repr__(self) -> str:
        return f"<DeviceAuthorizationRequest(id={self.id}, user_code='{self.user_code}', approved={self.approved})>"

    @property
    def is_expired(self) -> bool:
        """Check if authorization request has expired."""
        return datetime.now(timezone.utc) > self.expires_at


class ReportRunStatus:
    """``report_runs.status`` values (plain strings, like ``PimEventStatus``)."""
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


class ReportRun(Base):
    """
    One classification report written to the Windows share.

    The nightly job (``trigger`` SCHEDULED) writes one row per recipient and
    month; a manager's "write to share now" writes MANUAL rows. A scheduled
    row is unique per (``run_date``, ``recipient``, ``report_month``), which is
    how only one of the API processes runs it; a FAILED one is claimed again
    after ``reports_retry_minutes``.
    """
    __tablename__ = "report_runs"

    id = Column(Integer, primary_key=True)
    trigger = Column(String(16), nullable=False)  # SCHEDULED or MANUAL
    # Local date of the scheduled run (NULL for MANUAL)
    run_date = Column(Date, nullable=True)
    report_month = Column(Date, nullable=False)  # first day of the reported month
    recipient = Column(Text, nullable=False)  # RFM username whose pushes are reported
    label = Column(Text, nullable=False)  # name used in the file name, e.g. "Natalia"
    status = Column(String(16), nullable=False, default=ReportRunStatus.RUNNING)
    attempts = Column(Integer, nullable=False, default=1)
    file_path = Column(Text, nullable=True)
    row_count = Column(Integer, nullable=True)
    # The error of a FAILED run, or a warning of a SUCCESS one (e.g. no product data)
    message = Column(Text, nullable=True)
    requested_by = Column(Text, nullable=True)  # username for MANUAL runs
    started_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    finished_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index(
            "uq_report_runs_scheduled",
            "run_date", "recipient", "report_month",
            unique=True,
            postgresql_where=text("trigger = 'SCHEDULED'"),
        ),
        Index("ix_report_runs_started_at", "started_at"),
    )

    def __repr__(self) -> str:
        return f"<ReportRun(id={self.id}, recipient={self.recipient!r}, month={self.report_month}, status={self.status})>"


# ============================================================================
# Image rules (metadata-only photo validation)
# ============================================================================


class ImageRuleConfig(Base):
    """
    One saved version of the image rules. The newest row is in force; a
    restore stores an old version again as a new row, so nothing is lost.
    """

    __tablename__ = "image_rule_configs"

    id = Column(Integer, primary_key=True)  # the version number
    config = Column(JSON, nullable=False)  # {"rules": [...]}, see image_rules/defaults.py
    diff = Column(JSON, nullable=False, default=list)  # changes against the previous version
    comment = Column(Text, nullable=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    username = Column(Text, nullable=True)  # null for the seeded defaults
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ImageTagSeen(Base):
    """A metadata tag met in validated photos, for the rule form's suggestions."""

    __tablename__ = "image_tags_seen"

    tag = Column(String(200), primary_key=True)
    example = Column(Text, nullable=True)
    last_seen = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ImageValidationRun(Base):
    """Image rule results of one folder; linked to the PUSH or REPLACE they allowed."""

    __tablename__ = "image_validation_runs"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    username = Column(Text, nullable=True)
    operation_id = Column(Integer, ForeignKey("operations.id", ondelete="CASCADE"), nullable=True, index=True)
    scope = Column(String(16), nullable=False)  # push or replace
    path = Column(Text, nullable=False)
    config_version = Column(Integer, nullable=True)
    status = Column(String(16), nullable=False)  # ok, info, warn or block
    results = Column(JSON, nullable=False, default=list)  # results with a severity only
    file_count = Column(Integer, nullable=False, default=0)
    duration_ms = Column(Integer, nullable=False, default=0)
    warnings_accepted = Column(Boolean, nullable=False, default=False, server_default="false")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)
