"""
disbursement_authorization.py
------------------------------
DisbursementAuthorization — the 15-minute joint deadlock state machine.

Blueprint §2.1 (Verbatim):
    "For high-value withdrawals or external capital borrowing exceeding a
    configurable threshold T, the system must halt execution and require
    two-factor digital signatures.  The disbursement pipeline will listen
    for a simultaneous positive validation from both Chairperson and
    Treasurer tokens within a 15-minute window before canceling the
    transactional state."

When any disbursement exceeds Group.disbursement_threshold (default TZS 500,000),
the disbursement service:
  1. Inserts a row here with status = PENDING and expires_at = now + 15 minutes
  2. Returns HTTP 202 Accepted to the initiator with the auth_id
  3. Waits for two separate PATCH /api/authorizations/{auth_id}/sign requests
     — one from the Chairperson JWT, one from the Treasurer JWT
  4. Once both chair_signed = True AND treas_signed = True:
       status → AUTHORIZED → triggers actual disbursement
  5. APScheduler task expires the record at expires_at if not fully signed

State machine:
    PENDING → AUTHORIZED (both signatures received within window)
            → EXPIRED    (APScheduler: now > expires_at, signatures incomplete)
            → CANCELLED  (manual cancel by either signing party)

transaction_data (JSONB):
    Stores the full disbursement payload frozen at authorization creation,
    so the actual transaction can be executed from this record once authorized.
    Schema: { loan_id | social_fund_case_id | expense_type, amount,
              recipient_phone, recipient_name, purpose, requested_by }

Regulatory note (NoMutationMixin):
    __no_delete__ = True — all authorization attempts must be preserved for audit.
"""

import uuid
import enum

from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, Enum,
    ForeignKey, Numeric, String,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import relationship

from app.extensions import db
from app.models.base import AuditMixin, NoMutationMixin


class AuthorizationStatus(str, enum.Enum):
    PENDING    = "PENDING"      # created; awaiting both signatures
    AUTHORIZED = "AUTHORIZED"  # both signed within window; ready to execute
    EXPIRED    = "EXPIRED"     # 15-minute window elapsed without both signatures
    CANCELLED  = "CANCELLED"   # manually cancelled before expiry
    EXECUTED   = "EXECUTED"    # disbursement has been processed and confirmed


class AuthorizationTrigger(str, enum.Enum):
    """What type of disbursement triggered this authorization requirement."""
    LOAN_DISBURSEMENT    = "LOAN_DISBURSEMENT"
    SOCIAL_FUND          = "SOCIAL_FUND"
    OPERATIONAL_EXPENSE  = "OPERATIONAL_EXPENSE"
    EXTERNAL_CAPITAL     = "EXTERNAL_CAPITAL"     # Phase 2: bank capital borrowing


class DisbursementAuthorization(NoMutationMixin, AuditMixin, db.Model):
    """
    State-machine record for high-value disbursements requiring dual sign-off.

    Only `status`, `chair_signed`, `chair_signed_at`, `treas_signed`,
    `treas_signed_at` are mutable after creation.  All other columns are
    written once at creation and are immutable.

    The APScheduler task (tasks/scheduler.py) runs every minute to check
    for rows WHERE status = 'PENDING' AND expires_at < now(),
    and transitions them to EXPIRED.
    """

    __tablename__ = "disbursement_authorizations"
    __no_delete__ = True
    __no_update__ = [
        "group_id",
        "trigger_type",
        "transaction_data",
        "amount",
        "expires_at",
        "requested_by",
    ]

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_disbauth_amount_positive"),
        CheckConstraint(
            "expires_at > created_at",
            name="ck_disbauth_expires_after_created",
        ),
    )

    # ------------------------------------------------------------------
    # Primary key
    # ------------------------------------------------------------------
    auth_id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        doc="Unique authorization token.  Returned in the 202 response to the initiator.",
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

    requested_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        doc="The user (Treasurer) who initiated the disbursement request.",
    )

    chair_signed_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=True,
        doc="The Chairperson user_id whose token signed this authorization.",
    )

    treas_signed_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=True,
        doc=(
            "The Treasurer user_id whose token co-signed this authorization. "
            "Note: for LOAN_DISBURSEMENT, this may be the same user who "
            "requested — the system still requires the explicit second sign."
        ),
    )

    # ------------------------------------------------------------------
    # Disbursement details (JSONB payload — immutable after creation)
    # ------------------------------------------------------------------
    trigger_type = Column(
        Enum(AuthorizationTrigger, name="auth_trigger_enum"),
        nullable=False,
        doc="The category of disbursement requiring authorization.",
    )

    transaction_data = Column(
        JSONB,
        nullable=False,
        doc=(
            "Full frozen disbursement payload at authorization creation time. "
            "Schema: { loan_id?, social_fund_case_id?, amount, "
            "recipient_phone, recipient_name, purpose, aggregator_target }. "
            "Executed verbatim once status = AUTHORIZED."
        ),
    )

    amount = Column(
        Numeric(12, 2),
        nullable=False,
        doc=(
            "Disbursement amount (TZS).  Denormalized from transaction_data "
            "for fast querying and threshold validation."
        ),
    )

    # ------------------------------------------------------------------
    # Signature states (mutable)
    # ------------------------------------------------------------------
    chair_signed = Column(
        Boolean,
        nullable=False,
        default=False,
        doc="True once the Chairperson has authenticated and confirmed this authorization.",
    )

    chair_signed_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp of the Chairperson's digital signature.",
    )

    treas_signed = Column(
        Boolean,
        nullable=False,
        default=False,
        doc="True once the Treasurer has authenticated and confirmed this authorization.",
    )

    treas_signed_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp of the Treasurer's digital signature.",
    )

    # ------------------------------------------------------------------
    # Status & expiry (the 15-minute window)
    # ------------------------------------------------------------------
    status = Column(
        Enum(AuthorizationStatus, name="auth_status_enum"),
        nullable=False,
        default=AuthorizationStatus.PENDING,
        index=True,
    )

    expires_at = Column(
        DateTime(timezone=True),
        nullable=False,
        doc=(
            "UTC expiry timestamp = created_at + 15 minutes. "
            "Set by services/deadlock.py at authorization creation. "
            "APScheduler transitions status to EXPIRED after this time "
            "if both signatures have not been received."
        ),
    )

    executed_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp when the disbursement was successfully processed.",
    )

    cancellation_reason = Column(
        String(500),
        nullable=True,
        doc="Reason text if status = CANCELLED.",
    )

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    group = relationship("Group", back_populates="authorizations")

    def __repr__(self) -> str:
        return (
            f"<DisbursementAuthorization {self.auth_id} "
            f"amount={self.amount} "
            f"chair={self.chair_signed} treas={self.treas_signed} "
            f"status={self.status} expires={self.expires_at}>"
        )
