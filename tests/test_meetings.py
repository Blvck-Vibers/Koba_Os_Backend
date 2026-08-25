"""
tests/test_meetings.py
----------------------
Comprehensive test coverage for the Meetings & Attendance Blueprint.

Test inventory (12 tests):
  1.  test_create_meeting_success
      Open a meeting → 201, attendee roster pre-seeded, meeting_number correct.

  2.  test_create_meeting_missing_fields
      Missing title / scheduled_date / scheduled_time → 400 with field errors.

  3.  test_create_meeting_no_secretary_role
      Group missing a SECRETARY member → 422 Unprocessable.

  4.  test_concurrent_open_meeting_rejected
      Second POST /meetings while one is IN_PROGRESS → 409 Conflict.

  5.  test_attendance_bulk_roll_call
      Bulk attendance update: ATTENDED / LATE / ABSENT / EXCUSED recorded.

  6.  test_attendance_partial_idempotent
      Re-submitting the same member twice doesn't create duplicates.

  7.  test_attendance_unknown_member_rejected
      member_id not in pre-seeded roster → 400.

  8.  test_attendance_rejected_when_not_in_progress
      Roll-call after meeting is COMPLETED → 409.

  9.  test_close_meeting_success
      PATCH /close → COMPLETED, minutes locked, quorum_met computed.

  10. test_close_auto_transitions_pending_to_absent
      PENDING rows promoted to ABSENT on close.

  11. test_close_retry_returns_409
      Second call to /close (meeting already COMPLETED) → 409 Conflict.

  12. test_minutes_write_guard_locks_after_close
      Direct ORM mutation of meeting.minutes after close → OperationNotPermittedError.

  13. test_get_meeting_summary
      GET summary includes roster, attendance_summary, shares total, meeting_number.

  14. test_get_meeting_outsider_rejected
      Non-group-member cannot access GET summary → 403.
"""

import math
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from flask_jwt_extended import create_access_token

from app import create_app
from app.extensions import db
from app.models.financial_transaction import (
    FinancialTransaction,
    PaymentMethod,
    TransactionType,
)
from app.models.group import Group, InterestType
from app.models.group_member import GroupMember
from app.models.meeting import Meeting, MeetingStatus, MeetingType
from app.models.meeting_attendee import AttendanceStatus, MeetingAttendee
from app.models.user import User, UserRole
from app.utils.write_guard import OperationNotPermittedError


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def app():
    test_app = create_app("development")
    with test_app.app_context():
        yield test_app
        db.session.rollback()


@pytest.fixture
def client(app):
    return app.test_client()


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------

def _phone(prefix="71"):
    return f"+255{prefix}{uuid.uuid4().int % 10000000:07d}"


