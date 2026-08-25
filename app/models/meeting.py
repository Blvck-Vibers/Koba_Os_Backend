"""
meeting.py
----------
Meeting model — governance session audit record.

One row per physical group session (monthly meeting, emergency meeting, etc.).

Blueprint §1.2 (Secretary Dashboard) specifies:
  - Attendance log service mapped to the active group session
  - Minutes engine: timestamped records stored as immutable objects
    linked to a specific meeting ID

Immutability rule:
    The `minutes` column is write-once.  Once the meeting status transitions
    to COMPLETED and minutes are submitted by the Secretary, the write-
    interceptor blocks any further UPDATE of that column.
    __no_update__ = ['minutes']

Quorum tracking:
    The `quorum_met` boolean is computed at meeting open time:
    quorum_met = (present_count / total_group_members) >= group.quorum_percentage
    Stored here for historical reporting; never re-derived retroactively.
"""

import uuid
import enum

from sqlalchemy import (
    Boolean, CheckConstraint, Column, Date, DateTime, Enum,
    ForeignKey, Integer, String, Text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import relationship

from app.extensions import db
from app.models.base import AuditMixin, NoMutationMixin


class MeetingStatus(str, enum.Enum):
    SCHEDULED  = "SCHEDULED"    # future meeting; attendees not yet confirmed
    IN_PROGRESS = "IN_PROGRESS" # meeting is currently active
    COMPLETED  = "COMPLETED"    # meeting ended; minutes submitted
    CANCELLED  = "CANCELLED"    # meeting was called off


class MeetingType(str, enum.Enum):
    REGULAR   = "REGULAR"    # standard monthly meeting
    EMERGENCY = "EMERGENCY"  # emergency session (72h notice rule applies)
    SPECIAL   = "SPECIAL"    # special general meeting


class Meeting(NoMutationMixin, AuditMixin, db.Model):
    """
    Governance audit record for one group session.

    The `agenda` column stores the structured agenda as a JSONB array,
    matching the frontend AgendaItem[] type:
        [{ "id": "...", "order": 1, "title": "...", "duration": 5, "completed": false }, ...]

    The `minutes` column stores the Secretary's written record.
    It is IMMUTABLE once set (see __no_update__).

    The write-interceptor will enforce:
        IF old.minutes IS NOT NULL AND new.minutes != old.minutes → RAISE
    """

    __tablename__ = "meetings"
    __no_delete__ = True      # historical meeting records must be preserved
    __no_update__ = ["minutes"]  # minutes are write-once (immutable objects)

    __table_args__ = (
        CheckConstraint(
            "meeting_type != 'EMERGENCY' OR "
            "scheduled_date >= (created_at + INTERVAL '72 hours')",
            name="ck_meetings_emergency_notice_period",
        ),
    )

    # ------------------------------------------------------------------
    # Primary key
    # ------------------------------------------------------------------
    meeting_id = Column(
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

    chairperson_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        doc="User presiding over this meeting (must hold CHAIRPERSON role in group).",
    )

    secretary_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        doc="User responsible for attendance and minutes (must hold SECRETARY role).",
    )

    # ------------------------------------------------------------------
    # Meeting metadata
    # ------------------------------------------------------------------
    title = Column(
        String(200),
        nullable=False,
        doc="Human-readable meeting title (e.g., 'January Monthly Meeting').",
    )

    meeting_type = Column(
        Enum(MeetingType, name="meeting_type_enum"),
        nullable=False,
        default=MeetingType.REGULAR,
    )

    scheduled_date = Column(
        Date,
        nullable=False,
        doc="Calendar date the meeting is scheduled for.",
    )

    scheduled_time = Column(
        String(5),
        nullable=False,
        doc="HH:MM string for display (e.g., '14:00').  Stored as string for simplicity.",
    )

    location = Column(
        String(300),
        nullable=True,
        doc="Physical or virtual location of the meeting.",
    )

    # ------------------------------------------------------------------
    # Status & lifecycle
    # ------------------------------------------------------------------
    status = Column(
        Enum(MeetingStatus, name="meeting_status_enum"),
        nullable=False,
        default=MeetingStatus.SCHEDULED,
        index=True,
    )

    started_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp when the Secretary opened the meeting (IN_PROGRESS).",
    )

    ended_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp when the meeting was closed (COMPLETED or CANCELLED).",
    )

    # ------------------------------------------------------------------
    # Agenda (JSONB — structured, not free text)
    # ------------------------------------------------------------------
    agenda = Column(
        JSONB,
        nullable=True,
        doc=(
            "Structured meeting agenda stored as a JSONB array. "
            "Schema per AgendaItem (types/meeting.ts): "
            "[{id, order, title, description?, duration?, completed}]"
        ),
    )

    # ------------------------------------------------------------------
    # Minutes (IMMUTABLE after submission)
    # __no_update__ = ['minutes'] enforced by write-interceptor
    # ------------------------------------------------------------------
    minutes = Column(
        Text,
        nullable=True,
        doc=(
            "Full text of the meeting minutes as submitted by the Secretary. "
            "WRITE-ONCE: once set on a COMPLETED meeting this column is "
            "immutable.  Blueprint §1.2: 'saved as immutable objects linked "
            "to the specific meeting ID'."
        ),
    )

    minutes_submitted_at = Column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp when the Secretary submitted the final minutes.",
    )

    # ------------------------------------------------------------------
    # Quorum tracking
    # ------------------------------------------------------------------
    total_expected_members = Column(
        Integer,
        nullable=True,
        doc="Total active group members at the time of the meeting.",
    )

    quorum_met = Column(
        Boolean,
        nullable=True,
        doc=(
            "Whether the quorum threshold (typically 60%) was met at meeting open. "
            "Computed and stored at IN_PROGRESS transition; not re-derived."
        ),
    )

    next_meeting_date = Column(
        Date,
        nullable=True,
        doc="Date of the next scheduled meeting as announced at this meeting's close.",
    )

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    group         = relationship("Group",            back_populates="meetings")
    attendees     = relationship("MeetingAttendee",  back_populates="meeting",
                                  cascade="all, delete-orphan",
                                  order_by="MeetingAttendee.member_id")

    def __repr__(self) -> str:
        return f"<Meeting {self.meeting_id} group={self.group_id} date={self.scheduled_date} status={self.status}>"
