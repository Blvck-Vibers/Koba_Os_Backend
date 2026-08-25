"""
loan_guarantor.py
-----------------
LoanGuarantor junction table — social collateral architecture.

Maps the N-to-M relationship between loans and their guarantors.
Each row represents one guarantor's agreement (or refusal) to back a loan.

Business rules (enforced at service layer, documented here for model clarity):
  1. A member may not guarantee their own loan.
  2. A member with status is_guarantor = False (GroupMember) cannot be added.
  3. A guarantor who has DECLINED may not be re-added to the same loan.
  4. A loan may only advance from GUARANTOR_REVIEW → APPROVED when
     all required guarantors have ACCEPTED (quorum logic in loan_engine.py).
  5. If a guaranteed loan goes OVERDUE, this is factored into the
     guarantor's G sub-score in the credit scoring matrix.

Regulatory note (NoMutationMixin):
    __no_delete__ = True — a declined record must remain for audit purposes.
    Status is the only mutable column after insert.
"""

import uuid
import enum
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint, Column, DateTime, Enum,
    ForeignKey, Numeric, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.extensions import db
from app.models.base import AuditMixin, NoMutationMixin


class GuarantorStatus(str, enum.Enum):
    PENDING  = "PENDING"   # invitation sent; awaiting response
    ACCEPTED = "ACCEPTED"  # guarantor confirmed via app or USSD
    DECLINED = "DECLINED"  # guarantor refused; loan must find replacement


class LoanGuarantor(NoMutationMixin, AuditMixin, db.Model):
    """
    One row per guarantor-loan pairing.

    fractional_liability:
        Optional field for groups that implement partial/split collateral —
        the percentage of the loan principal this specific guarantor is
        responsible for if the borrower defaults.
        Defaults to NULL (meaning joint-and-several / full liability shared
        equally among all guarantors, which is the standard VICOBA model).
    """

    __tablename__ = "loan_guarantors"
    __no_delete__ = True
    __no_update__ = []   # status may be updated (PENDING → ACCEPTED/DECLINED)

    __table_args__ = (
        UniqueConstraint("loan_id", "guarantor_id", name="uq_loan_guarantors_pair"),
        # NOTE: No-self-guarantee rule (guarantor_id != loan.member_id) is enforced
        # in services/loan_service.py at write time. PostgreSQL does not permit
        # cross-table subqueries inside CHECK constraints.
        CheckConstraint(
            "fractional_liability IS NULL OR "
            "(fractional_liability > 0 AND fractional_liability <= 100)",
            name="ck_loan_guarantors_fractional_range",
        ),
    )

    # ------------------------------------------------------------------
    # Primary key
    # ------------------------------------------------------------------
    guarantor_entry_id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    # ------------------------------------------------------------------
    # Foreign keys
    # ------------------------------------------------------------------
    loan_id = Column(
        UUID(as_uuid=True),
        ForeignKey("loans.loan_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    guarantor_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        doc="The user acting as guarantor.  Must have GroupMember.is_guarantor = True.",
    )

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------
    status = Column(
        Enum(GuarantorStatus, name="guarantor_status_enum"),
        nullable=False,
        default=GuarantorStatus.PENDING,
        doc="Current acceptance state for this guarantor's commitment.",
    )

    # ------------------------------------------------------------------
    # Fractional liability (optional)
    # ------------------------------------------------------------------
    fractional_liability = Column(
        Numeric(5, 2),
        nullable=True,
        doc=(
            "Percentage of the loan principal this guarantor covers on default. "
            "NULL = joint-and-several liability (standard VICOBA model). "
            "If used, the sum across all guarantors for a loan should equal 100."
        ),
    )

    # ------------------------------------------------------------------
    # Response metadata
    # ------------------------------------------------------------------
    responded_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp when the guarantor accepted or declined.  Null = still pending.",
    )

    response_channel = Column(
        db.String(20),
        nullable=True,
        doc="Channel via which the guarantor responded: 'APP', 'USSD', or 'SECRETARY_OVERRIDE'.",
    )

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    loan       = relationship("Loan", back_populates="guarantors")
    guarantor  = relationship("User", back_populates="guarantor_entries",
                               foreign_keys=[guarantor_id])

    def __repr__(self) -> str:
        return f"<LoanGuarantor loan={self.loan_id} guarantor={self.guarantor_id} status={self.status}>"
