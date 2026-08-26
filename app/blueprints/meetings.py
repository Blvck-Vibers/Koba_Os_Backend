"""
blueprints/meetings.py — Meetings & Attendance Blueprint
---------------------------------------------------------
Provides routes for group governance session management:

  POST  /api/groups/<id>/meetings
      Open a new meeting session.  Guards against a concurrent IN_PROGRESS
      meeting (409 Conflict).  Pre-seeds one MeetingAttendee(PENDING) row
      per active group member in the same atomic commit.
      Role: CHAIRPERSON or SECRETARY.

  POST  /api/groups/<id>/meetings/<meeting_id>/attendance
      Idempotent bulk or single-member attendance roll-call.  Updates
      existing pre-seeded MeetingAttendee rows; rejects unknown member IDs.
      Role: SECRETARY.

  PATCH /api/groups/<id>/meetings/<meeting_id>/close
      Transitions status → COMPLETED.  Requires non-empty `minutes`.
      Auto-promotes remaining PENDING attendee rows to ABSENT.
      Computes quorum_met based on final attendance counts.
      write_guard.py locks minutes after this commit (zero grace period).
      Role: CHAIRPERSON or SECRETARY.

  GET   /api/groups/<id>/meetings/<meeting_id>
      Full session record: metadata, structured agenda, attendance roster,
      attendance summary, and date-ranged share purchase total.
      Role: any active group member (@require_group_access).

Constants:
  QUORUM_THRESHOLD = 0.60   (60% per Phase 1 hardcode)
"""

import logging
import math
from datetime import datetime, timezone
from uuid import UUID

from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required
from sqlalchemy import func

from app.extensions import db
from app.models.fine import Fine, FineStatus, FineType
from app.models.financial_transaction import FinancialTransaction, TransactionType
from app.models.group import Group
from app.models.group_member import GroupMember
from app.models.meeting import Meeting, MeetingStatus, MeetingType
from app.models.meeting_attendee import AttendanceStatus, MeetingAttendee
from app.models.user import User, UserRole
from app.utils.rbac import require_group_access, require_role
from app.utils.write_guard import OperationNotPermittedError

logger = logging.getLogger(__name__)

bp = Blueprint("meetings", __name__, url_prefix="/api/groups/<uuid:group_id>")

# Phase 1 hardcoded quorum threshold (60%)
QUORUM_THRESHOLD = 0.60

# Attendance statuses that count as "present" for quorum calculation
_QUORUM_STATUSES = {AttendanceStatus.ATTENDED, AttendanceStatus.LATE, AttendanceStatus.EXCUSED}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _attendance_summary(attendees: list[MeetingAttendee]) -> dict:
    """Return a counts dict keyed by AttendanceStatus value."""
    counts = {s.value: 0 for s in AttendanceStatus}
    for a in attendees:
        counts[a.status.value] += 1
    return counts


def _meeting_number(group_id: UUID, meeting_created_at: datetime) -> int:
    """
    Compute the 1-based ordinal position of this meeting within the group,
    ordered by creation timestamp.
    """
    return db.session.execute(
        db.select(func.count()).select_from(Meeting).filter(
            Meeting.group_id == group_id,
            Meeting.created_at <= meeting_created_at,
        )
    ).scalar_one()


def _shares_in_window(
    group_id: UUID,
    started_at: datetime | None,
    ended_at: datetime | None,
) -> str:
    """
    Sum SHARE_PURCHASE transactions recorded within the meeting window.
    For an open (IN_PROGRESS) meeting, uses utcnow() as upper bound.
    """
    if started_at is None:
        return "0.00"

    upper = ended_at if ended_at else _utcnow()

    total = db.session.execute(
        db.select(func.coalesce(func.sum(FinancialTransaction.amount), 0)).filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.transaction_type == TransactionType.SHARE_PURCHASE,
            FinancialTransaction.created_at >= started_at,
            FinancialTransaction.created_at <= upper,
        )
    ).scalar_one()

    return str(total)


