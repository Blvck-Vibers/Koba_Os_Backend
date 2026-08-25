"""
group_member.py
---------------
GroupMember junction table.

Blueprint schema (PDF p.5):
    group_id, user_id, joined_at — composite PK.

Extended with:
    role            — the member's governance role WITHIN THIS GROUP
                      (a user can be Chairperson in one group, Member in another)
    membership_number — human-readable sequential ID (e.g., 'UMJ-004')
    is_guarantor    — whether this member is currently authorized to
                      back loans as social collateral
    is_active       — group-scoped suspension flag (distinct from User.is_active)

This model is the authoritative source of truth for:
    - What role a user holds in a given group
    - Whether they are an active participant
"""

import uuid
import enum

from sqlalchemy import (
    Boolean, Column, DateTime, Enum, ForeignKey,
    String, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.extensions import db
from app.models.base import TimestampMixin
from app.models.user import UserRole


class GroupMember(TimestampMixin, db.Model):
    """
    Junction table binding Users to Groups with role context.

    Composite PK: (group_id, user_id) — one record per user-group pairing.
    """

    __tablename__ = "group_members"
    __no_delete__ = False   # members can be removed from a group (admin action)

    __table_args__ = (
        UniqueConstraint("group_id", "user_id", name="uq_group_members_pair"),
        UniqueConstraint("group_id", "membership_number",
                         name="uq_group_members_membership_number"),
    )

    # ------------------------------------------------------------------
    # Composite primary key
    # ------------------------------------------------------------------
    group_id = Column(
        UUID(as_uuid=True),
        ForeignKey("groups.group_id", ondelete="RESTRICT"),
        primary_key=True,
    )

    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        primary_key=True,
    )

    # ------------------------------------------------------------------
    # Role within this group
    # ------------------------------------------------------------------
    role = Column(
        Enum(UserRole, name="user_role_enum"),
        nullable=False,
        default=UserRole.MEMBER,
        doc=(
            "The governance role this user holds in THIS group. "
            "Authoritative for all RBAC checks — not the User.role column. "
            "Only one CHAIRPERSON, one TREASURER, and one SECRETARY "
            "may exist per group at any time (enforced at service layer)."
        ),
    )

    # ------------------------------------------------------------------
    # Membership identity
    # ------------------------------------------------------------------
    membership_number = Column(
        String(20),
        nullable=True,
        doc=(
            "Human-readable sequential ID assigned by the Secretary at "
            "member registration (e.g., 'UMJ-004').  Unique within the group."
        ),
    )

    # ------------------------------------------------------------------
    # Status flags
    # ------------------------------------------------------------------
    is_active = Column(
        Boolean,
        nullable=False,
        default=True,
        doc="Group-scoped active flag.  False = suspended from this group only.",
    )

    is_guarantor = Column(
        Boolean,
        nullable=False,
        default=False,
        doc=(
            "True if this member is currently authorized to act as "
            "a loan guarantor for other members of this group. "
            "Set by the Chairperson's governance panel."
        ),
    )

    # ------------------------------------------------------------------
    # KYC completion timestamp
    # ------------------------------------------------------------------
    kyc_completed_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc=(
            "UTC timestamp when the Secretary completed KYC onboarding "
            "for this member.  Null = KYC pending."
        ),
    )

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    group = relationship("Group",  back_populates="members")
    user  = relationship("User",   back_populates="group_memberships")

    def __repr__(self) -> str:
        return f"<GroupMember group={self.group_id} user={self.user_id} role={self.role}>"
