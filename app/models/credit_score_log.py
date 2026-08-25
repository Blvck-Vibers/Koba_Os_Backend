"""  
app/models/credit_score_log.py
-------------------
CreditScoreLog — append-only audit trail for credit score calculations.

One row is inserted every time the credit scoring cron job
(services/credit_score.py) recalculates a member's score.
The member's current score is also written to User.current_credit_score
for fast reads; this table preserves the full calculation history.

Blueprint §2.2: "The backend must continuously run a cron-job script
calculating individual Member Financial Health Scores (S), bounded
between 0 and 100."

Formula stored verbatim:
    S = (0.20 × A) + (0.30 × C) + (0.40 × R) + (0.10 × G)

Sub-scores A, C, R, G are stored individually to enable forensic
audit of any specific score change.

Decision 3: Score is UNIVERSAL per user (not per-group).
    A single credit identity travels with the user across all groups.
    group_id is NOT stored on this log. The score aggregates behaviour
    across every group the user participates in.

Decision 2: R-score normalization formula (per installment):
    R_installment = max(0, 100 - (days_late × 5))
    On-time or early payment → 100
    20+ days late            → 0
    Aggregate R = average across ALL user installments (all groups),
    then normalized to [0.0, 1.0] before weighting.

Regulatory note (NoMutationMixin):
    __no_delete__ = True — score history is immutable.
    __no_update__ = ALL columns.  Append-only.
"""

import uuid

from sqlalchemy import (
    CheckConstraint, Column, DateTime, ForeignKey,
    Integer, Numeric,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import relationship

from app.extensions import db
from app.models.base import _utcnow, NoMutationMixin


class CreditScoreLog(NoMutationMixin, db.Model):
    """
    Immutable snapshot of one credit score calculation.

    Note: Does NOT inherit AuditMixin because:
      - recorded_by here would be the system/cron service account,
        which is redundant given the calculated_by_cron flag.
      - created_at is captured directly via `calculated_at`.
    """

    __tablename__ = "credit_score_log"
    __no_delete__ = True
    # '__ALL__' sentinel: strictly append-only — no column may ever be updated.
    __no_update__ = "__ALL__"

    __table_args__ = (
        CheckConstraint(
            "score_total >= 0 AND score_total <= 100",
            name="ck_credit_score_log_total_range",
        ),
        CheckConstraint(
            "sub_score_a >= 0 AND sub_score_a <= 1",
            name="ck_credit_score_log_a_range",
        ),
        CheckConstraint(
            "sub_score_c >= 0 AND sub_score_c <= 1",
            name="ck_credit_score_log_c_range",
        ),
        CheckConstraint(
            "sub_score_r >= 0 AND sub_score_r <= 1",
            name="ck_credit_score_log_r_range",
        ),
        CheckConstraint(
            "sub_score_g >= 0 AND sub_score_g <= 1",
            name="ck_credit_score_log_g_range",
        ),
    )

    # ------------------------------------------------------------------
    # Primary key
    # ------------------------------------------------------------------
    log_id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    # ------------------------------------------------------------------
    # Foreign key
    # ------------------------------------------------------------------
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    # ------------------------------------------------------------------
    # Computed score (S ∈ [0, 100])
    # ------------------------------------------------------------------
    score_total = Column(
        Integer,
        nullable=False,
        doc="S = (0.20×A) + (0.30×C) + (0.40×R) + (0.10×G) → rounded to integer.",
    )

    # ------------------------------------------------------------------
    # Sub-scores (normalized to [0.0, 1.0] before weighting)
    # ------------------------------------------------------------------
    sub_score_a = Column(
        Numeric(5, 4),
        nullable=False,
        doc="A: sessions_attended / total_group_sessions.",
    )

    sub_score_c = Column(
        Numeric(5, 4),
        nullable=False,
        doc="C: total_shares_bought / (max_shares_per_meeting * total_sessions).",
    )

    sub_score_r = Column(
        Numeric(5, 4),
        nullable=False,
        doc=(
            "R: Normalized repayment reliability (universal, across all groups). "
            "Per-installment: R_i = max(0, 100 - (days_late × 5)). "
            "Aggregate R = avg(R_i across all user installments) / 100 → [0.0, 1.0]."
        ),
    )

    sub_score_g = Column(
        Numeric(5, 4),
        nullable=False,
        doc="G: Avg compliance rate of members this user has guaranteed.",
    )

    # ------------------------------------------------------------------
    # Calculation audit JSONB (full inputs for forensic review)
    # ------------------------------------------------------------------
    calculation_inputs = Column(
        JSONB,
        nullable=True,
        doc=(
            "Raw inputs used to compute this score snapshot: "
            "{ sessions_attended, total_sessions, shares_purchased, "
            "  max_possible_shares, repayment_deltas: [{installment_id, days_delta}], "
            "  guaranteed_loans: [{loan_id, compliance_rate}] }"
        ),
    )

    # ------------------------------------------------------------------
    # Timestamp
    # ------------------------------------------------------------------
    calculated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        doc="UTC timestamp when the cron job ran this calculation.",
    )

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    user = relationship("User", back_populates="credit_score_log")

    def __repr__(self) -> str:
        return (
            f"<CreditScoreLog user={self.user_id} "
            f"score={self.score_total} at={self.calculated_at}>"
        )
