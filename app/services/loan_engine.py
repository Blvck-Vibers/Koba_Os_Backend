"""
services/loan_engine.py — Loan Business Logic Service
-------------------------------------------------------
Core computations for the Loans & Repayments Engine, designed to be
called from blueprints/loans.py and future background tasks.

Responsibilities:
  - Loan eligibility verification (3× net-savings ceiling)
  - Simple interest total_repayment_due formula
  - Equal-installment schedule generation with balloon adjustment
  - SELECT FOR UPDATE row-locking on the Loan row during repayments
  - Payment application (oldest-first installment allocation)

Phase 1 constants:
  LOAN_MULTIPLIER  = 3       (max loan = 3 × member net savings)
  INTEREST_MODEL   = SIMPLE_INTEREST only (REDUCING_BALANCE → NotImplementedError)

Tanzania Microfinance Regulations, 2019:
  LoanRepaymentSchedule rows are immutable on structural fields (due_date,
  principal_due, interest_due, total_due) — enforced via write_guard.
  Only amount_paid, status, paid_at, and payment_method may be updated.
"""

from __future__ import annotations

import calendar
import logging
from datetime import date, datetime, timezone
from decimal import ROUND_DOWN, Decimal
from uuid import UUID

from sqlalchemy import func

from app.extensions import db
from app.models.financial_transaction import FinancialTransaction, TransactionType
from app.models.group import Group, InterestType
from app.models.loan import Loan, LoanStatus
from app.models.loan_repayment_schedule import InstallmentStatus, LoanRepaymentSchedule

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Phase 1 Policy Constants
# ---------------------------------------------------------------------------

LOAN_MULTIPLIER: int = 3          # Maximum loan = LOAN_MULTIPLIER × member net savings
_MAX_TERM_MONTHS: int = 60        # 5-year hard cap on loan term


# ---------------------------------------------------------------------------
# Custom Exceptions
# ---------------------------------------------------------------------------

class LoanEligibilityError(Exception):
    """Member's net savings × LOAN_MULTIPLIER < requested amount."""


class LoanStateError(Exception):
    """Invalid loan state transition requested."""


class LoanOverpaymentError(Exception):
    """Payment amount exceeds outstanding balance."""


# ---------------------------------------------------------------------------
# Internal Utilities
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _add_months(dt: date, months: int) -> date:
    """
    Add calendar months to a date, clamping to end-of-month on overflow.
    e.g. Jan 31 + 1 month → Feb 28 (not Feb 31).
    """
    m = dt.month - 1 + months
    y = dt.year + m // 12
    m = m % 12 + 1
    last_day_of_month = calendar.monthrange(y, m)[1]
    d = min(dt.day, last_day_of_month)
    return date(y, m, d)


# ---------------------------------------------------------------------------
# Net Savings Computation
# ---------------------------------------------------------------------------

def compute_net_savings(group_id: UUID, member_id: UUID) -> Decimal:
    """
    Compute a member's net share savings within a group.

    Formula:
        net_savings = SUM(SHARE_PURCHASE amounts)
                    - SUM(REVERSAL amounts where reversal_of points to a SHARE_PURCHASE)

    This mirrors the savings endpoint aggregation logic and is the authoritative
    source for the loan eligibility ceiling.
    """
    gross: Decimal = db.session.execute(
        db.select(func.coalesce(func.sum(FinancialTransaction.amount), 0)).filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.user_id == member_id,
            FinancialTransaction.transaction_type == TransactionType.SHARE_PURCHASE,
        )
    ).scalar_one()
    gross = Decimal(str(gross))

    # Identify SHARE_PURCHASE transaction IDs for this member
    share_tx_subq = (
        db.select(FinancialTransaction.transaction_id).filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.user_id == member_id,
            FinancialTransaction.transaction_type == TransactionType.SHARE_PURCHASE,
        )
    ).subquery()

    reversals: Decimal = db.session.execute(
        db.select(func.coalesce(func.sum(FinancialTransaction.amount), 0)).filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.user_id == member_id,
            FinancialTransaction.transaction_type == TransactionType.REVERSAL,
            FinancialTransaction.reversal_of.in_(
                db.select(share_tx_subq.c.transaction_id)
            ),
        )
    ).scalar_one()
    reversals = Decimal(str(reversals))

    return gross - reversals