def _seed_group(app, *, with_secretary=True, with_chairperson=True, extra_members=2):
    """
    Seed a group with CHAIRPERSON, TREASURER, optional SECRETARY, and
    `extra_members` plain MEMBERs.  Returns a dict of tokens + IDs.
    """
    with app.app_context():
        code = f"MTG-{uuid.uuid4().hex[:6].upper()}"
        group = Group(
            code=code,
            name=f"Meeting Group {code}",
            share_value=Decimal("5000"),
            max_shares_per_meeting=5,
            monthly_contribution=Decimal("10000"),
            interest_rate=Decimal("10.00"),
            social_fund_monthly_levy=Decimal("5000"),
            interest_calculation_type=InterestType.SIMPLE_INTEREST,
            disbursement_threshold=Decimal("500000"),
            social_fund_max_per_incident=Decimal("200000"),
            social_fund_eligibility_months=6,
            is_active=True,
        )
        chair = User(phone_number=_phone("71"), full_name="Alice Chair", is_active=True)
        treas = User(phone_number=_phone("72"), full_name="Bob Treas", is_active=True)
        sec   = User(phone_number=_phone("73"), full_name="Carol Sec", is_active=True) if with_secretary else None
        members = [User(phone_number=_phone("7" + str(4 + i)), full_name=f"Member {i}", is_active=True)
                   for i in range(extra_members)]

        users_to_add = [chair, treas, group] + ([sec] if sec else []) + members
        db.session.add_all(users_to_add)
        db.session.flush()

        gm_rows = [
            GroupMember(group_id=group.group_id, user_id=chair.user_id,
                        role=UserRole.CHAIRPERSON, is_active=True, kyc_completed_at=db.func.now()),
            GroupMember(group_id=group.group_id, user_id=treas.user_id,
                        role=UserRole.TREASURER, is_active=True, kyc_completed_at=db.func.now()),
        ]
        if sec:
            gm_rows.append(GroupMember(group_id=group.group_id, user_id=sec.user_id,
                                       role=UserRole.SECRETARY, is_active=True, kyc_completed_at=db.func.now()))
        for m in members:
            gm_rows.append(GroupMember(group_id=group.group_id, user_id=m.user_id,
                                       role=UserRole.MEMBER, is_active=True, kyc_completed_at=db.func.now()))
        db.session.add_all(gm_rows)
        db.session.commit()

        result = {
            "group_id": group.group_id,
            "chair_token": create_access_token(identity=str(chair.user_id)),
            "treas_token": create_access_token(identity=str(treas.user_id)),
            "chair_uid": chair.user_id,
            "treas_uid": treas.user_id,
            "member_uids": [m.user_id for m in members],
        }
        if sec:
            result["sec_token"] = create_access_token(identity=str(sec.user_id))
            result["sec_uid"] = sec.user_id
        else:
            result["sec_token"] = None
            result["sec_uid"] = None

    return result


def _open_meeting_body(title="August Meeting"):
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    return {
        "title": title,
        "meeting_type": "REGULAR",
        "scheduled_date": tomorrow,
        "scheduled_time": "14:00",
        "location": "Community Hall",
    }


# ---------------------------------------------------------------------------
# Test: Create Meeting
# ---------------------------------------------------------------------------

def test_create_meeting_success(client, app):
    """POST /meetings → 201, roster pre-seeded, meeting_number correct."""
    ctx = _seed_group(app, extra_members=3)
    group_id = ctx["group_id"]
    sec_token = ctx["sec_token"]

    res = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body(),
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res.status_code == 201, res.get_json()
    data = res.get_json()

    assert data["meeting_number"] == 1
    assert data["status"] == "IN_PROGRESS"
    # Group has: CHAIRPERSON + TREASURER + SECRETARY + 3 MEMBERs = 6 members
    assert data["total_expected_members"] == 6
    assert data["attendees_seeded"] == 6

    # Verify MeetingAttendee rows are PENDING in DB
    with app.app_context():
        rows = db.session.execute(
            db.select(MeetingAttendee).filter_by(
                meeting_id=uuid.UUID(data["meeting_id"])
            )
        ).scalars().all()
        assert len(rows) == 6
        assert all(r.status == AttendanceStatus.PENDING for r in rows)


def test_create_meeting_missing_fields(client, app):
    """Missing title / scheduled_date / scheduled_time → 400."""
    ctx = _seed_group(app)
    group_id = ctx["group_id"]
    sec_token = ctx["sec_token"]

    res = client.post(
        f"/api/groups/{group_id}/meetings",
        json={},
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res.status_code == 400
    fields = res.get_json().get("fields", {})
    assert "title" in fields
    assert "scheduled_date" in fields
    assert "scheduled_time" in fields


def test_create_meeting_no_secretary_role(client, app):
    """Group with no SECRETARY → 422 Unprocessable."""
    ctx = _seed_group(app, with_secretary=False)
    group_id = ctx["group_id"]
    chair_token = ctx["chair_token"]

    res = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body(),
        headers={"Authorization": f"Bearer {chair_token}"},
    )
    assert res.status_code == 422
    assert "SECRETARY" in res.get_json()["message"]


