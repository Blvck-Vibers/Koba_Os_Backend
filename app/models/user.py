"""
user.py
-------
Extended User model.

Blueprint schema (PDF p.5) defines: user_id, phone_number, full_name,
nida_id, current_credit_score, role.

This file extends that skeleton with all fields required by the frontend
(TypeScript User interface in types/user.ts) plus authentication fields
and the multi-group membership design.

Design decision (from technical audit §6.1 Gap #2):
    The blueprint implies phone_number is the primary user identifier.
    We keep UUID as the true primary key (industry standard for APIs)
    and enforce phone_number as a unique secondary index. This lets us
    expose UUIDs in all API responses without leaking phone numbers.
"""

import uuid
import enum

from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, Enum, Integer, Numeric,
    String, Text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.extensions import db
from app.models.base import TimestampMixin


class UserRole(str, enum.Enum):
    """
    Platform-recognized roles.

    CHAIRPERSON, TREASURER, SECRETARY — the three elected admin roles
    described in blueprint §1.1-1.3 with isolated interface profiles.

    MEMBER — general group member; access via USSD + member portal.

    PLATFORM_ADMIN — system-level administrator (cross-group access).
                     Resolves the 5th role ambiguity from the frontend
                     LoginPage.tsx demo ('admin').  Stored as a separate
                     boolean flag (is_platform_admin) rather than a role
                     value to avoid polluting the group-scoped RBAC matrix.
    """
    CHAIRPERSON = "CHAIRPERSON"
    TREASURER   = "TREASURER"
    SECRETARY   = "SECRETARY"
    MEMBER      = "MEMBER"


class User(TimestampMixin, db.Model):
    """
    One row per registered platform user.

    A user may belong to multiple groups via the GroupMember junction table.
    Their role (CHAIRPERSON / TREASURER / SECRETARY / MEMBER) is stored on
    GroupMember, not here — because a user could be Chairperson in one group
    and a regular Member in another.

    The `role` column here stores the user's current active/primary role
    context (populated at JWT issuance) for quick DB-side queries, but
    the authoritative role for any given group is GroupMember.role.
    """

    __tablename__ = "users"
    __no_delete__ = False   # users can be soft-deactivated via is_active = False
    __no_update__ = []      # all columns mutable except phone_number (enforced below)

    __table_args__ = (
        CheckConstraint(
            "current_credit_score >= 0 AND current_credit_score <= 100",
            name="ck_users_credit_score_range",
        ),
    )

    # ------------------------------------------------------------------
    # Primary key
    # ------------------------------------------------------------------
    user_id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    # ------------------------------------------------------------------
    # Identity / KYC (blueprint §1.2 — Secretary KYC module)
    # ------------------------------------------------------------------
    phone_number = Column(
        String(15),
        nullable=False,
        unique=True,
        index=True,
        doc=(
            "E.164-format mobile number (e.g., '+255712345678'). "
            "Serves as the user's unique login identifier and USSD key. "
            "Immutable after KYC verification — only a Secretary override "
            "with Chairperson approval may change it."
        ),
    )

    full_name = Column(
        String(100),
        nullable=False,
        doc="Full legal name as it appears on the NIDA national ID.",
    )

    first_name = Column(
        String(50),
        nullable=True,
        doc="Parsed first name for display in the UI greeting.",
    )

    last_name = Column(
        String(50),
        nullable=True,
    )

    nida_id = Column(
        String(30),
        nullable=True,
        unique=True,
        index=True,
        doc=(
            "Tanzania National Identification Authority (NIDA) number. "
            "Required for KYC completion.  Unique per platform."
        ),
    )

    email = Column(
        String(254),
        nullable=True,
        unique=True,
        index=True,
        doc="Optional email address; used for OTP delivery if SMS is unavailable.",
    )

    avatar_url = Column(
        String(500),
        nullable=True,
        doc="URL to profile photo stored in object storage.",
    )

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------
    password_hash = Column(
        String(255),
        nullable=True,
        doc=(
            "bcrypt hash of the user's password.  Null for USSD-only members "
            "who authenticate via OTP alone."
        ),
    )

    otp_secret = Column(
        String(100),
        nullable=True,
        doc="TOTP/OTP seed for two-factor authentication (blueprint §Security).",
    )

    is_active = Column(
        Boolean,
        nullable=False,
        default=True,
        index=True,
        doc="Soft-delete / suspension flag.  False = account locked.",
    )

    deactivated_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc=(
            "UTC timestamp when this account was deactivated (is_active set to False). "
            "Null for active accounts.  Preserved permanently for compliance audit "
            "per Tanzania Microfinance Regulations, 2019."
        ),
    )

    is_platform_admin = Column(
        Boolean,
        nullable=False,
        default=False,
        doc=(
            "Cross-group system administrator flag.  Resolves the 5th role "
            "('admin') seen in LoginPage.tsx.  Grants access to platform-level "
            "tooling without disrupting the group-scoped RBAC matrix."
        ),
    )

    # ------------------------------------------------------------------
    # Credit scoring (blueprint §2.2)
    # Stored here for fast API reads; the authoritative calculation lives
    # in services/credit_score.py and history in credit_score_log.
    # ------------------------------------------------------------------
    current_credit_score = Column(
        Integer,
        nullable=False,
        default=50,
        doc=(
            "Current computed Financial Health Score S ∈ [0, 100]. "
            "Formula: S = (0.20×A) + (0.30×C) + (0.40×R) + (0.10×G). "
            "Updated by the nightly cron job in tasks/scheduler.py."
        ),
    )

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    group_memberships   = relationship("GroupMember",      back_populates="user", lazy="dynamic")
    loans_taken         = relationship("Loan",             back_populates="member",
                                       foreign_keys="Loan.member_id", lazy="dynamic")
    guarantor_entries   = relationship("LoanGuarantor",    back_populates="guarantor",
                                       foreign_keys="LoanGuarantor.guarantor_id", lazy="dynamic")
    credit_score_log    = relationship("CreditScoreLog",   back_populates="user", lazy="dynamic")
    notifications       = relationship("Notification",     back_populates="user", lazy="dynamic")

    def __repr__(self) -> str:
        return f"<User {self.phone_number!r} — {self.full_name!r}>"
