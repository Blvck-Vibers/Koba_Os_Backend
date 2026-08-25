"""
services/social_fund_engine.py — Social Fund Business Logic Service
---------------------------------------------------------------------
Provides core business logic helpers for the Social Fund Engine:
  - Social Fund reserve pool accounting (collections vs disbursements)
  - Member eligibility, incident ceilings, and tenure checks
  - Claim state validations
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func

from app.extensions import db
from app.models.financial_transaction import FinancialTransaction, TransactionType
from app.models.group import Group
from app.models.group_member import GroupMember
from app.models.social_fund import SocialFundCase, SocialFundStatus

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Custom Exceptions
# ---------------------------------------------------------------------------

class SocialFundEligibilityError(Exception):
    """Raised when member fails incident ceiling or tenure requirements."""


class SocialFundLiquidityError(Exception):
    """Raised when Social Fund reserve pool balance is insufficient for payout."""


class SocialFundStateError(Exception):
    """Raised when an invalid state transition is attempted."""


# ---------------------------------------------------------------------------
# Internal Utilities
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Reserve Pool Accounting
# ---------------------------------------------------------------------------

def compute_social_fund_reserve(group_id: UUID) -> tuple[Decimal, Decimal, Decimal]:
    """
    Compute the Social Fund reserve pool metrics for a group.

    Returns:
        (reserve_balance, total_contributions, total_disbursements)
        All as Decimal TZS.

    Formulas:
        total_contributions = SUM(SOCIAL_FUND) - SUM(REVERSAL of SOCIAL_FUND)
        total_disbursements = SUM(EXPENSE where social_fund_case_id is not null)
                             - SUM(REVERSAL of social fund disbursements)
        reserve_balance     = total_contributions - total_disbursements
    """
    # 1. Total contributions (inflows)
    contrib_gross: Decimal = db.session.execute(
        db.select(func.coalesce(func.sum(FinancialTransaction.amount), 0)).filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.transaction_type == TransactionType.SOCIAL_FUND,
        )
    ).scalar_one()
    contrib_gross = Decimal(str(contrib_gross))

    # Social fund contribution reversals
    sf_inflow_subq = (
        db.select(FinancialTransaction.transaction_id).filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.transaction_type == TransactionType.SOCIAL_FUND,
        )
    ).subquery()

    contrib_reversals: Decimal = db.session.execute(
        db.select(func.coalesce(func.sum(FinancialTransaction.amount), 0)).filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.transaction_type == TransactionType.REVERSAL,
            FinancialTransaction.reversal_of.in_(
                db.select(sf_inflow_subq.c.transaction_id)
            ),
        )
    ).scalar_one()
    contrib_reversals = Decimal(str(contrib_reversals))
    total_contributions = contrib_gross - contrib_reversals

    # 2. Total disbursements (outflows)
    disb_gross: Decimal = db.session.execute(
        db.select(func.coalesce(func.sum(FinancialTransaction.amount), 0)).filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.social_fund_case_id.is_not(None),
            FinancialTransaction.transaction_type == TransactionType.EXPENSE,
        )
    ).scalar_one()
    disb_gross = Decimal(str(disb_gross))

    # Social fund disbursement reversals
    sf_outflow_subq = (
        db.select(FinancialTransaction.transaction_id).filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.social_fund_case_id.is_not(None),
            FinancialTransaction.transaction_type == TransactionType.EXPENSE,
        )
    ).subquery()

    disb_reversals: Decimal = db.session.execute(
        db.select(func.coalesce(func.sum(FinancialTransaction.amount), 0)).filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.transaction_type == TransactionType.REVERSAL,
            FinancialTransaction.reversal_of.in_(
                db.select(sf_outflow_subq.c.transaction_id)
            ),
        )
    ).scalar_one()
    disb_reversals = Decimal(str(disb_reversals))
    total_disbursements = disb_gross - disb_reversals

    reserve_balance = total_contributions - total_disbursements

    return reserve_balance, total_contributions, total_disbursements


# ---------------------------------------------------------------------------
# Eligibility & Tenure Verification
# ---------------------------------------------------------------------------

def verify_claim_eligibility(
    group: Group,
    member: GroupMember,
    amount_requested: Decimal,
    tenure_waived: bool = False,
) -> None:
    """
    Verify claim parameters against group policy rules.

    Raises:
        SocialFundEligibilityError: if amount exceeds group maximum per incident.
        SocialFundEligibilityError: if membership tenure is insufficient and not waived.
    """
    # 1. Incident ceiling check
    max_per_incident = Decimal(str(group.social_fund_max_per_incident))
    if amount_requested > max_per_incident:
        raise SocialFundEligibilityError(
            f"Requested amount ({amount_requested} TZS) exceeds the group's "
            f"maximum per incident limit ({max_per_incident} TZS)."
        )

    # 2. Membership tenure check (approx. 30 days per month)
    if not tenure_waived:
        req_months = group.social_fund_eligibility_months or 0
        if req_months > 0:
            member_since = member.created_at
            if member_since:
                days_active = (_utcnow() - member_since).days
                required_days = req_months * 30
                if days_active < required_days:
                    months_active = days_active // 30
                    raise SocialFundEligibilityError(
                        f"Member tenure ({months_active} months active) is less than the "
                        f"required {req_months} months for Social Fund claims. "
                        f"An executive may waive tenure eligibility if needed."
                    )
