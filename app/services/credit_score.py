"""
services/credit_score.py — Member Financial Health Score Engine
---------------------------------------------------------------
Implements Blueprint §2.2 credit scoring matrix:

    S = (0.20 × A) + (0.30 × C) + (0.40 × R) + (0.10 × G)

Where all sub-scores are normalized to [0.0, 1.0] before weighting,
and S is rounded to an integer in [0, 100].

Sub-score definitions
---------------------
A (Attendance Coefficient):
    sessions_attended / total_group_sessions
    ATTENDED + LATE rows both count as "attended" in the credit matrix.
    Computed globally across all groups the user participates in.

C (Contribution/Savings Consistency):
    total_shares_purchased / max_possible_shares
    max_possible_shares = max_shares_per_meeting × total_sessions_attended
    Capped at 1.0 if the member purchased more than the theoretical max.

R (Repayment Reliability Score):
    Per-installment score: R_i = max(0, 100 - (days_late × 5))
      - On time or early: R_i = 100
      - 20+ days late:    R_i = 0
    Aggregate R = mean(R_i) / 100   → [0.0, 1.0]
    Computed across ALL the user's repayment schedule rows (all groups).

G (Guarantor Risk / Governance Score):
    Average of compliance rates of the user's guaranteed loans.
    compliance_rate per loan = 1.0 if loan.status == COMPLETED else 0.0
    If no guarantees exist, G defaults to 1.0 (no risk evidence).

Output
------
  - Writes the score to User.current_credit_score (fast-read column)
  - Inserts one CreditScoreLog row per call (append-only audit trail)
  - Returns the score summary dict for use in API responses

Usage
-----
    from app.services.credit_score import compute_and_record_credit_score
    result = compute_and_record_credit_score(user_id=some_uuid)
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from uuid import UUID

from sqlalchemy import func

from app.extensions import db
from app.models.credit_score_log import CreditScoreLog
from app.models.financial_transaction import FinancialTransaction, TransactionType
from app.models.group import Group
from app.models.group_member import GroupMember
from app.models.loan import Loan, LoanStatus
from app.models.loan_guarantor import LoanGuarantor
from app.models.loan_repayment_schedule import InstallmentStatus, LoanRepaymentSchedule
from app.models.meeting_attendee import AttendanceStatus, MeetingAttendee
from app.models.user import User

logger = logging.getLogger(__name__)


class CreditScoreError(Exception):
    """Raised when credit score calculation encounters an unrecoverable error."""


# ---------------------------------------------------------------------------
# Sub-score calculators
# ---------------------------------------------------------------------------

def _compute_a(user_id: UUID) -> tuple[float, dict[str, Any]]:
    """
    A: Attendance Coefficient
    sessions_attended (ATTENDED + LATE) / total_group_sessions (all groups combined).
    """
    total_sessions = db.session.execute(
        db.select(func.count(MeetingAttendee.attendee_id))
        .filter(MeetingAttendee.member_id == user_id)
    ).scalar_one() or 0

    attended = db.session.execute(
        db.select(func.count(MeetingAttendee.attendee_id))
        .filter(
            MeetingAttendee.member_id == user_id,
            MeetingAttendee.status.in_([AttendanceStatus.ATTENDED, AttendanceStatus.LATE]),
        )
    ).scalar_one() or 0

    score_a = min(1.0, attended / total_sessions) if total_sessions > 0 else 1.0
    return round(score_a, 4), {
        "sessions_attended": attended,
        "total_sessions":    total_sessions,
    }


def _compute_c(user_id: UUID) -> tuple[float, dict[str, Any]]:
    """
    C: Contribution / Savings Consistency
    Total shares purchased (via SHARE_PURCHASE transactions) vs. maximum
    theoretically purchasable shares (max_shares_per_meeting × attended sessions).
    """
    # Total TZS worth of shares bought by this user across all groups
    shares_purchased_tzs = db.session.execute(
        db.select(func.coalesce(func.sum(FinancialTransaction.amount), Decimal("0")))
        .filter(
            FinancialTransaction.user_id == user_id,
            FinancialTransaction.transaction_type == TransactionType.SHARE_PURCHASE,
        )
    ).scalar_one()

    # For each group, compute max possible shares = share_value × max_shares_per_meeting × attended_sessions
    memberships = db.session.execute(
        db.select(GroupMember.group_id, GroupMember.is_active)
        .filter(GroupMember.user_id == user_id)
    ).all()

    max_possible_tzs = Decimal("0")
    for membership in memberships:
        group = db.session.get(Group, membership.group_id)
        if not group:
            continue

        attended_in_group = db.session.execute(
            db.select(func.count(MeetingAttendee.attendee_id))
            .join(
                db.select(db.text("meetings.meeting_id"))
                .select_from(db.text("meetings"))
                .filter(db.text("meetings.group_id = :gid"))
                .scalar_subquery().alias("grp_meetings"),  # type: ignore
                MeetingAttendee.meeting_id == db.column("meeting_id"),
            )
            .filter(
                MeetingAttendee.member_id == user_id,
                MeetingAttendee.status.in_([AttendanceStatus.ATTENDED, AttendanceStatus.LATE]),
            )
        ).scalar_one() or 0

        # Simpler: use attended_in_group via raw count filtered by meeting.group_id
        # using explicit join through Meeting FK
        from app.models.meeting import Meeting
        attended_in_group = db.session.execute(
            db.select(func.count(MeetingAttendee.attendee_id))
            .join(Meeting, MeetingAttendee.meeting_id == Meeting.meeting_id)
            .filter(
                MeetingAttendee.member_id == user_id,
                Meeting.group_id == group.group_id,
                MeetingAttendee.status.in_([AttendanceStatus.ATTENDED, AttendanceStatus.LATE]),
            )
        ).scalar_one() or 0

        max_possible_tzs += (
            Decimal(str(group.share_value)) *
            Decimal(str(group.max_shares_per_meeting or 5)) *
            Decimal(str(attended_in_group))
        )

    if max_possible_tzs <= Decimal("0"):
        score_c = 1.0
    else:
        ratio = float(shares_purchased_tzs) / float(max_possible_tzs)
        score_c = min(1.0, ratio)

    return round(score_c, 4), {
        "shares_purchased_tzs": str(shares_purchased_tzs),
        "max_possible_tzs":     str(max_possible_tzs),
    }


def _compute_r(user_id: UUID) -> tuple[float, dict[str, Any]]:
    """
    R: Repayment Reliability Score
    Per-installment: R_i = max(0, 100 - (days_late × 5))
    Aggregate R = mean(R_i) / 100  → [0.0, 1.0]
    days_late = max(0, (paid_at.date() - due_date).days)
    """
    # Fetch all PAID installments for this user across all groups
    paid_installments = db.session.execute(
        db.select(
            LoanRepaymentSchedule.due_date,
            LoanRepaymentSchedule.paid_at,
        )
        .join(Loan, LoanRepaymentSchedule.loan_id == Loan.loan_id)
        .filter(
            Loan.member_id == user_id,
            LoanRepaymentSchedule.status == InstallmentStatus.PAID,
            LoanRepaymentSchedule.paid_at.isnot(None),
        )
    ).all()

    repayment_deltas: list[dict[str, Any]] = []
    r_scores: list[float] = []

    for row in paid_installments:
        due_date = row.due_date
        paid_date = row.paid_at.date() if hasattr(row.paid_at, "date") else row.paid_at
        days_late = max(0, (paid_date - due_date).days)
        r_i = max(0.0, 100.0 - days_late * 5.0)
        r_scores.append(r_i)
        repayment_deltas.append({"days_late": days_late, "r_i": r_i})

    if not r_scores:
        # No repayment history → perfect score (no negative evidence)
        score_r = 1.0
    else:
        score_r = round(sum(r_scores) / len(r_scores) / 100.0, 4)

    return score_r, {"repayment_deltas": repayment_deltas[:10]}  # cap for JSONB size


def _compute_g(user_id: UUID) -> tuple[float, dict[str, Any]]:
    """
    G: Guarantor Risk / Governance Score
    Avg compliance rate of loans this user has guaranteed.
    compliance_rate = 1.0 if loan.status == COMPLETED, else 0.0
    Default = 1.0 if user has never guaranteed a loan.
    """
    guaranteed_loans = db.session.execute(
        db.select(LoanGuarantor.loan_id, Loan.status)
        .join(Loan, LoanGuarantor.loan_id == Loan.loan_id)
        .filter(LoanGuarantor.guarantor_id == user_id)
    ).all()

    if not guaranteed_loans:
        return 1.0, {"guaranteed_loans": []}

    g_details: list[dict[str, Any]] = []
    compliance_scores: list[float] = []
    for row in guaranteed_loans:
        compliance = 1.0 if row.status == LoanStatus.COMPLETED else 0.0
        compliance_scores.append(compliance)
        g_details.append({"loan_id": str(row.loan_id), "status": row.status.value, "compliance": compliance})

    score_g = round(sum(compliance_scores) / len(compliance_scores), 4)
    return score_g, {"guaranteed_loans": g_details}


# ---------------------------------------------------------------------------
# Main public function
# ---------------------------------------------------------------------------

def compute_and_record_credit_score(user_id: UUID) -> dict[str, Any]:
    """
    Calculate the full S score for a user, write it to:
      - User.current_credit_score (fast-read)
      - CreditScoreLog (append-only history)

    Returns a summary dict with the score and all sub-scores.
    Raises CreditScoreError if the user is not found.
    """
    user: User | None = db.session.get(User, user_id)
    if not user:
        raise CreditScoreError(f"User {user_id} not found.")

    score_a, inputs_a = _compute_a(user_id)
    score_c, inputs_c = _compute_c(user_id)
    score_r, inputs_r = _compute_r(user_id)
    score_g, inputs_g = _compute_g(user_id)

    # S = (0.20 × A) + (0.30 × C) + (0.40 × R) + (0.10 × G)  → [0, 100]
    raw_score = (
        0.20 * score_a +
        0.30 * score_c +
        0.40 * score_r +
        0.10 * score_g
    ) * 100.0

    score_total = max(0, min(100, round(raw_score)))

    calculation_inputs = {
        "attendance":    inputs_a,
        "contributions": inputs_c,
        "repayments":    inputs_r,
        "guarantorship": inputs_g,
    }

    # Persist to CreditScoreLog (append-only)
    log_entry = CreditScoreLog(
        user_id=user_id,
        score_total=score_total,
        sub_score_a=Decimal(str(score_a)),
        sub_score_c=Decimal(str(score_c)),
        sub_score_r=Decimal(str(score_r)),
        sub_score_g=Decimal(str(score_g)),
        calculation_inputs=calculation_inputs,
    )
    db.session.add(log_entry)

    # Update fast-read column on User
    user.current_credit_score = score_total
    db.session.commit()

    logger.info(
        "Credit score computed for user=%s: S=%d (A=%.2f, C=%.2f, R=%.2f, G=%.2f)",
        user_id, score_total, score_a, score_c, score_r, score_g,
    )

    return {
        "user_id":     str(user_id),
        "score_total": score_total,
        "sub_scores": {
            "A_attendance":     score_a,
            "C_contributions":  score_c,
            "R_repayments":     score_r,
            "G_guarantorship":  score_g,
        },
        "calculated_at": log_entry.calculated_at.isoformat(),
    }