def _attendee_to_dict(a: MeetingAttendee, user_names: dict[UUID, str]) -> dict:
    return {
        "attendee_id": str(a.attendee_id),
        "member_id": str(a.member_id),
        "member_name": user_names.get(a.member_id),
        "status": a.status.value,
        "arrival_time": a.arrival_time,
        "excuse_reason": a.excuse_reason,
        "excuse_approved_by": str(a.excuse_approved_by) if a.excuse_approved_by else None,
    }


def _get_role_member(group_id: UUID, role: UserRole) -> UUID | None:
    """Return the user_id of the active member holding `role` in the group."""
    gm: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(group_id=group_id, role=role, is_active=True)
    ).scalar_one_or_none()
    return gm.user_id if gm else None


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/meetings
# ---------------------------------------------------------------------------

@bp.post("/meetings")
@jwt_required()
@require_role("CHAIRPERSON", "SECRETARY")
def create_meeting(group_id):
    """
    Open a new meeting session for the group.

    Role: CHAIRPERSON or SECRETARY
    Body:
        title           (str, required)
        meeting_type    (str, optional)  — REGULAR | EMERGENCY | SPECIAL (default REGULAR)
        scheduled_date  (str, required)  — YYYY-MM-DD
        scheduled_time  (str, required)  — HH:MM
        location        (str, optional)
        agenda          (list, optional) — array of AgendaItem objects
    """
    body = request.get_json(silent=True) or {}

    # --- Validate required fields ---
    errors = {}
    title = body.get("title", "").strip()
    if not title:
        errors["title"] = "Required."

    raw_date = body.get("scheduled_date", "")
    if not raw_date:
        errors["scheduled_date"] = "Required (YYYY-MM-DD)."
    else:
        try:
            from datetime import date
            scheduled_date = date.fromisoformat(raw_date)
        except ValueError:
            errors["scheduled_date"] = "Must be YYYY-MM-DD."

    raw_time = body.get("scheduled_time", "")
    if not raw_time:
        errors["scheduled_time"] = "Required (HH:MM)."
    else:
        import re
        if not re.match(r"^\d{2}:\d{2}$", raw_time):
            errors["scheduled_time"] = "Must be HH:MM format."

    raw_type = body.get("meeting_type", "REGULAR").upper()
    try:
        meeting_type = MeetingType(raw_type)
    except ValueError:
        errors["meeting_type"] = f"Must be one of: {[e.value for e in MeetingType]}."

    if errors:
        return jsonify({"error": "validation_error", "fields": errors}), 400

    # --- Load group ---
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    # --- Guard: reject if a meeting is already IN_PROGRESS for this group ---
    open_meeting: Meeting | None = db.session.execute(
        db.select(Meeting).filter_by(group_id=group_id, status=MeetingStatus.IN_PROGRESS)
    ).scalar_one_or_none()

    if open_meeting:
        return jsonify({
            "error": "conflict",
            "message": "A meeting is already in progress for this group.",
            "open_meeting_id": str(open_meeting.meeting_id),
        }), 409

    # --- Resolve Chairperson and Secretary for the meeting record ---
    chairperson_user_id = _get_role_member(group_id, UserRole.CHAIRPERSON)
    secretary_user_id = _get_role_member(group_id, UserRole.SECRETARY)

    if chairperson_user_id is None:
        return jsonify({
            "error": "unprocessable",
            "message": "Group has no active CHAIRPERSON. Cannot open a meeting.",
        }), 422

    if secretary_user_id is None:
        return jsonify({
            "error": "unprocessable",
            "message": "Group has no active SECRETARY. Cannot open a meeting.",
        }), 422

    # --- Count active members for quorum computation ---
    active_members: list[GroupMember] = db.session.execute(
        db.select(GroupMember).filter_by(group_id=group_id, is_active=True)
    ).scalars().all()
    total_members = len(active_members)

    recorded_by_id = UUID(get_jwt_identity())

    # --- Create the Meeting row ---
    now = _utcnow()
    meeting = Meeting(
        group_id=group_id,
        chairperson_id=chairperson_user_id,
        secretary_id=secretary_user_id,
        title=title,
        meeting_type=meeting_type,
        scheduled_date=scheduled_date,
        scheduled_time=raw_time,
        location=body.get("location") or None,
        agenda=body.get("agenda") or None,
        status=MeetingStatus.IN_PROGRESS,
        started_at=now,
        total_expected_members=total_members,
        recorded_by=recorded_by_id,
    )
    db.session.add(meeting)
    db.session.flush()  # get meeting_id before seeding attendees

    # --- Pre-seed one MeetingAttendee(PENDING) per active member ---
    attendee_rows = [
        MeetingAttendee(
            meeting_id=meeting.meeting_id,
            member_id=gm.user_id,
            status=AttendanceStatus.PENDING,
            recorded_by=recorded_by_id,
        )
        for gm in active_members
    ]
    db.session.add_all(attendee_rows)
    db.session.commit()

    # Compute meeting_number after commit (created_at is now set)
    mtg_number = _meeting_number(group_id, meeting.created_at)

    return jsonify({
        "meeting_id": str(meeting.meeting_id),
        "meeting_number": mtg_number,
        "title": meeting.title,
        "meeting_type": meeting.meeting_type.value,
        "status": meeting.status.value,
        "scheduled_date": meeting.scheduled_date.isoformat(),
        "scheduled_time": meeting.scheduled_time,
        "location": meeting.location,
        "chairperson_id": str(meeting.chairperson_id),
        "secretary_id": str(meeting.secretary_id),
        "total_expected_members": total_members,
        "attendees_seeded": len(attendee_rows),
        "started_at": meeting.started_at.isoformat(),
        "created_at": meeting.created_at.isoformat(),
    }), 201


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/meetings/<meeting_id>/attendance
# ---------------------------------------------------------------------------

