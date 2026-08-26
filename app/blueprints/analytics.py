"""
blueprints/analytics.py — Dashboard Analytics & Historical Charts
-----------------------------------------------------------------
Provides aggregated time-series and portfolio data for:
  - Dashboard.tsx: savings growth, loan activity, member growth charts
  - AnalyticsPage.tsx: trend analysis, breakdowns

Routes:
  GET /api/groups/<group_id>/analytics        — Full dashboard analytics payload

All routes are guarded by @require_group_access (readable by all active members).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

from flask import Blueprint, jsonify
from flask_jwt_extended import jwt_required
from sqlalchemy import extract, func

from app.extensions import db, limiter
from app.models.financial_transaction import FinancialTransaction, TransactionType
from app.models.group import Group
from app.models.group_member import GroupMember
from app.models.loan import Loan, LoanStatus
from app.utils.rbac import require_group_access

logger = logging.getLogger(__name__)
bp = Blueprint("analytics", __name__, url_prefix="/api/groups")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _month_range(months_back: int = 6) -> list[tuple[int, int]]:
    """Return (year, month) tuples for the past N calendar months, oldest first."""
    today = date.today()
    result = []
    for i in range(months_back - 1, -1, -1):
        # manual month arithmetic — no dateutil dependency needed
        month = today.month - i
        year = today.year
        while month <= 0:
            month += 12
            year -= 1
        result.append((year, month))
    return result


def _short_month(year: int, month: int) -> str:
    return date(year, month, 1).strftime("%b")


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/analytics
# ---------------------------------------------------------------------------
@bp.get("/<group_id>/analytics")
@limiter.limit("30 per minute")
@jwt_required()
@require_group_access
def group_analytics(group_id: str):
    """
    GET /api/groups/<group_id>/analytics

    Returns a unified analytics payload for Dashboard.tsx and AnalyticsPage.tsx:
      savings_chart   : Monthly running balance & contributions (6 months)
      loan_activity   : Monthly disbursement vs repayment volumes (6 months)
      member_growth   : Active member count per month (6 months)
      loan_portfolio  : Breakdown by LoanStatus (count + principal sum)
      kpi_summary     : Total pool, outstanding loans, NPL ratio, repayment rate
    """
    gid = UUID(group_id)

    group: Group | None = db.session.get(Group, gid)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found or inactive."}), 404

    months = _month_range(6)

    savings_chart: list[dict] = []
    loan_activity: list[dict] = []
    member_growth: list[dict] = []

    for year, month in months:
        label = _short_month(year, month)

        # Savings: latest running_balance in that month
        balance = db.session.execute(
            db.select(FinancialTransaction.running_balance)
            .filter(
                FinancialTransaction.group_id == gid,
                extract("year",  FinancialTransaction.created_at) == year,
                extract("month", FinancialTransaction.created_at) == month,
            )
            .order_by(FinancialTransaction.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        # Monthly contribution inflows (SHARE_PURCHASE + SOCIAL_FUND)
        contrib = db.session.execute(
            db.select(func.coalesce(func.sum(FinancialTransaction.amount), Decimal("0")))
            .filter(
                FinancialTransaction.group_id == gid,
                FinancialTransaction.transaction_type.in_([
                    TransactionType.SHARE_PURCHASE,
                    TransactionType.SOCIAL_FUND,
                ]),
                extract("year",  FinancialTransaction.created_at) == year,
                extract("month", FinancialTransaction.created_at) == month,
            )
        ).scalar_one()
        savings_chart.append({
            "month":         label,
            "savings":       float(balance) if balance is not None else None,
            "contributions": float(contrib),
        })

        # Monthly loan disbursed vs repaid
        disbursed = db.session.execute(
            db.select(func.coalesce(func.sum(FinancialTransaction.amount), Decimal("0")))
            .filter(
                FinancialTransaction.group_id == gid,
                FinancialTransaction.transaction_type == TransactionType.LOAN_DISBURSEMENT,
                extract("year",  FinancialTransaction.created_at) == year,
                extract("month", FinancialTransaction.created_at) == month,
            )
        ).scalar_one()
        repaid = db.session.execute(
            db.select(func.coalesce(func.sum(FinancialTransaction.amount), Decimal("0")))
            .filter(
                FinancialTransaction.group_id == gid,
                FinancialTransaction.transaction_type == TransactionType.LOAN_REPAYMENT,
                extract("year",  FinancialTransaction.created_at) == year,
                extract("month", FinancialTransaction.created_at) == month,
            )
        ).scalar_one()
        loan_activity.append({"month": label, "disbursed": float(disbursed), "repaid": float(repaid)})

        # Member count: active members who joined before end of this month
        cutoff_year  = year + (month // 12)
        cutoff_month = (month % 12) + 1
        cutoff = date(cutoff_year, cutoff_month, 1)
        count = db.session.execute(
            db.select(func.count(GroupMember.user_id))
            .filter(
                GroupMember.group_id == gid,
                GroupMember.is_active.is_(True),
                func.date(GroupMember.created_at) < cutoff,
            )
        ).scalar_one()
        member_growth.append({"month": label, "members": count})

    # Loan portfolio breakdown by status
    STATUS_COLORS = {
        LoanStatus.PENDING:   "#94A3B8",
        LoanStatus.APPROVED:  "#60A5FA",
        LoanStatus.ACTIVE:    "#009966",
        LoanStatus.OVERDUE:   "#EF4444",
        LoanStatus.COMPLETED: "#10B981",
        LoanStatus.REJECTED:  "#F97316",
    }
    GUARANTOR_COLOR = "#A78BFA"

    loan_portfolio: list[dict] = []
    for status in [
        LoanStatus.PENDING, LoanStatus.APPROVED, LoanStatus.ACTIVE,
        LoanStatus.OVERDUE, LoanStatus.COMPLETED, LoanStatus.REJECTED,
    ]:
        row = db.session.execute(
            db.select(
                func.count(Loan.loan_id),
                func.coalesce(func.sum(Loan.principal_amount), Decimal("0")),
            ).filter(Loan.group_id == gid, Loan.status == status)
        ).one()
        loan_portfolio.append({
            "name":  status.value,
            "count": row[0],
            "value": float(row[1]),
            "fill":  STATUS_COLORS[status],
        })

    # KPI summary
    latest_tx = db.session.execute(
        db.select(FinancialTransaction.running_balance)
        .filter_by(group_id=gid)
        .order_by(FinancialTransaction.created_at.desc(), FinancialTransaction.transaction_id.desc())
        .limit(1)
    ).scalar_one_or_none()
    cash_balance = latest_tx if latest_tx is not None else Decimal("0.00")

    outstanding = db.session.execute(
        db.select(func.coalesce(func.sum(Loan.outstanding_balance), Decimal("0")))
        .filter(Loan.group_id == gid, Loan.status.in_([LoanStatus.ACTIVE, LoanStatus.OVERDUE]))
    ).scalar_one()

    total_pool_capital = float(cash_balance + outstanding)

    total_loan_count = db.session.execute(
        db.select(func.count(Loan.loan_id))
        .filter(Loan.group_id == gid, Loan.status.in_([
            LoanStatus.ACTIVE, LoanStatus.OVERDUE, LoanStatus.COMPLETED,
        ]))
    ).scalar_one()

    overdue_count = db.session.execute(
        db.select(func.count(Loan.loan_id))
        .filter(Loan.group_id == gid, Loan.status == LoanStatus.OVERDUE)
    ).scalar_one()

    completed_count = db.session.execute(
        db.select(func.count(Loan.loan_id))
        .filter(Loan.group_id == gid, Loan.status == LoanStatus.COMPLETED)
    ).scalar_one()

    npl_ratio = round(overdue_count / total_loan_count * 100, 1) if total_loan_count else 0.0
    repayment_rate = round(completed_count / total_loan_count * 100, 1) if total_loan_count else 100.0

    total_members = db.session.execute(
        db.select(func.count(GroupMember.user_id))
        .filter(GroupMember.group_id == gid, GroupMember.is_active.is_(True))
    ).scalar_one()

    return jsonify({
        "group_id":      group_id,
        "generated_at":  datetime.now(timezone.utc).isoformat(),
        "savings_chart": savings_chart,
        "loan_activity": loan_activity,
        "member_growth": member_growth,
        "loan_portfolio": loan_portfolio,
        "kpi_summary": {
            "total_pool_capital":   total_pool_capital,
            "outstanding_loans":    float(outstanding),
            "total_active_members": total_members,
            "npl_ratio":            npl_ratio,
            "repayment_rate":       repayment_rate,
        },
    }), 200