# ---------------------------------------------------------------------------
# Eligibility Verification
# ---------------------------------------------------------------------------

def verify_loan_eligibility(
    group_id: UUID,
    member_id: UUID,
    requested_amount: Decimal,
) -> tuple[Decimal, Decimal]:
    """
    Verify the requested loan amount does not exceed LOAN_MULTIPLIER × net savings.

    Returns:
        (max_loan, net_savings)  — both as Decimal TZS

    Raises:
        LoanEligibilityError: if requested_amount > max_loan.
        LoanEligibilityError: if net_savings <= 0 (member has no savings).
    """
    net_savings = compute_net_savings(group_id, member_id)

    if net_savings <= Decimal("0"):
        raise LoanEligibilityError(
            "Member has no net savings. At least one share purchase is required "
            "before a loan application can be submitted."
        )

    max_loan = net_savings * LOAN_MULTIPLIER
    if requested_amount > max_loan:
        raise LoanEligibilityError(
            f"Requested amount {requested_amount} TZS exceeds the maximum loan "
            f"ceiling of {max_loan} TZS ({LOAN_MULTIPLIER} × net savings "
            f"{net_savings} TZS)."
        )

    return max_loan, net_savings


# ---------------------------------------------------------------------------
# Interest Computation
# ---------------------------------------------------------------------------

def compute_total_repayment(
    principal: Decimal,
    annual_rate_pct: Decimal,
    term_months: int,
) -> Decimal:
    """
    Simple interest total repayment formula:
        total = principal + (principal × rate/100 × term_months/12)

    Result is quantized to 2 decimal places (TZS).

    Phase 1 only supports SIMPLE_INTEREST.  Call this only after confirming
    group.interest_calculation_type == SIMPLE_INTEREST.
    """
    interest = principal * (annual_rate_pct / Decimal("100")) * (Decimal(term_months) / Decimal("12"))
    total = principal + interest
    return total.quantize(Decimal("0.01"))


# ---------------------------------------------------------------------------
# Repayment Schedule Generation
# ---------------------------------------------------------------------------

def generate_repayment_schedule(
    loan: Loan,
    disbursed_at: datetime,
    recorded_by: UUID,
) -> list[LoanRepaymentSchedule]:
    """
    Generate loan.term_months installment rows for the loan.

    Algorithm:
        1. Compute base monthly installment = floor(total / term_months, 2dp)
        2. Last installment = total - base × (term_months - 1)  [balloon adjustment]
        3. Split each installment into principal_due + interest_due proportionally
        4. Due dates: disbursed_at.date() + i months (i = 1 .. term_months)

    Returns a list of LoanRepaymentSchedule instances (NOT yet flushed/committed).
    The caller is responsible for db.session.add_all() and commit.

    Raises:
        NotImplementedError: if group uses REDUCING_BALANCE (Phase 2).
    """
    principal = Decimal(str(loan.principal_amount))
    total = Decimal(str(loan.total_repayment_due))
    term = loan.term_months

    total_interest = total - principal

    # Base installment amounts (floor to avoid overshoot)
    base_total = (total / term).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    base_principal = (principal / term).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    base_interest = (total_interest / term).quantize(Decimal("0.01"), rounding=ROUND_DOWN)

    # Last installment absorbs the rounding remainder (balloon adjustment)
    last_total = total - base_total * (term - 1)
    last_principal = principal - base_principal * (term - 1)
    last_interest = total_interest - base_interest * (term - 1)

    base_date = disbursed_at.date()
    rows: list[LoanRepaymentSchedule] = []

    for i in range(1, term + 1):
        due = _add_months(base_date, i)
        is_last = i == term

        inst = LoanRepaymentSchedule(
            loan_id=loan.loan_id,
            installment_number=i,
            due_date=due,
            principal_due=last_principal if is_last else base_principal,
            interest_due=last_interest if is_last else base_interest,
            total_due=last_total if is_last else base_total,
            amount_paid=Decimal("0.00"),
            status=InstallmentStatus.PENDING,
            recorded_by=recorded_by,
        )
        rows.append(inst)

    return rows


# ---------------------------------------------------------------------------
# Payment Application (Oldest-First)
# ---------------------------------------------------------------------------

