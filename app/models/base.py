"""
base.py
-------
Shared base infrastructure for all Koba-OS SQLAlchemy models.

Provides:
  - AuditMixin      : created_at, updated_at, recorded_by on every transactional row
  - NoMutationMixin : class-level sentinel that flags models protected by the
                      application's upcoming write-interceptor block.
                      Per Tanzania Microfinance (Community Microfinance Groups)
                      Regulations, 2019 — DELETE is prohibited on all transactional
                      tables; corrections require counter-balancing entries only.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID

from app.extensions import db


# ---------------------------------------------------------------------------
# Utility — canonical UTC timestamp
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    """Return a timezone-aware UTC datetime for all timestamp columns."""
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# AuditMixin
# ---------------------------------------------------------------------------

class AuditMixin:
    """
    Adds three audit columns to any model that inherits it:

        created_at  — server-side UTC timestamp at INSERT time
        updated_at  — server-side UTC timestamp, auto-updated on every UPDATE
        recorded_by — FK → users.user_id; the authenticated admin user who
                      created or last mutated this row.  Nullable only on rows
                      that are system-generated (e.g., credit_score_log entries
                      written by the cron job, which should use a dedicated
                      service-account user_id).
    """

    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        doc="UTC timestamp when this row was first written.",
    )

    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        doc="UTC timestamp of the most recent write to this row.",
    )

    recorded_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=True,           # nullable for system/cron-generated rows only
        doc=(
            "FK → users.user_id.  The authenticated admin who created this record. "
            "Must be populated on all human-initiated writes.  Required by the "
            "internal control chain (Koba-OS RBAC audit requirement)."
        ),
    )


# ---------------------------------------------------------------------------
# NoMutationMixin
# ---------------------------------------------------------------------------

class NoMutationMixin:
    """
    Sentinel mixin that documents — and will be enforced by the application's
    upcoming write-interceptor (SQLAlchemy event listener) — that rows in
    the inheriting table must NEVER be hard-deleted or destructively updated.

    Class-level attributes:
        __no_delete__  = True   → DELETE SQL is blocked at the service layer.
        __no_update__  = list   → Columns listed here are immutable after INSERT.
                                  An empty list means all non-audit columns are
                                  mutable (soft-update permitted).

    Usage:
        class Loan(NoMutationMixin, AuditMixin, db.Model):
            __no_delete__ = True
            __no_update__ = []          # updates allowed; only DELETE blocked

        class MeetingMinutes(NoMutationMixin, AuditMixin, db.Model):
            __no_delete__ = True
            __no_update__ = ['minutes'] # minutes column is write-once
    """

    __no_delete__: bool = True
    __no_update__: list = []


# ---------------------------------------------------------------------------
# TimestampMixin  (lightweight — for non-transactional reference tables)
# ---------------------------------------------------------------------------

class TimestampMixin:
    """Adds only created_at / updated_at, without the recorded_by audit column.
    Use for reference / lookup tables (e.g., groups, notifications) where a
    strict internal-control chain is not mandated."""

    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
    )

    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )
