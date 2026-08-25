"""
fine.py
-------
Fine model — monetary penalty exception log.

One row per fine assignment against a member.

Sources of fines (from the blueprint and frontend SettingsPage):
  - LATE_ARRIVAL     : Member arrives after meeting start (auto-triggered by
                       the attendance engine when MeetingAttendee.status = LATE)
  - ABSENCE          : Member absent without approved excuse (auto-triggered)
  - LATE_REPAYMENT   : Loan installment paid after due date (auto-triggered
                       by the nightly scheduler)
  - CUSTOM           : Manual fine assigned by Treasurer via the Fine Penalty
                       Interface (blueprint §1.3) for non-automated infractions

Fine amounts are pulled from Group settings at the time of assignment
and stored directly on the row — this preserves the historical amount even
if the group later changes its fine schedule.

Regulatory note (NoMutationMixin):
    __no_delete__ = True — fines are never deleted.
    Errors are corrected by creating a WAIVED_BY_CHAIRPERSON status
    update (which is an UPDATE on this row with full recorded_by audit).
    The Chairperson may waive a fine via the Governance Override Panel
    (blueprint §1.1).
"""

import uuid
import enum

from sqlalchemy import (
    CheckConstraint, Column, DateTime, Enum, ForeignKey,
    Numeric, String, Text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.extensions import db
from app.models.base import AuditMixin, NoMutationMixin


class FineType(str, enum.Enum):
    LATE_ARRIVAL      = "LATE_ARRIVAL"
    ABSENCE           = "ABSENCE"
    LATE_REPAYMENT    = "LATE_REPAYMENT"
    CUSTOM            = "CUSTOM"


class FineStatus(str, enum.Enum):
    PENDING           = "PENDING"             # assessed, not yet paid
    PAID              = "PAID"                # member has paid the fine
    WAIVED            = "WAIVED"              # Chairperson waived the fine
    REVERSED          = "REVERSED"            # counter-entry correction


class Fine(NoMutationMixin, AuditMixin, db.Model):
    """
    Monetary penalty record.

    Assigned by:
        - Treasurer (CUSTOM fines via blueprint §1.3 Fine Penalty Interface)
        - System/scheduler (auto-fines for LATE_ARRIVAL, ABSENCE, LATE_REPAYMENT)

    For auto-fines, `recorded_by` is set to the service account user_id.
    """

    __tablename__ = "fines"
    __no_delete__ = True
    __no_update__ = ["amount", "fine_type", "member_id", "group_id"]
    # amount and type are immutable — corrections use REVERSED status + new row

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_fines_amount_positive"),
    )

    # ------------------------------------------------------------------
    # Primary key
    # ------------------------------------------------------------------
    fine_id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    # ------------------------------------------------------------------
    # Foreign keys
    # ------------------------------------------------------------------
    group_id = Column(
        UUID(as_uuid=True),
        ForeignKey("groups.group_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    member_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        doc="The member being fined.",
    )

    meeting_id = Column(
        UUID(as_uuid=True),
        ForeignKey("meetings.meeting_id", ondelete="RESTRICT"),
        nullable=True,
        doc="The meeting that triggered this fine (null for LATE_REPAYMENT / CUSTOM fines).",
    )

    loan_id = Column(
        UUID(as_uuid=True),
        ForeignKey("loans.loan_id", ondelete="RESTRICT"),
        nullable=True,
        doc="The loan that triggered this fine (only for LATE_REPAYMENT fines).",
    )

    waived_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=True,
        doc="Chairperson user_id who waived this fine (blueprint §1.1 Governance Override).",
    )

    # ------------------------------------------------------------------
    # Fine details
    # ------------------------------------------------------------------
    fine_type = Column(
        Enum(FineType, name="fine_type_enum"),
        nullable=False,
    )

    amount = Column(
        Numeric(12, 2),
        nullable=False,
        doc=(
            "TZS amount of this fine.  Pulled from Group settings at assignment "
            "time and stored here; immutable after creation."
        ),
    )

    reason = Column(
        Text,
        nullable=True,
        doc="Human-readable description (required for CUSTOM fines; optional otherwise).",
    )

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------
    status = Column(
        Enum(FineStatus, name="fine_status_enum"),
        nullable=False,
        default=FineStatus.PENDING,
        index=True,
    )

    paid_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp when the member paid this fine.",
    )

    waived_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp when the Chairperson waived this fine.",
    )

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    member = relationship("User", foreign_keys=[member_id])

    def __repr__(self) -> str:
        return f"<Fine {self.fine_id} member={self.member_id} type={self.fine_type} amount={self.amount} status={self.status}>"
