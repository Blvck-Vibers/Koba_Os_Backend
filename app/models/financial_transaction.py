"""
financial_transaction.py
------------------------
FinancialTransaction — append-only group ledger.

Blueprint schema (PDF p.5) defines the skeleton:
    transaction_id, group_id, user_id, amount, type (CHECK constraint),
    source_wallet, aggregator_reference, timestamp

Extended with all fields required by the frontend Transaction type
(types/common.ts) and the Treasurer's Cash Reconciliation Ledger.

Transaction types (matching both blueprint CHECK and frontend enum):
    SHARE_PURCHASE   — member buys shares
    LOAN_REPAYMENT   — installment payment received
    FINE_PAYMENT     — fine paid by member
    SOCIAL_FUND      — social fund levy collection
    LOAN_DISBURSEMENT — cash out to member
    EXPENSE           — operational group expense (Treasurer expense logger)
    INCOME            — miscellaneous income
    REVERSAL          — counter-entry to correct a prior erroneous transaction

Regulatory note (NoMutationMixin):
    __no_delete__ = True (absolute — Tanzania Microfinance Regulations 2019)
    __no_update__ = ALL columns are immutable after INSERT.
    Corrections MUST be handled via a new REVERSAL row that negates
    the original entry.  This is an append-only ledger.
"""

import uuid
import enum

from sqlalchemy import (
    CheckConstraint, Column, DateTime, Enum,
    ForeignKey, Numeric, String, Text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.extensions import db
from app.models.base import AuditMixin, NoMutationMixin


class TransactionType(str, enum.Enum):
    SHARE_PURCHASE    = "SHARE_PURCHASE"
    LOAN_REPAYMENT    = "LOAN_REPAYMENT"
    FINE_PAYMENT      = "FINE_PAYMENT"
    SOCIAL_FUND       = "SOCIAL_FUND"
    LOAN_DISBURSEMENT = "LOAN_DISBURSEMENT"
    EXPENSE           = "EXPENSE"
    INCOME            = "INCOME"
    REVERSAL          = "REVERSAL"


class PaymentMethod(str, enum.Enum):
    CASH          = "CASH"
    MOBILE_MONEY  = "MOBILE_MONEY"
    BANK          = "BANK"


class FinancialTransaction(NoMutationMixin, AuditMixin, db.Model):
    """
    Immutable double-entry ledger row.

    EVERY column on this model is effectively immutable after INSERT.
    The write-interceptor enforces:
        __no_update__ = ALL_COLUMNS  (see attribute list below)
    Corrections use a new REVERSAL row with negative amount and a
    reference to the original transaction_id in `reversal_of`.

    `running_balance` (denormalized):
        Stored for performance — allows the Treasurer's ledger view to
        render historical balances without a running SUM query.
        Computed by services/ledger.py at INSERT time.
    """

    __tablename__ = "financial_transactions"
    __no_delete__ = True
    # '__ALL__' sentinel: the write_guard blocks ANY column mutation.
    # FinancialTransaction is strictly append-only — corrections go through
    # a new REVERSAL row, never an UPDATE on an existing row.
    __no_update__ = "__ALL__"

    __table_args__ = (
        CheckConstraint(
            "amount > 0",
            name="ck_financial_tx_amount_positive",
        ),
    )

    # ------------------------------------------------------------------
    # Primary key
    # ------------------------------------------------------------------
    transaction_id = Column(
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

    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
        doc="The member this transaction relates to.  Null for group-level expenses.",
    )

    loan_id = Column(
        UUID(as_uuid=True),
        ForeignKey("loans.loan_id", ondelete="RESTRICT"),
        nullable=True,
        doc="Set for LOAN_REPAYMENT and LOAN_DISBURSEMENT transactions.",
    )

    fine_id = Column(
        UUID(as_uuid=True),
        ForeignKey("fines.fine_id", ondelete="RESTRICT"),
        nullable=True,
        doc="Set for FINE_PAYMENT transactions.",
    )

    social_fund_case_id = Column(
        UUID(as_uuid=True),
        ForeignKey("social_fund_cases.case_id", ondelete="RESTRICT"),
        nullable=True,
        doc="Set for SOCIAL_FUND disbursement transactions.",
    )

    reversal_of = Column(
        UUID(as_uuid=True),
        ForeignKey("financial_transactions.transaction_id", ondelete="RESTRICT"),
        nullable=True,
        doc=(
            "If this is a REVERSAL transaction, this FK points to the original "
            "erroneous transaction_id being corrected."
        ),
    )

    # ------------------------------------------------------------------
    # Transaction details (ALL IMMUTABLE after INSERT)
    # ------------------------------------------------------------------
    transaction_type = Column(
        Enum(TransactionType, name="transaction_type_enum"),
        nullable=False,
        index=True,
    )

    amount = Column(
        Numeric(12, 2),
        nullable=False,
        doc=(
            "Transaction amount in TZS.  STRICTLY POSITIVE (amount > 0). "
            "Direction (inflow vs outflow) is determined exclusively by "
            "`transaction_type` ENUM value. "
            "REVERSAL rows carry the same positive amount as the original row — "
            "the service layer applies the directional reversal via the type."
        ),
    )

    payment_method = Column(
        Enum(PaymentMethod, name="payment_method_enum"),
        nullable=True,
        doc="Channel through which the physical transfer occurred.",
    )

    source_wallet = Column(
        String(20),
        nullable=True,
        doc="Mobile money wallet identifier (e.g., 'M-PESA', 'AIRTEL', 'TIGO').",
    )

    aggregator_reference = Column(
        String(100),
        nullable=True,
        unique=True,
        doc="Selcom/Beem unique reference for mobile money transactions.",
    )

    description = Column(
        Text,
        nullable=True,
        doc="Human-readable transaction description for ledger display.",
    )

    category = Column(
        String(50),
        nullable=True,
        doc="Display category (e.g., 'Contribution', 'Loan Repayment', 'Fine').",
    )

    # ------------------------------------------------------------------
    # Denormalized running balance
    # ------------------------------------------------------------------
    running_balance = Column(
        Numeric(12, 2),
        nullable=True,
        doc=(
            "Group's total pool balance after this transaction. "
            "Computed by services/ledger.py at write time. "
            "Enables O(1) historical balance reads for the Treasurer ledger."
        ),
    )

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    group = relationship("Group", back_populates="transactions")
    loan  = relationship("Loan",  back_populates="financial_transactions",
                          foreign_keys=[loan_id])

    def __repr__(self) -> str:
        return (
            f"<FinancialTransaction {self.transaction_id} "
            f"type={self.transaction_type} amount={self.amount}>"
        )
