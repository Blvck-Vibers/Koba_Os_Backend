"""
social_fund.py
--------------
SocialFundCase — welfare disbursement exception log.

One row per welfare support claim submitted by or on behalf of a member.

Policy constraints (from frontend SocialFundPage.tsx & blueprint):
  1. Maximum per incident: TZS 200,000 (Group.social_fund_max_per_incident)
  2. Eligibility: Member must have been active for at least 6 months
     (Group.social_fund_eligibility_months) — enforced at service layer
  3. Monthly levy: TZS 5,000/month per member is tracked in FinancialTransaction
     with type = SOCIAL_FUND (separate from main savings)

Case types (matching frontend mock data: 'Medical Emergency', 'Funeral Support'):
    MEDICAL_EMERGENCY, FUNERAL_SUPPORT, EDUCATION, NATURAL_DISASTER, OTHER

Approval flow:
    PENDING → APPROVED (Chairperson decision, blueprint §1.1)
            → REJECTED (Chairperson or Treasurer decision)
    APPROVED → DISBURSED (Treasurer triggers payment)

Regulatory note (NoMutationMixin):
    __no_delete__ = True — welfare case records are permanent.
    Incorrect disbursements are corrected via a counter-entry in
    FinancialTransaction, not by modifying this record.
"""

import uuid
import enum

from sqlalchemy import (
    CheckConstraint, Column, DateTime, Enum, ForeignKey,
    Numeric, String, Text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.extensions import db
from app.models.base import AuditMixin, NoMutationMixin


class SocialFundCaseType(str, enum.Enum):
    MEDICAL_EMERGENCY = "MEDICAL_EMERGENCY"
    FUNERAL_SUPPORT   = "FUNERAL_SUPPORT"
    EDUCATION         = "EDUCATION"
    NATURAL_DISASTER  = "NATURAL_DISASTER"
    MATERNITY         = "MATERNITY"
    OTHER             = "OTHER"


class SocialFundStatus(str, enum.Enum):
    PENDING   = "PENDING"    # submitted, awaiting Chairperson decision
    APPROVED  = "APPROVED"   # approved; pending disbursement
    DISBURSED = "DISBURSED"  # funds have been paid to the member
    REJECTED  = "REJECTED"   # case was rejected


class SocialFundCase(NoMutationMixin, AuditMixin, db.Model):
    """
    One welfare claim against the group's social fund.

    The amount requested is capped at Group.social_fund_max_per_incident
    (TZS 200,000 by default).  The service layer validates this before
    writing the row.

    Eligibility check (service layer):
        (today - GroupMember.joined_at) >= Group.social_fund_eligibility_months
    """

    __tablename__ = "social_fund_cases"
    __no_delete__ = True
    __no_update__ = ["amount_requested", "case_type", "member_id", "group_id"]

    __table_args__ = (
        CheckConstraint("amount_requested > 0",  name="ck_social_fund_amount_positive"),
        CheckConstraint(
            "amount_disbursed IS NULL OR amount_disbursed <= amount_requested",
            name="ck_social_fund_disbursed_lte_requested",
        ),
    )

    # ------------------------------------------------------------------
    # Primary key
    # ------------------------------------------------------------------
    case_id = Column(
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
        doc="The member requesting welfare support.",
    )

    approved_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=True,
        doc="Chairperson user_id who approved or rejected this case.",
    )

    disbursed_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=True,
        doc="Treasurer user_id who processed the disbursement.",
    )

    # ------------------------------------------------------------------
    # Case details (immutable after creation)
    # ------------------------------------------------------------------
    case_type = Column(
        Enum(SocialFundCaseType, name="social_fund_case_type_enum"),
        nullable=False,
    )

    description = Column(
        Text,
        nullable=False,
        doc="Detailed explanation of the welfare need.",
    )

    supporting_document_url = Column(
        String(500),
        nullable=True,
        doc="URL to uploaded evidence (e.g., medical report, death certificate).",
    )

    amount_requested = Column(
        Numeric(12, 2),
        nullable=False,
        doc=(
            "TZS amount requested.  Must not exceed "
            "Group.social_fund_max_per_incident.  Immutable after submission."
        ),
    )

    # ------------------------------------------------------------------
    # Disbursement (mutable after APPROVED)
    # ------------------------------------------------------------------
    amount_disbursed = Column(
        Numeric(12, 2),
        nullable=True,
        doc="Actual TZS disbursed (may differ from requested in partial approvals).",
    )

    # ------------------------------------------------------------------
    # Status & lifecycle timestamps
    # ------------------------------------------------------------------
    status = Column(
        Enum(SocialFundStatus, name="social_fund_status_enum"),
        nullable=False,
        default=SocialFundStatus.PENDING,
        index=True,
    )

    submitted_at = Column(
        DateTime(timezone=True),
        nullable=False,
        doc="UTC timestamp when the case was submitted.",
    )

    decided_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp of the Chairperson's approval or rejection decision.",
    )

    disbursed_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp when the Treasurer processed the payment.",
    )

    rejection_reason = Column(
        Text,
        nullable=True,
        doc="Required when status = REJECTED.",
    )

    aggregator_reference = Column(
        String(100),
        nullable=True,
        unique=True,
        doc="Selcom/Beem payment reference for mobile money disbursement.",
    )

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    group  = relationship("Group",  back_populates="social_fund_cases")
    member = relationship("User",   foreign_keys=[member_id])

    def __repr__(self) -> str:
        return (
            f"<SocialFundCase {self.case_id} member={self.member_id} "
            f"type={self.case_type} amount={self.amount_requested} status={self.status}>"
        )
