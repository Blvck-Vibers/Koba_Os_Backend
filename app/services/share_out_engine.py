"""
services/share_out_engine.py — End-of-Cycle Share-Out Engine Service
---------------------------------------------------------------------
Implements the core financial algorithms for VICOBA end-of-cycle share-out:
  - Total shares and base share capital calculation
  - Social Fund ring-fencing
  - Distributable pool, profit, and dividend per share calculation
  - Member entitlement, loan/fine liability netting, and net payouts
  - Atomic execution with pessimistic group-row locking
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from uuid import UUID

from sqlalchemy import func

from app.extensions import db
from app.models.financial_transaction import (
    FinancialTransaction,
    PaymentMethod,
    TransactionType,
)
from app.models.fine import Fine, FineStatus
from app.models.group import Group
from app.models.group_member import GroupMember
from app.models.loan import Loan, LoanStatus
from app.models.user import User
from app.services.ledger import (
    InsufficientBalanceError,
    record_transaction,
)
from app.services.loan_engine import (
    apply_repayment,
    compute_net_savings,
)
from app.services.social_fund_engine import compute_social_fund_reserve

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Custom Exceptions
# ---------------------------------------------------------------------------

class ShareOutError(Exception):
    """General exception for share-out calculation or execution errors."""


# ---------------------------------------------------------------------------
# Share-Out Preview Computation
# ---------------------------------------------------------------------------

def preview_share_out(group_id: UUID) -> dict:
    """
    Calculate the end-of-cycle financial position and member payout breakdown.

    Returns a detailed preview dictionary without committing any mutations.
    """
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        raise ShareOutError("Group not found or inactive.")

    share_value = Decimal(str(group.share_value))

    # 1. Load all active group members
    members = db.session.execute(
        db.select(GroupMember).filter_by(group_id=group_id, is_active=True)
    ).scalars().all()

    if not members:
        raise ShareOutError("Group has no active members.")

    user_ids = [m.user_id for m in members]
    users = db.session.execute(
        db.select(User).where(User.user_id.in_(user_ids))
    ).scalars().all()
    user_map = {u.user_id: u.full_name for u in users}

    # 2. Compute net share savings & share count per member
    member_shares_map: dict[UUID, tuple[int, Decimal]] = {}
    total_shares = 0
    total_base_savings = Decimal("0.00")

    for m in members:
        net_savings = compute_net_savings(group_id, m.user_id)
        if net_savings > Decimal("0"):
            shares_count = int((net_savings / share_value).to_integral_value(rounding=ROUND_DOWN))
            base_savings = Decimal(shares_count) * share_value
        else:
            shares_count = 0
            base_savings = Decimal("0.00")

        member_shares_map[m.user_id] = (shares_count, base_savings)
        total_shares += shares_count
        total_base_savings += base_savings

    if total_shares == 0:
        raise ShareOutError("Group has no member shares to distribute (total shares = 0).")

    # 3. Determine current group cash liquidity
    latest_tx: FinancialTransaction | None = db.session.execute(
        db.select(FinancialTransaction)
        .filter_by(group_id=group_id)
        .order_by(FinancialTransaction.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    current_cash_balance = Decimal(str(latest_tx.running_balance)) if latest_tx and latest_tx.running_balance else Decimal("0.00")

    # 4. Ring-fence Social Fund reserve
    social_fund_reserve, _, _ = compute_social_fund_reserve(group_id)
    if social_fund_reserve < Decimal("0.00"):
        social_fund_reserve = Decimal("0.00")

    # 5. Distributable Pool & Dividend Calculations
    distributable_pool = max(Decimal("0.00"), current_cash_balance - social_fund_reserve)
    net_profit = max(Decimal("0.00"), distributable_pool - total_base_savings)

    value_per_share = (distributable_pool / Decimal(total_shares)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    dividend_per_share = max(Decimal("0.00"), value_per_share - share_value)

    # 6. Load Member Liabilities (Active Loans & Unpaid Fines)
    # Active / Overdue Loans
    active_loans = db.session.execute(
        db.select(Loan).filter(
            Loan.group_id == group_id,
            Loan.status.in_([LoanStatus.ACTIVE, LoanStatus.OVERDUE]),
        )
    ).scalars().all()
    member_loans_map: dict[UUID, list[Loan]] = {uid: [] for uid in user_ids}
    for l in active_loans:
        if l.member_id in member_loans_map:
            member_loans_map[l.member_id].append(l)

    # Pending Fines
    pending_fines = db.session.execute(
        db.select(Fine).filter_by(group_id=group_id, status=FineStatus.PENDING)
    ).scalars().all()
    member_fines_map: dict[UUID, list[Fine]] = {uid: [] for uid in user_ids}
    for f in pending_fines:
        if f.member_id in member_fines_map:
            member_fines_map[f.member_id].append(f)

    # 7. Compute per-member breakdown
    member_breakdowns = []
    total_net_payouts = Decimal("0.00")
    total_loan_offsets = Decimal("0.00")
    total_fine_offsets = Decimal("0.00")

    for m in members:
        uid = m.user_id
        shares_count, base_savings = member_shares_map[uid]
        earned_dividend = (Decimal(shares_count) * dividend_per_share).quantize(Decimal("0.01"))
        gross_entitlement = (Decimal(shares_count) * value_per_share).quantize(Decimal("0.01"))

        # Calculate liabilities
        loans = member_loans_map.get(uid, [])
        fines = member_fines_map.get(uid, [])

        loan_liabilities = sum((Decimal(str(l.outstanding_balance)) for l in loans), Decimal("0.00"))
        fine_liabilities = sum((Decimal(str(f.amount)) for f in fines), Decimal("0.00"))
        total_liabilities = loan_liabilities + fine_liabilities

        # Netting calculation
        if gross_entitlement >= total_liabilities:
            net_payout = gross_entitlement - total_liabilities
            loan_offset = loan_liabilities
            fine_offset = fine_liabilities
            uncovered_liabilities = Decimal("0.00")
        else:
            net_payout = Decimal("0.00")
            uncovered_liabilities = total_liabilities - gross_entitlement
            # Offset loans first, then fines
            loan_offset = min(gross_entitlement, loan_liabilities)
            remaining_for_fines = gross_entitlement - loan_offset
            fine_offset = min(remaining_for_fines, fine_liabilities)

        total_net_payouts += net_payout
        total_loan_offsets += loan_offset
        total_fine_offsets += fine_offset

        member_breakdowns.append({
            "member_id": str(uid),
            "member_name": user_map.get(uid),
            "shares_count": shares_count,
            "base_savings": str(base_savings),
            "earned_dividend": str(earned_dividend),
            "gross_entitlement": str(gross_entitlement),
            "loan_liabilities": str(loan_liabilities),
            "fine_liabilities": str(fine_liabilities),
            "total_liabilities": str(total_liabilities),
            "loan_offset": str(loan_offset),
            "fine_offset": str(fine_offset),
            "net_payout": str(net_payout),
            "uncovered_liabilities": str(uncovered_liabilities),
        })

    return {
        "group_id": str(group_id),
        "group_name": group.name,
        "share_value": str(share_value),
        "total_shares": total_shares,
        "total_base_savings": str(total_base_savings),
        "current_cash_balance": str(current_cash_balance),
        "social_fund_reserve": str(social_fund_reserve),
        "distributable_pool": str(distributable_pool),
        "net_profit": str(net_profit),
        "value_per_share": str(value_per_share),
        "dividend_per_share": str(dividend_per_share),
        "total_net_payouts": str(total_net_payouts),
        "total_loan_offsets": str(total_loan_offsets),
        "total_fine_offsets": str(total_fine_offsets),
        "members": member_breakdowns,
    }


# ---------------------------------------------------------------------------
# Share-Out Execution
# ---------------------------------------------------------------------------

def execute_share_out(
    *,
    group_id: UUID,
    executor_id: UUID,
    payment_method: PaymentMethod = PaymentMethod.CASH,
    settle_liabilities: bool = True,
    source_wallet: str | None = None,
    aggregator_reference: str | None = None,
    notes: str | None = None,
) -> dict:
    """
    Atomically execute the end-of-cycle share-out distribution:
      1. Locks Group row with SELECT FOR UPDATE.
      2. Computes the preview under lock.
      3. Verifies cash liquidity >= total_net_payouts.
      4. Auto-settles loans and fines if settle_liabilities is True.
      5. Records EXPENSE outflow ledger transactions for members with net_payout > 0.
      6. Commits session.
    """
    # 1. Pessimistic Lock on Group row
    group: Group | None = db.session.execute(
        db.select(Group).filter_by(group_id=group_id).with_for_update()
    ).scalar_one_or_none()

    if not group or not group.is_active:
        raise ShareOutError("Group not found or inactive.")

    # 2. Run calculation under lock
    calc = preview_share_out(group_id)
    total_cash_needed = Decimal(calc["total_net_payouts"])
    current_cash = Decimal(calc["current_cash_balance"])

    if total_cash_needed > current_cash:
        raise InsufficientBalanceError(
            f"Insufficient group liquidity for share-out. "
            f"Total net cash needed: {total_cash_needed} TZS, Current cash balance: {current_cash} TZS."
        )

    # 3. Liability Auto-Settlement
    settled_loans_count = 0
    settled_fines_count = 0

    if settle_liabilities:
        for m_info in calc["members"]:
            uid = UUID(m_info["member_id"])
            loan_offset = Decimal(m_info["loan_offset"])
            fine_offset = Decimal(m_info["fine_offset"])

            # Settle loans
            if loan_offset > Decimal("0.00"):
                member_loans = db.session.execute(
                    db.select(Loan).filter(
                        Loan.group_id == group_id,
                        Loan.member_id == uid,
                        Loan.status.in_([LoanStatus.ACTIVE, LoanStatus.OVERDUE]),
                    ).order_by(Loan.requested_at.asc())
                ).scalars().all()

                remaining_offset = loan_offset
                for l in member_loans:
                    if remaining_offset <= Decimal("0.00"):
                        break
                    pay = min(remaining_offset, Decimal(str(l.outstanding_balance)))
                    apply_repayment(
                        loan_id=l.loan_id,
                        payment_amount=pay,
                        recorded_by=executor_id,
                        payment_method=payment_method.value,
                    )
                    # Record LOAN_REPAYMENT ledger inflow
                    record_transaction(
                        group_id=group_id,
                        transaction_type=TransactionType.LOAN_REPAYMENT,
                        amount=pay,
                        recorded_by=executor_id,
                        user_id=uid,
                        loan_id=l.loan_id,
                        payment_method=payment_method,
                        description=f"Share-out liability settlement — Loan {str(l.loan_id)[:8]}",
                        category="Loan Repayment",
                    )
                    remaining_offset -= pay
                    settled_loans_count += 1

            # Settle fines
            if fine_offset > Decimal("0.00"):
                member_fines = db.session.execute(
                    db.select(Fine).filter_by(
                        group_id=group_id,
                        member_id=uid,
                        status=FineStatus.PENDING,
                    ).order_by(Fine.created_at.asc())
                ).scalars().all()

                remaining_fine_offset = fine_offset
                now = datetime.now(timezone.utc)
                for f in member_fines:
                    if remaining_fine_offset <= Decimal("0.00"):
                        break
                    f_amt = Decimal(str(f.amount))
                    if remaining_fine_offset >= f_amt:
                        f.status = FineStatus.PAID
                        f.paid_at = now
                        f.recorded_by = executor_id
                        record_transaction(
                            group_id=group_id,
                            transaction_type=TransactionType.FINE_PAYMENT,
                            amount=f_amt,
                            recorded_by=executor_id,
                            user_id=uid,
                            fine_id=f.fine_id,
                            payment_method=payment_method,
                            description=f"Share-out liability settlement — Fine {str(f.fine_id)[:8]}",
                            category="Fine Payment",
                        )
                        remaining_fine_offset -= f_amt
                        settled_fines_count += 1

    # 4. Record EXPENSE Outflow transactions for member net payouts
    payout_transactions = []
    for m_info in calc["members"]:
        uid = UUID(m_info["member_id"])
        net_amt = Decimal(m_info["net_payout"])
        if net_amt > Decimal("0.00"):
            tx = record_transaction(
                group_id=group_id,
                transaction_type=TransactionType.EXPENSE,
                amount=net_amt,
                recorded_by=executor_id,
                user_id=uid,
                payment_method=payment_method,
                source_wallet=source_wallet,
                aggregator_reference=aggregator_reference,
                description=f"End-of-Cycle Share-Out Payout ({m_info['member_name']})",
                category="Share-Out Distribution",
            )
            payout_transactions.append({
                "transaction_id": str(tx.transaction_id),
                "member_id": str(uid),
                "member_name": m_info["member_name"],
                "amount": str(net_amt),
                "running_balance": str(tx.running_balance),
            })

    db.session.commit()

    return {
        "group_id": str(group_id),
        "executed_at": datetime.now(timezone.utc).isoformat(),
        "total_shares": calc["total_shares"],
        "value_per_share": calc["value_per_share"],
        "dividend_per_share": calc["dividend_per_share"],
        "total_net_distributed": str(total_cash_needed),
        "payouts_count": len(payout_transactions),
        "settled_loans_count": settled_loans_count,
        "settled_fines_count": settled_fines_count,
        "payout_transactions": payout_transactions,
    }