@bp.post("/meetings/<uuid:meeting_id>/attendance")
@jwt_required()
@require_role("SECRETARY", "CHAIRPERSON")
def record_attendance(group_id, meeting_id):
    """
    Idempotent bulk roll-call attendance update.

    Role: SECRETARY or CHAIRPERSON
    Body:
        attendance  (list, required) — array of attendance records:
            member_id      (str, required)
            status         (str, required) — ATTENDED | LATE | ABSENT | EXCUSED
            arrival_time   (str, optional) — HH:MM
            excuse_reason  (str, optional) — required if status = EXCUSED

    Attendance entries can be submitted progressively — calling this endpoint
    multiple times is idempotent per (meeting_id, member_id).
    Unknown member_ids (not in pre-seeded roster) are rejected with 400.
    """
    # --- Load and validate the meeting ---
    meeting: Meeting | None = db.session.execute(
        db.select(Meeting).filter_by(meeting_id=meeting_id, group_id=group_id)
    ).scalar_one_or_none()

    if meeting is None:
        return jsonify({"error": "not_found", "message": "Meeting not found."}), 404

    if meeting.status != MeetingStatus.IN_PROGRESS:
        return jsonify({
            "error": "conflict",
            "message": (
                f"Attendance can only be recorded for an IN_PROGRESS meeting. "
                f"This meeting is {meeting.status.value}."
            ),
        }), 409

    body = request.get_json(silent=True) or {}
    raw_attendance = body.get("attendance")

    if not raw_attendance or not isinstance(raw_attendance, list):
        return jsonify({
            "error": "validation_error",
            "message": "'attendance' must be a non-empty array.",
        }), 400

    # --- Build a lookup of pre-seeded attendee rows indexed by member_id ---
    existing_rows: list[MeetingAttendee] = db.session.execute(
        db.select(MeetingAttendee).filter_by(meeting_id=meeting_id)
    ).scalars().all()
    roster_map: dict[UUID, MeetingAttendee] = {row.member_id: row for row in existing_rows}

    recorded_by_id = UUID(get_jwt_identity())
    updated_count = 0
    item_errors = []

    for i, item in enumerate(raw_attendance):
        # Validate member_id
        raw_uid = item.get("member_id")
        try:
            member_id = UUID(str(raw_uid))
        except (ValueError, TypeError):
            item_errors.append({
                "index": i,
                "member_id": raw_uid,
                "error": "Must be a valid UUID.",
            })
            continue

        # Validate status enum
        raw_status = (item.get("status") or "").upper()
        try:
            new_status = AttendanceStatus(raw_status)
        except ValueError:
            item_errors.append({
                "index": i,
                "member_id": str(member_id),
                "error": f"Invalid status '{raw_status}'. Must be one of: {[e.value for e in AttendanceStatus]}.",
            })
            continue

        # Check membership in pre-seeded roster
        attendee_row = roster_map.get(member_id)
        if attendee_row is None:
            item_errors.append({
                "index": i,
                "member_id": str(member_id),
                "error": "Member not found in this meeting's roster.",
            })
            continue

        # Validate excuse_reason is provided for EXCUSED
        excuse_reason = item.get("excuse_reason") or None
        if new_status == AttendanceStatus.EXCUSED and not excuse_reason:
            item_errors.append({
                "index": i,
                "member_id": str(member_id),
                "error": "excuse_reason is required when status = EXCUSED.",
            })
            continue

        # --- Update the existing attendee row ---
        attendee_row.status = new_status
        attendee_row.arrival_time = item.get("arrival_time") or None
        attendee_row.excuse_reason = excuse_reason
        attendee_row.excuse_approved_by = recorded_by_id if new_status == AttendanceStatus.EXCUSED else None
        attendee_row.recorded_by = recorded_by_id
        updated_count += 1

        # Auto-create attendance fine for LATE / ABSENT if not already issued
        from decimal import Decimal
        if new_status in (AttendanceStatus.LATE, AttendanceStatus.ABSENT):
            fine_type = FineType.LATE_ARRIVAL if new_status == AttendanceStatus.LATE else FineType.ABSENCE
            default_amt = Decimal("2000.00") if new_status == AttendanceStatus.LATE else Decimal("5000.00")
            existing_fine = db.session.execute(
                db.select(Fine).filter_by(
                    group_id=group_id,
                    member_id=member_id,
                    meeting_id=meeting_id,
                    fine_type=fine_type,
                )
            ).scalar_one_or_none()
            if not existing_fine:
                auto_fine = Fine(
                    group_id=group_id,
                    member_id=member_id,
                    meeting_id=meeting_id,
                    fine_type=fine_type,
                    amount=default_amt,
                    reason=f"Automated meeting roll-call fine ({new_status.value})",
                    status=FineStatus.PENDING,
                    recorded_by=recorded_by_id,
                )
                db.session.add(auto_fine)

    if item_errors:
        db.session.rollback()
        return jsonify({
            "error": "validation_error",
            "message": "One or more attendance entries failed validation.",
            "errors": item_errors,
        }), 400

    db.session.commit()

    # Reload attendees for fresh summary
    fresh_rows: list[MeetingAttendee] = db.session.execute(
        db.select(MeetingAttendee).filter_by(meeting_id=meeting_id)
    ).scalars().all()

    return jsonify({
        "meeting_id": str(meeting_id),
        "recorded": updated_count,
        "summary": _attendance_summary(fresh_rows),
    }), 200