def test_concurrent_open_meeting_rejected(client, app):
    """Second POST /meetings while one is IN_PROGRESS → 409 Conflict."""
    ctx = _seed_group(app)
    group_id = ctx["group_id"]
    sec_token = ctx["sec_token"]

    # Open first meeting
    res1 = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body("First Meeting"),
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res1.status_code == 201
    open_id = res1.get_json()["meeting_id"]

    # Attempt to open a second meeting
    res2 = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body("Second Meeting"),
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res2.status_code == 409
    data2 = res2.get_json()
    assert data2["error"] == "conflict"
    assert data2["open_meeting_id"] == open_id


# ---------------------------------------------------------------------------
# Test: Attendance Roll-Call
# ---------------------------------------------------------------------------

def test_attendance_bulk_roll_call(client, app):
    """Bulk attendance correctly records all statuses and returns a summary."""
    ctx = _seed_group(app, extra_members=2)
    group_id = ctx["group_id"]
    sec_token = ctx["sec_token"]
    member_uids = ctx["member_uids"]  # 2 plain MEMBERs
    chair_uid = ctx["chair_uid"]
    treas_uid = ctx["treas_uid"]
    sec_uid = ctx["sec_uid"]

    # Open meeting
    res_open = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body(),
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res_open.status_code == 201
    meeting_id = res_open.get_json()["meeting_id"]

    attendance = [
        {"member_id": str(chair_uid),        "status": "ATTENDED", "arrival_time": "14:00"},
        {"member_id": str(treas_uid),         "status": "LATE",     "arrival_time": "14:30"},
        {"member_id": str(sec_uid),           "status": "ATTENDED", "arrival_time": "13:55"},
        {"member_id": str(member_uids[0]),    "status": "EXCUSED",  "excuse_reason": "Medical"},
        {"member_id": str(member_uids[1]),    "status": "ABSENT"},
    ]

    res = client.post(
        f"/api/groups/{group_id}/meetings/{meeting_id}/attendance",
        json={"attendance": attendance},
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["recorded"] == 5
    summary = data["summary"]
    assert summary["ATTENDED"] == 2
    assert summary["LATE"] == 1
    assert summary["EXCUSED"] == 1
    assert summary["ABSENT"] == 1
    # 1 member (PENDING) was not submitted → remains PENDING in roster
    assert summary["PENDING"] == 0  # wait — we have 5 members in group + chair+treas+sec = 5 submitted, so 0 pending remaining... 
    # Wait: the group has CHAIRPERSON + TREASURER + SECRETARY + 2 MEMBERS = 5 total members
    # We submitted 5 attendance entries → 0 PENDING remaining
    assert summary["PENDING"] == 0


def test_attendance_partial_idempotent(client, app):
    """Submitting the same member twice updates, not duplicates, the row."""
    ctx = _seed_group(app)
    group_id = ctx["group_id"]
    sec_token = ctx["sec_token"]
    chair_uid = ctx["chair_uid"]

    res_open = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body(),
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    meeting_id = res_open.get_json()["meeting_id"]

    # First submission: ABSENT
    client.post(
        f"/api/groups/{group_id}/meetings/{meeting_id}/attendance",
        json={"attendance": [{"member_id": str(chair_uid), "status": "ABSENT"}]},
        headers={"Authorization": f"Bearer {sec_token}"},
    )

    # Second submission: correct to ATTENDED
    res2 = client.post(
        f"/api/groups/{group_id}/meetings/{meeting_id}/attendance",
        json={"attendance": [{"member_id": str(chair_uid), "status": "ATTENDED", "arrival_time": "14:05"}]},
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res2.status_code == 200

    # Verify only one row exists with the updated status
    with app.app_context():
        rows = db.session.execute(
            db.select(MeetingAttendee).filter_by(
                meeting_id=uuid.UUID(meeting_id),
                member_id=chair_uid,
            )
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].status == AttendanceStatus.ATTENDED
        assert rows[0].arrival_time == "14:05"


def test_attendance_unknown_member_rejected(client, app):
    """member_id not pre-seeded in roster → 400."""
    ctx = _seed_group(app)
    group_id = ctx["group_id"]
    sec_token = ctx["sec_token"]

    res_open = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body(),
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    meeting_id = res_open.get_json()["meeting_id"]

    fake_uid = uuid.uuid4()
    res = client.post(
        f"/api/groups/{group_id}/meetings/{meeting_id}/attendance",
        json={"attendance": [{"member_id": str(fake_uid), "status": "ATTENDED"}]},
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res.status_code == 400
    errors = res.get_json()["errors"]
    assert any("not found in this meeting's roster" in e["error"] for e in errors)


def test_attendance_rejected_when_not_in_progress(client, app):
    """Roll-call after meeting is COMPLETED → 409 Conflict."""
    ctx = _seed_group(app)
    group_id = ctx["group_id"]
    sec_token = ctx["sec_token"]
    chair_uid = ctx["chair_uid"]

    # Open and immediately close the meeting
    res_open = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body(),
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    meeting_id = res_open.get_json()["meeting_id"]

    client.patch(
        f"/api/groups/{group_id}/meetings/{meeting_id}/close",
        json={"minutes": "Meeting concluded."},
        headers={"Authorization": f"Bearer {sec_token}"},
    )

    # Attempt roll-call on closed meeting
    res = client.post(
        f"/api/groups/{group_id}/meetings/{meeting_id}/attendance",
        json={"attendance": [{"member_id": str(chair_uid), "status": "ATTENDED"}]},
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res.status_code == 409
    assert "IN_PROGRESS" in res.get_json()["message"]


# ---------------------------------------------------------------------------
# Test: Close Meeting
# ---------------------------------------------------------------------------

def test_close_meeting_success(client, app):
    """PATCH /close → COMPLETED, minutes locked, quorum_met computed."""
    ctx = _seed_group(app, extra_members=3)
    group_id = ctx["group_id"]
    sec_token = ctx["sec_token"]
    chair_uid = ctx["chair_uid"]
    treas_uid = ctx["treas_uid"]
    sec_uid = ctx["sec_uid"]

    # Open meeting
    res_open = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body(),
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    meeting_id = res_open.get_json()["meeting_id"]
    total_members = res_open.get_json()["total_expected_members"]  # 7 (chair+treas+sec+3 members)

    # Record 5 attended out of 7 (> 60% quorum)
    attendance = [
        {"member_id": str(chair_uid), "status": "ATTENDED"},
        {"member_id": str(treas_uid), "status": "ATTENDED"},
        {"member_id": str(sec_uid),   "status": "ATTENDED"},
        {"member_id": str(ctx["member_uids"][0]), "status": "ATTENDED"},
        {"member_id": str(ctx["member_uids"][1]), "status": "ATTENDED"},
        # [2] left as PENDING → auto-promoted to ABSENT at close
    ]
    client.post(
        f"/api/groups/{group_id}/meetings/{meeting_id}/attendance",
        json={"attendance": attendance},
        headers={"Authorization": f"Bearer {sec_token}"},
    )

    # Close the meeting
    res_close = client.patch(
        f"/api/groups/{group_id}/meetings/{meeting_id}/close",
        json={
            "minutes": "The meeting was called to order at 14:00...",
            "next_meeting_date": "2026-09-27",
        },
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res_close.status_code == 200, res_close.get_json()
    data = res_close.get_json()

    assert data["status"] == "COMPLETED"
    assert data["minutes_locked"] is True
    assert data["quorum_met"] is True  # 5 present ≥ ceil(7 * 0.60) = 5
    assert data["next_meeting_date"] == "2026-09-27"
    assert data["pending_auto_promoted_to_absent"] == 1  # member[2] not submitted → auto-ABSENT


def test_close_auto_transitions_pending_to_absent(client, app):
    """All PENDING attendees are promoted to ABSENT when meeting closes."""
    ctx = _seed_group(app, extra_members=2)
    group_id = ctx["group_id"]
    sec_token = ctx["sec_token"]

    # Open meeting — do NOT record any attendance
    res_open = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body(),
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    meeting_id = res_open.get_json()["meeting_id"]
    total = res_open.get_json()["total_expected_members"]

    # Close immediately — all members still PENDING
    res_close = client.patch(
        f"/api/groups/{group_id}/meetings/{meeting_id}/close",
        json={"minutes": "Emergency close with no attendance recorded."},
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res_close.status_code == 200
    data = res_close.get_json()

    assert data["pending_auto_promoted_to_absent"] == total
    assert data["attendance_summary"]["PENDING"] == 0
    assert data["attendance_summary"]["ABSENT"] == total
    # quorum_met should be False (0 present < 60% threshold)
    assert data["quorum_met"] is False


def test_close_meeting_requires_minutes(client, app):
    """PATCH /close without minutes → 400."""
    ctx = _seed_group(app)
    group_id = ctx["group_id"]
    sec_token = ctx["sec_token"]

    res_open = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body(),
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    meeting_id = res_open.get_json()["meeting_id"]

    res = client.patch(
        f"/api/groups/{group_id}/meetings/{meeting_id}/close",
        json={},
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res.status_code == 400
    assert "minutes" in res.get_json()["message"]


def test_close_retry_returns_409(client, app):
    """Second call to /close on an already COMPLETED meeting → 409 Conflict."""
    ctx = _seed_group(app)
    group_id = ctx["group_id"]
    sec_token = ctx["sec_token"]

    res_open = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body(),
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    meeting_id = res_open.get_json()["meeting_id"]

    # First close — succeeds
    res1 = client.patch(
        f"/api/groups/{group_id}/meetings/{meeting_id}/close",
        json={"minutes": "First close attempt — valid minutes."},
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res1.status_code == 200

    # Second close — returns 409 (pre-check fires before write_guard)
    res2 = client.patch(
        f"/api/groups/{group_id}/meetings/{meeting_id}/close",
        json={"minutes": "Retry attempt — should be blocked."},
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res2.status_code == 409
    data2 = res2.get_json()
    assert data2["error"] == "conflict"
    assert "already closed" in data2["message"]


def test_minutes_write_guard_locks_after_close(app):
    """
    Direct ORM mutation of meeting.minutes after close raises OperationNotPermittedError.
    This verifies the write_guard's write-once semantics at the model layer.
    """
    ctx = _seed_group(app)
    group_id = ctx["group_id"]

    with app.app_context():
        # Find CHAIRPERSON and SECRETARY for meeting creation
        chair_gm = db.session.execute(
            db.select(GroupMember).filter_by(group_id=group_id, role=UserRole.CHAIRPERSON)
        ).scalar_one()
        sec_gm = db.session.execute(
            db.select(GroupMember).filter_by(group_id=group_id, role=UserRole.SECRETARY)
        ).scalar_one()

        tomorrow = date.today() + timedelta(days=1)
        meeting = Meeting(
            group_id=group_id,
            chairperson_id=chair_gm.user_id,
            secretary_id=sec_gm.user_id,
            title="Write Guard Test Meeting",
            meeting_type=MeetingType.REGULAR,
            scheduled_date=tomorrow,
            scheduled_time="10:00",
            status=MeetingStatus.IN_PROGRESS,
            started_at=db.func.now(),
            total_expected_members=1,
            recorded_by=chair_gm.user_id,
        )
        db.session.add(meeting)
        db.session.commit()
        mid = meeting.meeting_id

        # --- First write of minutes (NULL → text) — must SUCCEED ---
        m = db.session.get(Meeting, mid)
        m.status = MeetingStatus.COMPLETED
        m.ended_at = db.func.now()
        m.minutes = "These are the official meeting minutes."
        db.session.commit()   # write_guard allows first write (old value was NULL)

        # --- Second write (text → different text) — must RAISE ---
        m2 = db.session.get(Meeting, mid)
        m2.minutes = "Attempting to overwrite the locked minutes."
        with pytest.raises(OperationNotPermittedError, match="immutable"):
            db.session.flush()
        db.session.rollback()


# ---------------------------------------------------------------------------
# Test: GET Meeting Summary
# ---------------------------------------------------------------------------

def test_get_meeting_summary(client, app):
    """GET /meetings/<id> returns full roster, summary, and share total."""
    ctx = _seed_group(app, extra_members=1)
    group_id = ctx["group_id"]
    sec_token = ctx["sec_token"]
    treas_token = ctx["treas_token"]
    member_token = create_access_token(identity=str(ctx["member_uids"][0]))
    treas_uid = ctx["treas_uid"]
    chair_uid = ctx["chair_uid"]
    sec_uid = ctx["sec_uid"]

    # Open meeting
    res_open = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body(),
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res_open.status_code == 201
    meeting_id = res_open.get_json()["meeting_id"]

    # Record a share purchase during the meeting (linked by timestamp)
    client.post(
        f"/api/groups/{group_id}/transactions/shares",
        json={"user_id": str(ctx["member_uids"][0]), "share_count": 2, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {treas_token}"},
    )

    # Record partial attendance
    client.post(
        f"/api/groups/{group_id}/meetings/{meeting_id}/attendance",
        json={"attendance": [
            {"member_id": str(chair_uid), "status": "ATTENDED"},
            {"member_id": str(sec_uid),   "status": "ATTENDED"},
        ]},
        headers={"Authorization": f"Bearer {sec_token}"},
    )

    # Close the meeting
    client.patch(
        f"/api/groups/{group_id}/meetings/{meeting_id}/close",
        json={"minutes": "Full minutes text.", "next_meeting_date": "2026-10-01"},
        headers={"Authorization": f"Bearer {sec_token}"},
    )

    # GET summary — any group member can access
    res = client.get(
        f"/api/groups/{group_id}/meetings/{meeting_id}",
        headers={"Authorization": f"Bearer {member_token}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["meeting_id"] == meeting_id
    assert data["meeting_number"] == 1
    assert data["status"] == "COMPLETED"
    assert data["minutes"] == "Full minutes text."
    assert data["next_meeting_date"] == "2026-10-01"
    assert "attendance" in data
    assert "attendance_summary" in data

    # 2 ATTENDED, rest auto-promoted to ABSENT (chair+sec+treas+1member = 4 members total)
    assert data["attendance_summary"]["ATTENDED"] == 2

    # shares_purchased_during_session should reflect the purchase
    assert Decimal(data["shares_purchased_during_session"]) == Decimal("10000.00")  # 2 * 5000


def test_get_meeting_outsider_rejected(client, app):
    """A user not in the group cannot access the meeting summary → 403."""
    ctx = _seed_group(app)
    group_id = ctx["group_id"]
    sec_token = ctx["sec_token"]

    # Create an outsider with no group membership
    with app.app_context():
        outsider = User(phone_number=_phone("79"), full_name="Outsider", is_active=True)
        db.session.add(outsider)
        db.session.commit()
        outsider_token = create_access_token(identity=str(outsider.user_id))

    res_open = client.post(
        f"/api/groups/{group_id}/meetings",
        json=_open_meeting_body(),
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    meeting_id = res_open.get_json()["meeting_id"]

    res = client.get(
        f"/api/groups/{group_id}/meetings/{meeting_id}",
        headers={"Authorization": f"Bearer {outsider_token}"},
    )
    assert res.status_code == 403