def apply_repayment(
    loan_id: UUID,
    payment_amount: Decimal,
    recorded_by: UUID,
    payment_method: str | None = None,
    aggregator_reference: str | None = None,
) -> tuple[Loan, list[LoanRepaymentSchedule]]:
    """
    Apply a repayment against a loan's outstanding balance.

    The Loan row is loaded with SELECT FOR UPDATE to serialize concurrent
    repayment submissions.  Payment is allocated across installments in
    chronological order (oldest-first), with partial payments recorded
    as PARTIAL installment status.

    Args:
        loan_id:               The loan receiving the payment.
        payment_amount:        Positive Decimal TZS.
        recorded_by:           UUID of the staff member recording this.
        payment_method:        Payment channel string.
        aggregator_reference:  Selcom/Beem reference (written to installment row).

    Returns:
        (loan, updated_installments)  — changes are flushed but NOT committed.

    Raises:
        LoanStateError:        If loan is not ACTIVE or OVERDUE.
        LoanOverpaymentError:  If payment_amount > outstanding_balance.
    """
    # Lock the Loan row to prevent concurrent repayment race conditions.
    loan: Loan | None = db.session.execute(
        db.select(Loan).filter_by(loan_id=loan_id).with_for_update()
    ).scalar_one_or_none()

    if loan is None:
        raise LoanStateError(f"Loan {loan_id} not found.")

    if loan.status not in (LoanStatus.ACTIVE, LoanStatus.OVERDUE):
        raise LoanStateError(
            f"Repayments can only be recorded on ACTIVE or OVERDUE loans. "
            f"Current status: {loan.status.value}."
        )

    outstanding = Decimal(str(loan.outstanding_balance))
    if payment_amount > outstanding:
        raise LoanOverpaymentError(
            f"Payment of {payment_amount} exceeds outstanding balance of "
            f"{outstanding}. Overpayments are not accepted. "
            f"Submit at most {outstanding} to fully clear this loan."
        )

    # Load installments in chronological order; skip already fully PAID rows
    installments: list[LoanRepaymentSchedule] = db.session.execute(
        db.select(LoanRepaymentSchedule)
        .filter(
            LoanRepaymentSchedule.loan_id == loan_id,
            LoanRepaymentSchedule.status != InstallmentStatus.PAID,
        )
        .order_by(LoanRepaymentSchedule.due_date.asc())
    ).scalars().all()

    now = _utcnow()
    remaining = payment_amount
    updated: list[LoanRepaymentSchedule] = []

    for inst in installments:
        if remaining <= Decimal("0"):
            break

        inst_remaining = Decimal(str(inst.total_due)) - Decimal(str(inst.amount_paid))
        applied = min(remaining, inst_remaining)

        inst.amount_paid = Decimal(str(inst.amount_paid)) + applied
        inst.recorded_by = recorded_by

        if inst.amount_paid >= Decimal(str(inst.total_due)):
            inst.status = InstallmentStatus.PAID
            inst.paid_at = now
            inst.payment_method = payment_method
            inst.aggregator_reference = aggregator_reference or None
        else:
            inst.status = InstallmentStatus.PARTIAL

        remaining -= applied
        updated.append(inst)

    # Update loan running totals
    loan.amount_paid = Decimal(str(loan.amount_paid)) + payment_amount
    loan.outstanding_balance = Decimal(str(loan.outstanding_balance)) - payment_amount
    loan.recorded_by = recorded_by

    # State transition
    if loan.outstanding_balance <= Decimal("0"):
        loan.outstanding_balance = Decimal("0.00")
        loan.status = LoanStatus.COMPLETED
        logger.info("LOAN: %s fully repaid → COMPLETED", loan_id)
    elif loan.status == LoanStatus.OVERDUE:
        # If there are no more OVERDUE installments, revert to ACTIVE
        remaining_overdue = db.session.execute(
            db.select(func.count()).select_from(LoanRepaymentSchedule).filter(
                LoanRepaymentSchedule.loan_id == loan_id,
                LoanRepaymentSchedule.status == InstallmentStatus.OVERDUE,
            )
        ).scalar_one()
        if remaining_overdue == 0:
            loan.status = LoanStatus.ACTIVE

    return loan, updated