# ---------------------------------------------------------------------------
# PATCH /api/groups/<group_id>/meetings/<meeting_id>/close
# ---------------------------------------------------------------------------

@bp.patch("/meetings/<uuid:meeting_id>/close")
@bp.post("/meetings/<uuid:meeting_id>/close")
@jwt_required()
@require_role("CHAIRPERSON", "SECRETARY")
def close_meeting(group_id, meeting_id):
    """
    Close the meeting session: transition status → COMPLETED, lock minutes.

    Role: CHAIRPERSON or SECRETARY
    Body:
        minutes          (str, required)  — full meeting minutes text
        next_meeting_date (str, optional) — YYYY-MM-DD
    """
    meeting: Meeting | None = db.session.execute(
        db.select(Meeting).filter_by(meeting_id=meeting_id, group_id=group_id)
    ).scalar_one_or_none()

    if meeting is None:
        return jsonify({"error": "not_found", "message": "Meeting not found."}), 404

    # --- Idempotent pre-check: if already COMPLETED, return 409 ---
    if meeting.status == MeetingStatus.COMPLETED:
        return jsonify({
            "error": "conflict",
            "message": "Meeting is already closed. Minutes are locked and cannot be modified.",
            "meeting_id": str(meeting_id),
            "status": "COMPLETED",
        }), 409

    if meeting.status != MeetingStatus.IN_PROGRESS:
        return jsonify({
            "error": "conflict",
            "message": f"Only an IN_PROGRESS meeting can be closed. Status is {meeting.status.value}.",
        }), 409

    body = request.get_json(silent=True) or {}

    minutes_text = (body.get("minutes") or "").strip()
    if not minutes_text:
        return jsonify({
            "error": "validation_error",
            "message": "'minutes' is required and cannot be empty.",
        }), 400

    raw_next_date = body.get("next_meeting_date")
    next_meeting_date = None
    if raw_next_date:
        try:
            from datetime import date
            next_meeting_date = date.fromisoformat(raw_next_date)
        except ValueError:
            return jsonify({
                "error": "validation_error",
                "message": "next_meeting_date must be YYYY-MM-DD.",
            }), 400

    recorded_by_id = UUID(get_jwt_identity())

    # --- Load all attendees ---
    attendees: list[MeetingAttendee] = db.session.execute(
        db.select(MeetingAttendee).filter_by(meeting_id=meeting_id)
    ).scalars().all()

    # --- Auto-transition remaining PENDING → ABSENT ---
    promoted = 0
    for a in attendees:
        if a.status == AttendanceStatus.PENDING:
            a.status = AttendanceStatus.ABSENT
            a.recorded_by = recorded_by_id
            promoted += 1

    # --- Compute quorum_met ---
    total_expected = meeting.total_expected_members or len(attendees)
    attended_count = sum(1 for a in attendees if a.status in _QUORUM_STATUSES)
    quorum_met = (attended_count / total_expected >= QUORUM_THRESHOLD) if total_expected > 0 else True

    now = _utcnow()
    meeting.status = MeetingStatus.COMPLETED
    meeting.minutes = minutes_text
    meeting.minutes_submitted_at = now
    meeting.ended_at = now
    meeting.quorum_met = quorum_met
    meeting.next_meeting_date = next_meeting_date
    meeting.recorded_by = recorded_by_id

    db.session.commit()

    # Reload attendees for fresh summary
    fresh_rows: list[MeetingAttendee] = db.session.execute(
        db.select(MeetingAttendee).filter_by(meeting_id=meeting_id)
    ).scalars().all()

    return jsonify({
        "meeting_id": str(meeting_id),
        "status": meeting.status.value,
        "minutes": meeting.minutes,
        "quorum_met": meeting.quorum_met,
        "attended_count": attended_count,
        "total_expected": total_expected,
        "pending_promoted_to_absent": promoted,
        "ended_at": meeting.ended_at.isoformat(),
        "attendance_summary": _attendance_summary(fresh_rows),
    }), 200


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/meetings — List Meetings
# ---------------------------------------------------------------------------

