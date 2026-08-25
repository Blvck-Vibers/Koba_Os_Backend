"""
loan_repayment_schedule.py
--------------------------
LoanRepaymentSchedule — granular installment tracking.

One row per installment per loan.  Generated in full at loan disbursement by
services/loan_engine.py and written atomically with the Loan status transition
APPROVED → ACTIVE.

The number of rows = Loan.term_months.

Credit scoring dependency (blueprint §2.2, R sub-score):
    The Repayment Reliability Score R is calculated as the normalized delta
    between `paid_at` and `due_date` across all PAID installments for a member.
    A cron job in tasks/scheduler.py reads these rows for every member and
    feeds the values into services/credit_score.py.

Regulatory note (NoMutationMixin):
    __no_delete__ = True — installment rows are never deleted.
    `amount_paid`, `status`, and `paid_at` may be updated when a payment
    is recorded; all other columns are immutable after generation.
"""

import uuid
import enum

from sqlalchemy import (
    CheckConstraint, Column, Date, DateTime, Enum,
    ForeignKey, Numeric, Integer, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.extensions import db
from app.models.base import AuditMixin, NoMutationMixin


class InstallmentStatus(str, enum.Enum):
    PENDING = "PENDING"   # not yet due or due but unpaid
    PAID    = "PAID"      # payment received on or before due date
    OVERDUE = "OVERDUE"   # due date passed without full payment
    PARTIAL = "PARTIAL"   # partial payment received; balance still owed


class LoanRepaymentSchedule(NoMutationMixin, AuditMixin, db.Model):
    """
    One installment row in the amortization schedule for a loan.

    Immutable columns (enforced by write-interceptor):
        loan_id, installment_number, due_date,
        principal_due, interest_due, total_due

    Mutable columns (updated by Treasurer repayment recording):
        amount_paid, status, paid_at, payment_method,
        aggregator_reference, recorded_by (audit)
    """

    __tablename__ = "loan_repayment_schedule"
    __no_delete__ = True
    __no_update__ = [
        "loan_id",
        "installment_number",
        "due_date",
        "principal_due",
        "interest_due",
        "total_due",
    ]

    __table_args__ = (
        UniqueConstraint(
            "loan_id", "installment_number",
            name="uq_repayment_schedule_loan_installment",
        ),
        CheckConstraint("principal_due >= 0", name="ck_schedule_principal_non_negative"),
        CheckConstraint("interest_due >= 0",  name="ck_schedule_interest_non_negative"),
        CheckConstraint("total_due > 0",      name="ck_schedule_total_positive"),
        CheckConstraint("amount_paid >= 0",   name="ck_schedule_paid_non_negative"),
        CheckConstraint(
            "amount_paid <= total_due",
            name="ck_schedule_paid_lte_total",
        ),
        CheckConstraint(
            "installment_number >= 1",
            name="ck_schedule_installment_number_positive",
        ),
    )

    # ------------------------------------------------------------------
    # Primary key
    # ------------------------------------------------------------------
    installment_id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    # ------------------------------------------------------------------
    # Foreign key
    # ------------------------------------------------------------------
    loan_id = Column(
        UUID(as_uuid=True),
        ForeignKey("loans.loan_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    # ------------------------------------------------------------------
    # Schedule definition (immutable after generation)
    # ------------------------------------------------------------------
    installment_number = Column(
        Integer,
        nullable=False,
        doc="1-based position of this installment within the loan term.",
    )

    due_date = Column(
        Date,
        nullable=False,
        doc="Calendar date by which this installment must be paid.",
    )

    principal_due = Column(
        Numeric(12, 2),
        nullable=False,
        doc="Principal component of this installment (TZS).",
    )

    interest_due = Column(
        Numeric(12, 2),
        nullable=False,
        doc="Interest component of this installment (TZS).",
    )

    total_due = Column(
        Numeric(12, 2),
        nullable=False,
        doc="principal_due + interest_due — total amount due for this installment.",
    )

    # ------------------------------------------------------------------
    # Payment tracking (mutable)
    # ------------------------------------------------------------------
    amount_paid = Column(
        Numeric(12, 2),
        nullable=False,
        default=0.00,
        doc="Total TZS received against this installment so far.",
    )

    status = Column(
        Enum(InstallmentStatus, name="installment_status_enum"),
        nullable=False,
        default=InstallmentStatus.PENDING,
        index=True,
        doc=(
            "Current payment state.  Set to OVERDUE by the nightly scheduler "
            "when due_date < today and amount_paid < total_due."
        ),
    )

    paid_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp of the payment that completed this installment.  Null until PAID.",
    )

    payment_method = Column(
        db.String(20),
        nullable=True,
        doc="Payment channel: 'CASH', 'MOBILE_MONEY', or 'BANK'.",
    )

    aggregator_reference = Column(
        db.String(100),
        nullable=True,
        unique=True,
        doc="Unique payment reference from Selcom/Beem for mobile money payments.",
    )

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    loan = relationship("Loan", back_populates="repayment_schedule")

    def __repr__(self) -> str:
        return (
            f"<Installment #{self.installment_number} loan={self.loan_id} "
            f"due={self.due_date} status={self.status}>"
        )
