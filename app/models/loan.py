"""
loan.py
-------
Loan model — the lifecycle record for every loan request.

Status state machine (matches frontend LoanStatus type in types/loan.ts):

    PENDING
        ↓  (Secretary/system routes request to guarantors)
    GUARANTOR_REVIEW
        ↓  (all guarantors accept OR threshold waived by Chairperson)
    APPROVED          ← Chairperson action (blueprint §1.1 Loan Execution Port)
        ↓  (Treasurer triggers disbursement — may require 15-min deadlock auth)
    ACTIVE
        ↓  (all installments paid on time)
    COMPLETED

    PENDING → REJECTED     (Chairperson decline)
    ACTIVE  → OVERDUE      (APScheduler detects missed installment due date)
    OVERDUE → ACTIVE       (member catches up on payments)
    OVERDUE → COMPLETED    (final payment received despite prior overdue)

Valid transitions are enforced in services/loan_engine.py, NOT in this model.

Regulatory constraint (Tanzania Microfinance Regulations, 2019):
    __no_delete__ = True
    Status changes are append-only via LoanStatusLog (future table).
    Direct UPDATE of `status` is logged with `recorded_by` for audit.
"""

import uuid
import enum

from sqlalchemy import (
    CheckConstraint, Column, Date, DateTime, Enum,
    ForeignKey, Integer, Numeric, String, Text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.extensions import db
from app.models.base import AuditMixin, NoMutationMixin


class LoanStatus(str, enum.Enum):
    PENDING          = "PENDING"
    GUARANTOR_REVIEW = "GUARANTOR_REVIEW"
    APPROVED         = "APPROVED"
    ACTIVE           = "ACTIVE"
    OVERDUE          = "OVERDUE"
    COMPLETED        = "COMPLETED"
    REJECTED         = "REJECTED"


class LoanPurpose(str, enum.Enum):
    EMERGENCY   = "EMERGENCY"
    BUSINESS    = "BUSINESS"
    EDUCATION   = "EDUCATION"
    AGRICULTURE = "AGRICULTURE"
    PERSONAL    = "PERSONAL"


class Loan(NoMutationMixin, AuditMixin, db.Model):
    """
    Master record for a single loan from request through completion.

    Financial integrity:
        total_repayment_due = principal_amount + (principal_amount × interest_rate/100
                              × term_months/12)   [SIMPLE_INTEREST]
        Computed by services/loan_engine.py at APPROVED status and stored
        here; never re-derived on read to prevent rounding drift.

    Regulatory note (NoMutationMixin):
        __no_delete__ = True  — rows are never deleted.
        Status corrections (e.g., OVERDUE → ACTIVE after payment) are
        permitted UPDATE operations but must carry an updated `recorded_by`.
    """

    __tablename__ = "loans"
    __no_delete__ = True
    __no_update__ = []      # status updates allowed but audited via recorded_by

    __table_args__ = (
        CheckConstraint("principal_amount > 0",      name="ck_loans_principal_positive"),
        CheckConstraint("interest_rate >= 0",        name="ck_loans_interest_non_negative"),
        CheckConstraint("term_months > 0",           name="ck_loans_term_positive"),
        CheckConstraint(
            "total_repayment_due >= principal_amount",
            name="ck_loans_total_gte_principal",
        ),
    )

    # ------------------------------------------------------------------
    # Primary key
    # ------------------------------------------------------------------
    loan_id = Column(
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
        doc="The user who requested this loan.",
    )

    approved_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=True,
        doc="Chairperson user_id who approved this loan.  Null until approved.",
    )

    disbursed_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=True,
        doc="Treasurer user_id who triggered the disbursement.",
    )

    # ------------------------------------------------------------------
    # Financial parameters
    # ------------------------------------------------------------------
    principal_amount = Column(
        Numeric(12, 2),
        nullable=False,
        doc="Original loan amount requested and disbursed (TZS).",
    )

    interest_rate = Column(
        Numeric(5, 2),
        nullable=False,
        doc="Annual interest rate (%) applicable to this loan at time of approval.",
    )

    total_repayment_due = Column(
        Numeric(12, 2),
        nullable=False,
        doc=(
            "Pre-computed total repayable amount = principal + interest. "
            "Set at APPROVED status by loan_engine.py.  Immutable thereafter."
        ),
    )

    amount_paid = Column(
        Numeric(12, 2),
        nullable=False,
        default=0.00,
        doc="Running total of all payments received against this loan.",
    )

    outstanding_balance = Column(
        Numeric(12, 2),
        nullable=False,
        doc="total_repayment_due - amount_paid.  Updated on every repayment.",
    )

    # ------------------------------------------------------------------
    # Loan classification
    # ------------------------------------------------------------------
    purpose = Column(
        Enum(LoanPurpose, name="loan_purpose_enum"),
        nullable=False,
        doc="Declared purpose category for portfolio analytics.",
    )

    description = Column(
        Text,
        nullable=True,
        doc="Member's free-text description of the loan purpose.",
    )

    term_months = Column(
        Integer,
        nullable=False,
        doc="Repayment term in months.  Drives the installment schedule.",
    )

    # ------------------------------------------------------------------
    # Status & lifecycle timestamps
    # ------------------------------------------------------------------
    status = Column(
        Enum(LoanStatus, name="loan_status_enum"),
        nullable=False,
        default=LoanStatus.PENDING,
        index=True,
        doc="Current lifecycle state.  Transitions enforced by loan_engine.py.",
    )

    requested_at = Column(
        DateTime(timezone=True),
        nullable=False,
        doc="UTC timestamp when the member submitted the loan request.",
    )

    approved_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp when the Chairperson approved.  Null until then.",
    )

    disbursed_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp when funds were actually disbursed to the member.",
    )

    due_date = Column(
        Date,
        nullable=True,
        doc="Final repayment due date (disbursed_at + term_months).  Set at disbursement.",
    )

    rejection_reason = Column(
        Text,
        nullable=True,
        doc="Required text explaining why a loan was rejected.  Null on non-rejected loans.",
    )

    # ------------------------------------------------------------------
    # Aggregator reference (Selcom/Beem disbursement)
    # ------------------------------------------------------------------
    aggregator_reference = Column(
        String(100),
        nullable=True,
        unique=True,
        doc=(
            "Unique transaction reference returned by the payment aggregator "
            "(Selcom/Beem) at disbursement.  Populated by the webhook receiver "
            "in blueprints/webhooks.py after payment confirmation."
        ),
    )

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    group              = relationship("Group",     back_populates="loans",
                                      foreign_keys=[group_id])
    member             = relationship("User",      back_populates="loans_taken",
                                      foreign_keys=[member_id])
    guarantors         = relationship("LoanGuarantor",         back_populates="loan",
                                      cascade="all, delete-orphan")
    repayment_schedule = relationship("LoanRepaymentSchedule", back_populates="loan",
                                      cascade="all, delete-orphan",
                                      order_by="LoanRepaymentSchedule.due_date")
    financial_transactions = relationship("FinancialTransaction", back_populates="loan",
                                          lazy="dynamic")

    def __repr__(self) -> str:
        return f"<Loan {self.loan_id} member={self.member_id} status={self.status} amount={self.principal_amount}>"