@bp.get("/meetings")
@jwt_required()
@require_group_access
def list_meetings(group_id):
    """
    List all meetings scheduled or recorded for this group.

    Role: any active group member.
    """
    group = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    meetings = db.session.execute(
        db.select(Meeting)
        .filter_by(group_id=group_id)
        .order_by(Meeting.created_at.desc())
    ).scalars().all()

    chair_ids = {m.chairperson_id for m in meetings}
    sec_ids = {m.secretary_id for m in meetings}
    all_uids = chair_ids | sec_ids
    user_names = {}
    if all_uids:
        users = db.session.execute(
            db.select(User).where(User.user_id.in_(all_uids))
        ).scalars().all()
        user_names = {u.user_id: u.full_name for u in users}

    result = []
    for m in meetings:
        mtg_number = _meeting_number(group_id, m.created_at)
        result.append({
            "meeting_id": str(m.meeting_id),
            "meeting_number": mtg_number,
            "title": m.title,
            "meeting_type": m.meeting_type.value,
            "status": m.status.value,
            "scheduled_date": m.scheduled_date.isoformat(),
            "scheduled_time": m.scheduled_time,
            "location": m.location,
            "chairperson_id": str(m.chairperson_id),
            "chairperson_name": user_names.get(m.chairperson_id),
            "secretary_id": str(m.secretary_id),
            "secretary_name": user_names.get(m.secretary_id),
            "started_at": m.started_at.isoformat() if m.started_at else None,
            "ended_at": m.ended_at.isoformat() if m.ended_at else None,
            "total_expected_members": m.total_expected_members,
            "quorum_met": m.quorum_met,
            "next_meeting_date": m.next_meeting_date.isoformat() if m.next_meeting_date else None,
        })

    return jsonify({
        "meetings": result,
        "total": len(result),
    }), 200


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/meetings/<meeting_id>
# ---------------------------------------------------------------------------

