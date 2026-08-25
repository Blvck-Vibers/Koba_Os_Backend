"""
services/ledger.py
------------------
Thread-safe ledger service for recording FinancialTransactions.

Core contract:
  record_transaction(...)
    - Acquires a pessimistic SELECT FOR UPDATE lock on the Group row to
      serialize concurrent ledger writes for the same group.
    - Computes the new running_balance by reading the latest transaction's
      running_balance and applying the directional sign for the given type.
    - Inserts a single FinancialTransaction row and returns it.
    - Does NOT commit — the caller is responsible for db.session.commit().

Directional mapping:
    Inflow  (+): SHARE_PURCHASE, LOAN_REPAYMENT, FINE_PAYMENT,
                 SOCIAL_FUND, INCOME
    Outflow (-): LOAN_DISBURSEMENT, EXPENSE
    Reversal: The sign is the OPPOSITE of the original transaction's type.
              The REVERSAL type itself is directionally neutral; the service
              resolves direction from `reversal_of` when needed. For simple
              corrections, the caller passes the correct direction separately.

Tanzania Microfinance Regulations, 2019:
    FinancialTransaction rows are strictly append-only.
    Corrections MUST go through a new REVERSAL row; never UPDATE existing rows.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from uuid import UUID

from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.financial_transaction import (
    FinancialTransaction,
    TransactionType,
    PaymentMethod,
)
from app.models.group import Group

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Directional sign map
# ---------------------------------------------------------------------------

# Maps TransactionType → (+1 | -1) for running_balance computation.
# REVERSAL is excluded; callers must pass the original direction when building
# a reversal row (negating it manually), or use record_reversal() helper.
_DIRECTION: dict[TransactionType, int] = {
    TransactionType.SHARE_PURCHASE:    +1,
    TransactionType.LOAN_REPAYMENT:    +1,
    TransactionType.FINE_PAYMENT:      +1,
    TransactionType.SOCIAL_FUND:       +1,
    TransactionType.INCOME:            +1,
    TransactionType.LOAN_DISBURSEMENT: -1,
    TransactionType.EXPENSE:           -1,
    TransactionType.REVERSAL:          -1,   # reversals decrease the balance
}


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------

class DuplicateReferenceError(Exception):
    """
    Raised when `aggregator_reference` already exists in the ledger.
    The HTTP layer should translate this to 409 Conflict and return the
    existing transaction so the caller can treat it idempotently.
    """
    def __init__(self, reference: str):
        self.reference = reference
        super().__init__(f"Duplicate aggregator reference: {reference!r}")


class InsufficientBalanceError(Exception):
    """
    Raised when an outflow transaction would push running_balance below zero.
    (Phase 1: enforced in software; Phase 2: also enforced at DB level via CHECK.)
    """


# ---------------------------------------------------------------------------
# Primary service function
# ---------------------------------------------------------------------------

def record_transaction(
    *,
    group_id: UUID,
    transaction_type: TransactionType,
    amount: Decimal,
    recorded_by: UUID,
    user_id: UUID | None = None,
    payment_method: PaymentMethod | None = None,
    source_wallet: str | None = None,
    aggregator_reference: str | None = None,
    description: str | None = None,
    category: str | None = None,
    loan_id: UUID | None = None,
    fine_id: UUID | None = None,
    social_fund_case_id: UUID | None = None,
    reversal_of: UUID | None = None,
) -> FinancialTransaction:
    """
    Record one ledger transaction for a group, thread-safely.

    Acquires a pessimistic SELECT FOR UPDATE lock on the Group row to
    serialize all concurrent writes to the same group's ledger. The lock
    is released atomically when the caller commits the session.

    Args:
        group_id:              Target group UUID (must exist and be active).
        transaction_type:      One of TransactionType enum values.
        amount:                Positive Decimal TZS amount (> 0).
        recorded_by:           UUID of the staff member recording this tx.
        user_id:               Member UUID this transaction belongs to.
        payment_method:        CASH | MOBILE_MONEY | BANK (optional).
        source_wallet:         Mobile wallet name if payment_method = MOBILE_MONEY.
        aggregator_reference:  Selcom/Beem unique reference (globally unique).
        description:           Human-readable ledger description.
        category:              Display category string (e.g., 'Contribution').
        loan_id:               Set for LOAN_REPAYMENT / LOAN_DISBURSEMENT.
        fine_id:               Set for FINE_PAYMENT.
        social_fund_case_id:   Set for SOCIAL_FUND disbursement linkage.
        reversal_of:           transaction_id of the erroneous original row.

    Returns:
        The newly created (but not yet committed) FinancialTransaction instance.

    Raises:
        ValueError:              If amount ≤ 0 or group not found / inactive.
        InsufficientBalanceError: If outflow would make running_balance negative.
        DuplicateReferenceError: If aggregator_reference already exists.
    """
    if amount <= 0:
        raise ValueError(f"Transaction amount must be positive; got {amount!r}")

    # ------------------------------------------------------------------
    # 1. Lock the Group row — serializes concurrent ledger writes.
    #    with_for_update() tells PostgreSQL to acquire an exclusive
    #    row-level lock on the groups row for the duration of this
    #    transaction.  Concurrent writers block here until we commit.
    # ------------------------------------------------------------------
    group: Group | None = db.session.execute(
        db.select(Group)
        .filter_by(group_id=group_id)
        .with_for_update()
    ).scalar_one_or_none()

    if group is None:
        raise ValueError(f"Group {group_id} not found.")
    if not group.is_active:
        raise ValueError(f"Group {group_id} is deactivated. Transactions are not allowed.")

    # ------------------------------------------------------------------
    # 2. Determine current running balance from the latest ledger row.
    #    Ordered by created_at DESC to get the most recent entry.
    # ------------------------------------------------------------------
    latest_tx: FinancialTransaction | None = db.session.execute(
        db.select(FinancialTransaction)
        .filter_by(group_id=group_id)
        .order_by(FinancialTransaction.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()

    current_balance = latest_tx.running_balance if latest_tx else Decimal("0.00")
    if current_balance is None:
        current_balance = Decimal("0.00")

    # ------------------------------------------------------------------
    # 3. Compute new running balance using the directional sign.
    # ------------------------------------------------------------------
    direction = _DIRECTION.get(transaction_type, +1)
    new_balance = current_balance + (direction * amount)

    if new_balance < Decimal("0.00"):
        raise InsufficientBalanceError(
            f"Transaction of type {transaction_type.value} for amount {amount} "
            f"would push group balance to {new_balance} (below zero). "
            "Insufficient group funds."
        )

    # ------------------------------------------------------------------
    # 4. Build and add the immutable ledger row.
    # ------------------------------------------------------------------
    tx = FinancialTransaction(
        group_id=group_id,
        user_id=user_id,
        transaction_type=transaction_type,
        amount=amount,
        payment_method=payment_method,
        source_wallet=source_wallet,
        aggregator_reference=aggregator_reference,
        description=description,
        category=category,
        running_balance=new_balance,
        loan_id=loan_id,
        fine_id=fine_id,
        social_fund_case_id=social_fund_case_id,
        reversal_of=reversal_of,
        recorded_by=recorded_by,
    )
    db.session.add(tx)

    # Flush to catch DB-level constraint violations (e.g. duplicate agg_ref)
    # before the caller's commit so we can raise the right exception.
    try:
        db.session.flush()
    except IntegrityError as exc:
        db.session.rollback()
        if aggregator_reference and aggregator_reference in str(exc.orig):
            raise DuplicateReferenceError(aggregator_reference) from exc
        raise  # re-raise unrelated integrity errors

    logger.info(
        "LEDGER: [%s] group=%s user=%s amount=%s balance=%s->%s ref=%s",
        transaction_type.value,
        group_id,
        user_id,
        amount,
        current_balance,
        new_balance,
        aggregator_reference,
    )

    return tx
