"""
group.py
--------
Extended Group model.

Blueprint schema (PDF p.5) defines the skeleton:
    group_id, name, share_value, max_shares_per_meeting,
    interest_calculation_type, created_at

This file extends that skeleton with all fields the frontend dashboard
and public portal require (identified in the technical audit against
the TypeScript Group interface in types/user.ts).
"""

import uuid
import enum

from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, Enum, Integer, Numeric,
    String, Text, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.extensions import db
from app.models.base import TimestampMixin


class InterestType(str, enum.Enum):
    SIMPLE_INTEREST   = "SIMPLE_INTEREST"
    REDUCING_BALANCE  = "REDUCING_BALANCE"   # future phase


class Group(TimestampMixin, db.Model):
    """
    One row per registered savings group on the platform.
    This is the root tenant entity — every other record anchors to a group_id.

    Immutability note:
        'code' is generated at creation and must never be changed (members
        share it as a join key and it is displayed on the public portal URL).
        The write-interceptor will enforce __no_update__ = ['code'].
    """

    __tablename__ = "groups"
    __no_delete__ = False   # groups CAN be soft-deactivated (is_active = False)
    __no_update__ = ["code"]  # group code is permanently immutable after creation

    __table_args__ = (
        UniqueConstraint("code", name="uq_groups_code"),
        CheckConstraint("interest_rate >= 0 AND interest_rate <= 100",
                        name="ck_groups_interest_rate_range"),
        CheckConstraint("share_value > 0", name="ck_groups_share_value_positive"),
        CheckConstraint("monthly_contribution >= 0",
                        name="ck_groups_monthly_contribution_non_negative"),
    )

    # ------------------------------------------------------------------
    # Primary key
    # ------------------------------------------------------------------
    group_id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        doc="Immutable UUID primary key.",
    )

    # ------------------------------------------------------------------
    # Identity
    # ------------------------------------------------------------------
    name = Column(
        String(100),
        nullable=False,
        doc="Full display name of the group (e.g., 'Umoja Savings Group').",
    )

    code = Column(
        String(20),
        nullable=False,
        unique=True,
        doc=(
            "Short alphanumeric join-code (e.g., 'UMJ-2024').  "
            "Generated at group creation.  Immutable.  "
            "Drives the public portal URL: /public/<code>."
        ),
    )

    description = Column(
        Text,
        nullable=True,
        doc="Optional group mission statement or description.",
    )

    location = Column(
        String(200),
        nullable=True,
        doc="Human-readable location (e.g., 'Dar es Salaam, Tanzania').",
    )

    country = Column(
        String(100),
        nullable=False,
        default="Tanzania",
    )

    logo_url = Column(
        String(500),
        nullable=True,
        doc="URL to the group's logo image stored in object storage.",
    )

    is_active = Column(
        Boolean,
        nullable=False,
        default=True,
        index=True,
        doc="Soft-delete flag.  Set to False to deactivate; never hard-delete.",
    )

    deactivated_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc=(
            "UTC timestamp when this group was deactivated (is_active set to False). "
            "Null for active groups.  Preserved permanently for compliance audit."
        ),
    )

    # ------------------------------------------------------------------
    # Constitutional / financial parameters
    # ------------------------------------------------------------------
    share_value = Column(
        Numeric(12, 2),
        nullable=False,
        doc="TZS value of one share unit (e.g., 5000.00).",
    )

    max_shares_per_meeting = Column(
        Integer,
        nullable=False,
        default=5,
        doc="Maximum shares any member may purchase in a single meeting cycle.",
    )

    interest_rate = Column(
        Numeric(5, 2),
        nullable=False,
        default=10.00,
        doc="Annual loan interest rate as a percentage (e.g., 10.00 for 10% p.a.).",
    )

    interest_calculation_type = Column(
        Enum(InterestType, name="interest_type_enum"),
        nullable=False,
        default=InterestType.SIMPLE_INTEREST,
    )

    monthly_contribution = Column(
        Numeric(12, 2),
        nullable=False,
        doc="Fixed TZS amount each member must contribute per month.",
    )

    # ------------------------------------------------------------------
    # Disbursement deadlock threshold (15-minute joint authorization rule)
    # ------------------------------------------------------------------
    disbursement_threshold = Column(
        Numeric(12, 2),
        nullable=False,
        default=500_000.00,
        doc=(
            "TZS threshold T above which a disbursement requires joint "
            "Chairperson + Treasurer digital co-signature within 15 minutes "
            "(blueprint §2.1 Deadlock Authorization Logic)."
        ),
    )

    # ------------------------------------------------------------------
    # Social fund parameters
    # ------------------------------------------------------------------
    social_fund_monthly_levy = Column(
        Numeric(12, 2),
        nullable=False,
        default=5_000.00,
        doc="Monthly TZS levy per member toward the social/welfare fund.",
    )

    social_fund_max_per_incident = Column(
        Numeric(12, 2),
        nullable=False,
        default=200_000.00,
        doc="Maximum TZS disbursable from the social fund per incident.",
    )

    social_fund_eligibility_months = Column(
        Integer,
        nullable=False,
        default=6,
        doc=(
            "Minimum months of active membership before a member may "
            "claim from the social fund."
        ),
    )

    # ------------------------------------------------------------------
    # Relationships (back-populated in child models)
    # ------------------------------------------------------------------
    members          = relationship("GroupMember",               back_populates="group", lazy="dynamic")
    meetings         = relationship("Meeting",                   back_populates="group", lazy="dynamic")
    loans            = relationship("Loan",                      back_populates="group", lazy="dynamic")
    transactions     = relationship("FinancialTransaction",      back_populates="group", lazy="dynamic")
    social_fund_cases = relationship("SocialFundCase",           back_populates="group", lazy="dynamic")
    authorizations   = relationship("DisbursementAuthorization", back_populates="group", lazy="dynamic")

    def __repr__(self) -> str:
        return f"<Group {self.code!r} — {self.name!r}>"