@bp.get("/meetings/<uuid:meeting_id>")
@jwt_required()
@require_group_access
def get_meeting(group_id, meeting_id):
    """
    Full meeting session record.

    Role: any active group member (@require_group_access)

    Returns:
        Meeting metadata, agenda, attendance roster, attendance summary,
        minutes (if COMPLETED), computed meeting_number, and
        shares_purchased_during_session (date-range approximation).
    """
    meeting: Meeting | None = db.session.execute(
        db.select(Meeting).filter_by(meeting_id=meeting_id, group_id=group_id)
    ).scalar_one_or_none()

    if meeting is None:
        return jsonify({"error": "not_found", "message": "Meeting not found."}), 404

    # --- Load attendees ---
    attendees: list[MeetingAttendee] = db.session.execute(
        db.select(MeetingAttendee).filter_by(meeting_id=meeting_id)
    ).scalars().all()

    # Bulk-load member names to avoid N+1
    member_ids = {a.member_id for a in attendees}
    extra_ids = {meeting.chairperson_id, meeting.secretary_id}
    all_ids = member_ids | extra_ids
    users = db.session.execute(
        db.select(User).where(User.user_id.in_(all_ids))
    ).scalars().all()
    user_names: dict[UUID, str] = {u.user_id: u.full_name for u in users}

    # --- Compute meeting_number ---
    mtg_number = _meeting_number(group_id, meeting.created_at)

    # --- Shares purchased during this session ---
    shares_total = _shares_in_window(group_id, meeting.started_at, meeting.ended_at)

    return jsonify({
        "meeting_id": str(meeting.meeting_id),
        "meeting_number": mtg_number,
        "title": meeting.title,
        "meeting_type": meeting.meeting_type.value,
        "status": meeting.status.value,
        "scheduled_date": meeting.scheduled_date.isoformat(),
        "scheduled_time": meeting.scheduled_time,
        "location": meeting.location,
        "chairperson_id": str(meeting.chairperson_id),
        "chairperson_name": user_names.get(meeting.chairperson_id),
        "secretary_id": str(meeting.secretary_id),
        "secretary_name": user_names.get(meeting.secretary_id),
        "started_at": meeting.started_at.isoformat() if meeting.started_at else None,
        "ended_at": meeting.ended_at.isoformat() if meeting.ended_at else None,
        "total_expected_members": meeting.total_expected_members,
        "quorum_met": meeting.quorum_met,
        "agenda": meeting.agenda,
        "minutes": meeting.minutes,
        "minutes_submitted_at": meeting.minutes_submitted_at.isoformat() if meeting.minutes_submitted_at else None,
        "next_meeting_date": meeting.next_meeting_date.isoformat() if meeting.next_meeting_date else None,
        "attendance": [_attendee_to_dict(a, user_names) for a in attendees],
        "attendance_summary": _attendance_summary(attendees),
        "shares_purchased_during_session": shares_total,
    }), 200
