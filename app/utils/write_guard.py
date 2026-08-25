"""
write_guard.py
--------------
SQLAlchemy before_flush event listener that enforces the regulatory
immutability constraints declared on models via NoMutationMixin.

Two constraints are enforced at flush time (before any SQL is emitted):

  1. __no_delete__ = True
     Raises OperationNotPermittedError if any instance of a protected model
     appears in session.deleted.

  2. __no_update__ = [list of column names]
     Raises OperationNotPermittedError if any of those columns have been
     modified on a dirty instance.

     Special case: __no_update__ = '__ALL__'
     Blocks ANY column mutation on the instance (used by FinancialTransaction
     and CreditScoreLog — strict append-only tables).

Minutes immutability (Meeting.minutes — Decision 1):
     Enforced via the __no_update__ mechanism. 'minutes' is in
     Meeting.__no_update__. Once written, any further change raises.
     The service layer is responsible for only writing minutes when
     meeting.status == COMPLETED (zero grace period, per locked decision).

Registration:
     Call write_guard.register(app) inside the Flask app factory after
     db.init_app(app).  This attaches the listener to the scoped_session.

Tanzania Microfinance Regulations, 2019:
     DELETE operations on transactional tables are strictly prohibited.
     Historical corrections require counter-balancing entries only.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Custom exception
# ---------------------------------------------------------------------------

class OperationNotPermittedError(Exception):
    """
    Raised when a write operation violates the immutability rules
    declared on a model via NoMutationMixin.

    HTTP layer should translate this to 403 Forbidden or 422 Unprocessable.
    """


# ---------------------------------------------------------------------------
# Sentinel value for "all columns are immutable"
# ---------------------------------------------------------------------------

_ALL_COLUMNS = "__ALL__"


# ---------------------------------------------------------------------------
# Core guard function
# ---------------------------------------------------------------------------

def _enforce_immutability(session: Session, flush_context: Any, instances: Any = None) -> None:
    """
    Attached to the SQLAlchemy 'before_flush' event.
    Runs before every session.flush() (and therefore before every commit).
    """

    # ------------------------------------------------------------------
    # 1. Block hard deletes on protected models
    # ------------------------------------------------------------------
    for instance in list(session.deleted):
        no_delete = getattr(instance.__class__, "__no_delete__", False)
        if no_delete:
            table = instance.__class__.__tablename__
            pk_col = inspect(instance.__class__).primary_key[0].name
            pk_val = getattr(instance, pk_col, "unknown")
            msg = (
                f"DELETE is not permitted on '{table}' "
                f"(pk={pk_val}). "
                "Use soft-delete (is_active=False) or a counter-entry instead. "
                "[Tanzania Microfinance Regulations, 2019]"
            )
            logger.error("WRITE_GUARD: %s", msg)
            raise OperationNotPermittedError(msg)

    # ------------------------------------------------------------------
    # 2. Block mutations on immutable columns
    # ------------------------------------------------------------------
    for instance in list(session.dirty):
        no_update: list | str = getattr(instance.__class__, "__no_update__", [])

        if not no_update:
            continue  # no column restrictions on this model

        table = instance.__class__.__tablename__

        # Get the set of actually-changed column names for this instance
        insp = inspect(instance)
        changed_columns: set[str] = set()
        for attr in insp.attrs:
            history = attr.load_history()
            if history.has_changes() and attr.key != "updated_at":
                changed_columns.add(attr.key)

        if no_update == _ALL_COLUMNS:
            # Every column is immutable → any change is forbidden
            if changed_columns:
                blocked = ", ".join(sorted(changed_columns))
                msg = (
                    f"UPDATE is not permitted on '{table}'. "
                    f"This is a strictly append-only table. "
                    f"Attempted to mutate: [{blocked}]. "
                    "Create a new row instead (REVERSAL pattern)."
                )
                logger.error("WRITE_GUARD: %s", msg)
                raise OperationNotPermittedError(msg)
        else:
            # Only listed columns are immutable — "write-once" semantics:
            # A change is only blocked if the column's OLD value was non-null,
            # meaning it was already set in a prior commit.
            # This allows an initial NULL → value write (e.g. Meeting.minutes)
            # while blocking any subsequent mutation (value → different-value).
            blocked_set = set(no_update)
            violations: set[str] = set()
            for col_key in (changed_columns & blocked_set):
                col_attr = insp.attrs.get(col_key)
                if col_attr is not None:
                    col_hist = col_attr.load_history()
                    old_val = col_hist.deleted[0] if col_hist.deleted else None
                    if old_val is not None:
                        violations.add(col_key)

            if violations:
                cols = ", ".join(sorted(violations))
                msg = (
                    f"UPDATE of immutable column(s) [{cols}] "
                    f"on '{table}' is not permitted. "
                    "These columns are write-once per the regulatory audit policy."
                )
                logger.error("WRITE_GUARD: %s", msg)
                raise OperationNotPermittedError(msg)


# ---------------------------------------------------------------------------
# Meeting minutes special-case guard
# (belt-and-suspenders on top of __no_update__ = ['minutes'])
# ---------------------------------------------------------------------------

def _enforce_minutes_immutability(session: Session, flush_context: Any, instances: Any = None) -> None:
    """
    Zero-grace-period enforcement for Meeting.minutes (Decision 1).

    Once meeting.minutes is non-null AND meeting.status == COMPLETED,
    any further change to the minutes column is blocked immediately.

    This runs AFTER _enforce_immutability so the __no_update__ check
    already handles the column guard; this adds explicit status-aware
    messaging for the Secretary UI error feedback.
    """
    from app.models.meeting import Meeting, MeetingStatus  # local import to avoid circulars

    for instance in list(session.dirty):
        if not isinstance(instance, Meeting):
            continue

        insp = inspect(instance)
        minutes_history = insp.attrs.minutes.load_history()

        if not minutes_history.has_changes():
            continue

        old_value = (
            minutes_history.deleted[0]
            if minutes_history.deleted
            else None
        )

        if old_value is not None:
            # minutes was already set — block any change regardless of status
            msg = (
                f"Meeting minutes for meeting_id={instance.meeting_id} "
                "are immutable once submitted (zero grace period). "
                "Corrections require an amendment entry in the next meeting's minutes."
            )
            logger.error("WRITE_GUARD: %s", msg)
            raise OperationNotPermittedError(msg)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def register(flask_app) -> None:
    """
    Attach all write-guard listeners to the Flask-SQLAlchemy session.

    Call this inside create_app() after db.init_app(flask_app):

        from app.utils.write_guard import register as register_write_guard
        register_write_guard(app)
    """
    from app.extensions import db  # local import — avoids circular at module load

    # Attach directly to the Session class — no app context needed at registration.
    # The listeners fire at flush-time when a request context IS active.
    event.listen(db.session, "before_flush", _enforce_immutability)
    event.listen(db.session, "before_flush", _enforce_minutes_immutability)

    logger.info(
        "WRITE_GUARD: Immutability listeners registered on db.session. "
        "DELETE and immutable-column UPDATE violations will raise OperationNotPermittedError."
    )
