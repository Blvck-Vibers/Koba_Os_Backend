"""
meeting_attendee.py
-------------------
MeetingAttendee — per-member attendance log for each group session.

One row per member per meeting.
Pre-populated at meeting creation with all current active group members
(status = PENDING), then updated by the Secretary during the attendance
log service.

Credit scoring dependency (blueprint §2.2, A sub-score):
    Attendance Coefficient A = sessions_attended / total_group_sessions
    The cron job reads rows WHERE status IN ('ATTENDED', 'LATE') to count
    attended sessions per member.

    LATE arrivals are counted as attended (A = 1) but are flagged for the
    fine engine — the Treasurer is notified to apply the late fine if
    applicable per the group's constitution.

Regulatory note:
    Attendance records are immutable after the meeting reaches COMPLETED.
    The write-interceptor checks Meeting.status before allowing updates.
"""

import uuid
import enum

from sqlalchemy import (
    CheckConstraint, Column, DateTime, Enum, ForeignKey,
    String, Text, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.extensions import db
from app.models.base import AuditMixin, NoMutationMixin


class AttendanceStatus(str, enum.Enum):
    PENDING  = "PENDING"   # not yet recorded (meeting hasn't started)
    ATTENDED = "ATTENDED"  # present and on time
    LATE     = "LATE"      # arrived late (triggers fine eligibility check)
    ABSENT   = "ABSENT"    # did not attend without notice
    EXCUSED  = "EXCUSED"   # absent with prior Secretary-approved excuse


class MeetingAttendee(NoMutationMixin, AuditMixin, db.Model):
    """
    Attendance record for one member at one meeting.

    Mutable columns during the meeting (IN_PROGRESS):
        status, arrival_time, excuse_reason

    All columns become effectively immutable once Meeting.status = COMPLETED.
    (Enforced by write-interceptor checking the parent meeting's status.)
    """

    __tablename__ = "meeting_attendees"
    __no_delete__ = True
    __no_update__ = []   # mutable during meeting; locked by parent meeting status

    __table_args__ = (
        UniqueConstraint("meeting_id", "member_id", name="uq_meeting_attendees_pair"),
    )

    # ------------------------------------------------------------------
    # Primary key
    # ------------------------------------------------------------------
    attendee_id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    # ------------------------------------------------------------------
    # Foreign keys
    # ------------------------------------------------------------------
    meeting_id = Column(
        UUID(as_uuid=True),
        ForeignKey("meetings.meeting_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    member_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        doc="The group member whose attendance is being recorded.",
    )

    # ------------------------------------------------------------------
    # Attendance status
    # ------------------------------------------------------------------
    status = Column(
        Enum(AttendanceStatus, name="attendance_status_enum"),
        nullable=False,
        default=AttendanceStatus.PENDING,
        doc=(
            "The member's attendance status for this session. "
            "LATE triggers the fine engine; ABSENT triggers the absence fine "
            "unless an EXCUSE is accepted by the Secretary."
        ),
    )

    # ------------------------------------------------------------------
    # Timing metadata
    # ------------------------------------------------------------------
    arrival_time = Column(
        String(5),
        nullable=True,
        doc="HH:MM string recorded by the Secretary when the member arrived.",
    )

    # ------------------------------------------------------------------
    # Excuse handling (for EXCUSED status)
    # ------------------------------------------------------------------
    excuse_reason = Column(
        Text,
        nullable=True,
        doc="Secretary-recorded reason for an approved absence excuse.",
    )

    excuse_approved_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=True,
        doc="user_id of the Secretary who accepted the excuse.",
    )

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    meeting = relationship("Meeting", back_populates="attendees")

    def __repr__(self) -> str:
        return (
            f"<MeetingAttendee meeting={self.meeting_id} "
            f"member={self.member_id} status={self.status}>"
        )
