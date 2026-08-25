"""
tests/test_fines.py
-------------------
Comprehensive test suite for the Fines & Penalties Blueprint.

Test inventory (18 tests):
  1.  test_issue_fine_default_amount
  2.  test_issue_fine_custom_override_amount
  3.  test_issue_fine_custom_type_requires_reason
  4.  test_issue_fine_non_member_rejected
  5.  test_issue_fine_with_meeting_link
  6.  test_issue_fine_duplicate_meeting_rejected
  7.  test_issue_fine_non_executive_rejected
  8.  test_pay_fine_success
  9.  test_pay_fine_amount_mismatch_rejected
  10. test_pay_fine_already_paid_rejected
  11. test_pay_fine_non_cashier_rejected
  12. test_waive_fine_success
  13. test_waive_fine_already_paid_rejected
  14. test_waive_fine_non_chairperson_rejected
  15. test_waive_fine_missing_reason_rejected
  16. test_list_fines_and_filters
  17. test_get_fine_detail
  18. test_fine_write_guard_blocks_mutation
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from flask_jwt_extended import create_access_token

from app import create_app
from app.extensions import db
from app.models.financial_transaction import FinancialTransaction, TransactionType
from app.models.fine import Fine, FineStatus, FineType
from app.models.group import Group, InterestType
from app.models.group_member import GroupMember
from app.models.meeting import Meeting, MeetingStatus, MeetingType
from app.models.user import User, UserRole
from app.utils.write_guard import OperationNotPermittedError


# ---------------------------------------------------------------------------
# Fixtures & Helpers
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


def _phone():
    return f"+255{uuid.uuid4().int % 900_000_000 + 100_000_000:09d}"


def _seed_group(app):
    """
    Seed a group with CHAIRPERSON, TREASURER, SECRETARY, and 2 MEMBERs, plus an OUTSIDER.
    """
    with app.app_context():
        code = f"FN-{uuid.uuid4().hex[:6].upper()}"
        group = Group(
            code=code,
            name=f"Fines Group {code}",
            share_value=Decimal("5000.00"),
            max_shares_per_meeting=10,
            monthly_contribution=Decimal("10000.00"),
            interest_rate=Decimal("10.00"),
            social_fund_monthly_levy=Decimal("5000.00"),
            interest_calculation_type=InterestType.SIMPLE_INTEREST,
            disbursement_threshold=Decimal("500000.00"),
            social_fund_max_per_incident=Decimal("200000.00"),
            social_fund_eligibility_months=6,
            is_active=True,
        )
        chair    = User(phone_number=_phone(), full_name="Alice Chair", is_active=True)
        treas    = User(phone_number=_phone(), full_name="Bob Treas",   is_active=True)
        sec      = User(phone_number=_phone(), full_name="Carol Sec",   is_active=True)
        member1  = User(phone_number=_phone(), full_name="Dave Mbr1",  is_active=True)
        member2  = User(phone_number=_phone(), full_name="Dan Mbr2",   is_active=True)
        outsider = User(phone_number=_phone(), full_name="Eve Out",    is_active=True)

        db.session.add_all([group, chair, treas, sec, member1, member2, outsider])
        db.session.flush()

        gm_rows = [
            GroupMember(group_id=group.group_id, user_id=chair.user_id, role=UserRole.CHAIRPERSON, is_active=True, kyc_completed_at=db.func.now()),
            GroupMember(group_id=group.group_id, user_id=treas.user_id, role=UserRole.TREASURER, is_active=True, kyc_completed_at=db.func.now()),
            GroupMember(group_id=group.group_id, user_id=sec.user_id, role=UserRole.SECRETARY, is_active=True, kyc_completed_at=db.func.now()),
            GroupMember(group_id=group.group_id, user_id=member1.user_id, role=UserRole.MEMBER, is_active=True, kyc_completed_at=db.func.now()),
            GroupMember(group_id=group.group_id, user_id=member2.user_id, role=UserRole.MEMBER, is_active=True, kyc_completed_at=db.func.now()),
        ]
        db.session.add_all(gm_rows)
        db.session.commit()

        ctx = {
            "group_id": group.group_id,
            "chair_uid": chair.user_id,
            "treas_uid": treas.user_id,
            "sec_uid": sec.user_id,
            "m1_uid": member1.user_id,
            "m2_uid": member2.user_id,
            "outsider_uid": outsider.user_id,
            "chair_token": create_access_token(identity=str(chair.user_id)),
            "treas_token": create_access_token(identity=str(treas.user_id)),
            "sec_token": create_access_token(identity=str(sec.user_id)),
            "m1_token": create_access_token(identity=str(member1.user_id)),
            "m2_token": create_access_token(identity=str(member2.user_id)),
            "outsider_token": create_access_token(identity=str(outsider.user_id)),
        }
    return ctx


def _seed_meeting(app, ctx):
    """Seed a meeting for the group."""
    with app.app_context():
        meeting = Meeting(
            group_id=ctx["group_id"],
            chairperson_id=ctx["chair_uid"],
            secretary_id=ctx["sec_uid"],
            title="Monthly Governance Session",
            meeting_type=MeetingType.REGULAR,
            scheduled_date=date.today() + timedelta(days=1),
            scheduled_time="14:00",
            status=MeetingStatus.IN_PROGRESS,
            started_at=db.func.now(),
            total_expected_members=5,
            recorded_by=ctx["sec_uid"],
        )
        db.session.add(meeting)
        db.session.commit()
        return meeting.meeting_id


# ---------------------------------------------------------------------------
# Test Cases
# ---------------------------------------------------------------------------

def test_issue_fine_default_amount(client, app):
    """Issuing a LATE_ARRIVAL fine without explicit amount applies 2,000 TZS default."""
    ctx = _seed_group(app)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={
            "member_id": str(ctx["m1_uid"]),
            "fine_type": "LATE_ARRIVAL",
        },
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    assert res.status_code == 201, res.get_json()
    data = res.get_json()

    assert data["fine_type"] == "LATE_ARRIVAL"
    assert Decimal(data["amount"]) == Decimal("2000.00")
    assert data["status"] == "PENDING"
    assert data["member_id"] == str(ctx["m1_uid"])


def test_issue_fine_custom_override_amount(client, app):
    """Issuing fine with explicit amount override uses that amount."""
    ctx = _seed_group(app)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={
            "member_id": str(ctx["m1_uid"]),
            "fine_type": "ABSENCE",
            "amount": 7500.00,
        },
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 201, res.get_json()
    data = res.get_json()

    assert data["fine_type"] == "ABSENCE"
    assert Decimal(data["amount"]) == Decimal("7500.00")


def test_issue_fine_custom_type_requires_reason(client, app):
    """CUSTOM fine requires both explicit amount and reason."""
    ctx = _seed_group(app)

    # Missing reason and amount
    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={
            "member_id": str(ctx["m1_uid"]),
            "fine_type": "CUSTOM",
        },
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 400
    fields = res.get_json().get("fields", {})
    assert "amount" in fields
    assert "reason" in fields

    # Valid CUSTOM fine
    res_valid = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={
            "member_id": str(ctx["m1_uid"]),
            "fine_type": "CUSTOM",
            "amount": 10000.00,
            "reason": "Disorderly conduct during meeting",
        },
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res_valid.status_code == 201
    assert res_valid.get_json()["reason"] == "Disorderly conduct during meeting"


def test_issue_fine_non_member_rejected(client, app):
    """Target member not in the group returns 400."""
    ctx = _seed_group(app)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={
            "member_id": str(ctx["outsider_uid"]),
            "fine_type": "LATE_ARRIVAL",
        },
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    assert res.status_code == 400
    assert "not an active member" in res.get_json()["message"]


def test_issue_fine_with_meeting_link(client, app):
    """Linking fine to valid meeting succeeds."""
    ctx = _seed_group(app)
    mid = _seed_meeting(app, ctx)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={
            "member_id": str(ctx["m1_uid"]),
            "fine_type": "LATE_ARRIVAL",
            "meeting_id": str(mid),
        },
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    assert res.status_code == 201
    data = res.get_json()
    assert data["meeting_id"] == str(mid)


def test_issue_fine_duplicate_meeting_rejected(client, app):
    """Duplicate fine for same member + meeting + fine_type returns 409 Conflict."""
    ctx = _seed_group(app)
    mid = _seed_meeting(app, ctx)

    # First fine
    r1 = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={
            "member_id": str(ctx["m1_uid"]),
            "fine_type": "LATE_ARRIVAL",
            "meeting_id": str(mid),
        },
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    assert r1.status_code == 201

    # Second fine for same meeting & type
    r2 = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={
            "member_id": str(ctx["m1_uid"]),
            "fine_type": "LATE_ARRIVAL",
            "meeting_id": str(mid),
        },
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    assert r2.status_code == 409
    assert "already been assessed" in r2.get_json()["message"]


def test_issue_fine_non_executive_rejected(client, app):
    """Plain member cannot issue fines -> 403 Forbidden."""
    ctx = _seed_group(app)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={
            "member_id": str(ctx["m2_uid"]),
            "fine_type": "LATE_ARRIVAL",
        },
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert res.status_code == 403


def test_pay_fine_success(client, app):
    """Paying a fine transitions status PENDING -> PAID and creates FINE_PAYMENT ledger row."""
    ctx = _seed_group(app)

    # Issue 2,000 fine
    r_issue = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={"member_id": str(ctx["m1_uid"]), "fine_type": "LATE_ARRIVAL"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    fine_id = r_issue.get_json()["fine_id"]

    # Pay fine
    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines/{fine_id}/pay",
        json={"payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["status"] == "PAID"
    assert data["paid_at"] is not None
    assert "payment_transaction" in data
    assert Decimal(data["payment_transaction"]["amount"]) == Decimal("2000.00")

    # Verify ledger row in DB
    with app.app_context():
        tx = db.session.execute(
            db.select(FinancialTransaction).filter_by(
                group_id=ctx["group_id"],
                fine_id=uuid.UUID(fine_id),
                transaction_type=TransactionType.FINE_PAYMENT,
            )
        ).scalar_one()
        assert tx.amount == Decimal("2000.00")
        assert tx.running_balance == Decimal("2000.00")  # started from 0 -> +2000


def test_pay_fine_amount_mismatch_rejected(client, app):
    """Submitting amount != fine.amount returns 400 validation error."""
    ctx = _seed_group(app)

    r_issue = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={"member_id": str(ctx["m1_uid"]), "fine_type": "LATE_ARRIVAL"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    fine_id = r_issue.get_json()["fine_id"]

    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines/{fine_id}/pay",
        json={"payment_method": "CASH", "amount": 1000.00},  # fine is 2000
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 400
    assert "must equal the fine amount" in res.get_json()["fields"]["amount"]


def test_pay_fine_already_paid_rejected(client, app):
    """Paying an already PAID fine returns 409 Conflict."""
    ctx = _seed_group(app)

    r_issue = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={"member_id": str(ctx["m1_uid"]), "fine_type": "LATE_ARRIVAL"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    fine_id = r_issue.get_json()["fine_id"]

    # First payment
    client.post(f"/api/groups/{ctx['group_id']}/fines/{fine_id}/pay",
                json={"payment_method": "CASH"},
                headers={"Authorization": f"Bearer {ctx['treas_token']}"})

    # Second payment
    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines/{fine_id}/pay",
        json={"payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 409
    assert "PAID" in res.get_json()["message"]


def test_pay_fine_non_cashier_rejected(client, app):
    """Plain member cannot record fine payments -> 403 Forbidden."""
    ctx = _seed_group(app)

    r_issue = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={"member_id": str(ctx["m1_uid"]), "fine_type": "LATE_ARRIVAL"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    fine_id = r_issue.get_json()["fine_id"]

    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines/{fine_id}/pay",
        json={"payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert res.status_code == 403


def test_waive_fine_success(client, app):
    """Chairperson waives fine -> PENDING to WAIVED with reason and waived_by."""
    ctx = _seed_group(app)

    r_issue = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={"member_id": str(ctx["m1_uid"]), "fine_type": "ABSENCE"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    fine_id = r_issue.get_json()["fine_id"]

    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines/{fine_id}/waive",
        json={"reason": "Member had medical emergency verified by clinic note."},
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["status"] == "WAIVED"
    assert data["waived_by"] == str(ctx["chair_uid"])
    assert data["waived_at"] is not None
    assert "medical emergency" in data["reason"]


def test_waive_fine_already_paid_rejected(client, app):
    """Attempting to waive an already PAID fine returns 409 Conflict."""
    ctx = _seed_group(app)

    r_issue = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={"member_id": str(ctx["m1_uid"]), "fine_type": "ABSENCE"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    fine_id = r_issue.get_json()["fine_id"]

    # Pay fine
    client.post(f"/api/groups/{ctx['group_id']}/fines/{fine_id}/pay",
                json={"payment_method": "CASH"},
                headers={"Authorization": f"Bearer {ctx['treas_token']}"})

    # Try to waive
    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines/{fine_id}/waive",
        json={"reason": "Chairperson pardon"},
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 409
    assert "already PAID" in res.get_json()["message"]


def test_waive_fine_non_chairperson_rejected(client, app):
    """Only CHAIRPERSON can waive fines; SECRETARY / TREASURER / MEMBER return 403."""
    ctx = _seed_group(app)

    r_issue = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={"member_id": str(ctx["m1_uid"]), "fine_type": "ABSENCE"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    fine_id = r_issue.get_json()["fine_id"]

    # Try with Secretary token
    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines/{fine_id}/waive",
        json={"reason": "Secretary waiver attempt"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    assert res.status_code == 403


def test_waive_fine_missing_reason_rejected(client, app):
    """Waiving without reason returns 400 validation error."""
    ctx = _seed_group(app)

    r_issue = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={"member_id": str(ctx["m1_uid"]), "fine_type": "ABSENCE"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    fine_id = r_issue.get_json()["fine_id"]

    res = client.post(
        f"/api/groups/{ctx['group_id']}/fines/{fine_id}/waive",
        json={},
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 400
    assert "reason" in res.get_json()["fields"]


def test_list_fines_and_filters(client, app):
    """GET /fines returns paginated list and filters by status and member_id."""
    ctx = _seed_group(app)

    # Issue fine for m1 (LATE_ARRIVAL) and m2 (ABSENCE)
    r1 = client.post(f"/api/groups/{ctx['group_id']}/fines",
                     json={"member_id": str(ctx["m1_uid"]), "fine_type": "LATE_ARRIVAL"},
                     headers={"Authorization": f"Bearer {ctx['sec_token']}"})
    f1_id = r1.get_json()["fine_id"]

    client.post(f"/api/groups/{ctx['group_id']}/fines",
                json={"member_id": str(ctx["m2_uid"]), "fine_type": "ABSENCE"},
                headers={"Authorization": f"Bearer {ctx['sec_token']}"})

    # Pay f1
    client.post(f"/api/groups/{ctx['group_id']}/fines/{f1_id}/pay",
                json={"payment_method": "CASH"},
                headers={"Authorization": f"Bearer {ctx['treas_token']}"})

    # Query all fines
    res = client.get(f"/api/groups/{ctx['group_id']}/fines",
                     headers={"Authorization": f"Bearer {ctx['m1_token']}"})
    assert res.status_code == 200
    data = res.get_json()
    assert data["total"] == 2
    assert Decimal(data["summary"]["paid_amount_total"]) == Decimal("2000.00")
    assert Decimal(data["summary"]["pending_amount_total"]) == Decimal("5000.00")

    # Filter by status=PAID
    res_paid = client.get(f"/api/groups/{ctx['group_id']}/fines?status=PAID",
                          headers={"Authorization": f"Bearer {ctx['m1_token']}"})
    assert res_paid.status_code == 200
    assert res_paid.get_json()["total"] == 1
    assert res_paid.get_json()["fines"][0]["fine_id"] == f1_id

    # Filter by member_id=m2
    res_m2 = client.get(f"/api/groups/{ctx['group_id']}/fines?member_id={ctx['m2_uid']}",
                        headers={"Authorization": f"Bearer {ctx['m1_token']}"})
    assert res_m2.status_code == 200
    assert res_m2.get_json()["total"] == 1
    assert res_m2.get_json()["fines"][0]["fine_type"] == "ABSENCE"


def test_get_fine_detail(client, app):
    """GET /fines/<id> returns complete fine and transaction details."""
    ctx = _seed_group(app)

    r_issue = client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={"member_id": str(ctx["m1_uid"]), "fine_type": "LATE_ARRIVAL"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    fine_id = r_issue.get_json()["fine_id"]

    client.post(
        f"/api/groups/{ctx['group_id']}/fines/{fine_id}/pay",
        json={"payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )

    res = client.get(
        f"/api/groups/{ctx['group_id']}/fines/{fine_id}",
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert res.status_code == 200
    data = res.get_json()

    assert data["fine_id"] == fine_id
    assert data["status"] == "PAID"
    assert data["member_name"] == "Dave Mbr1"
    assert "payment_transaction" in data


def test_fine_write_guard_blocks_mutation(app):
    """Direct ORM modification of immutable columns on Fine raises OperationNotPermittedError."""
    ctx = _seed_group(app)

    with app.app_context():
        fine = Fine(
            group_id=ctx["group_id"],
            member_id=ctx["m1_uid"],
            fine_type=FineType.LATE_ARRIVAL,
            amount=Decimal("2000.00"),
            status=FineStatus.PENDING,
            recorded_by=ctx["sec_uid"],
        )
        db.session.add(fine)
        db.session.commit()
        fid = fine.fine_id

        # Attempt to mutate fine.amount (immutable column)
        f = db.session.get(Fine, fid)
        f.amount = Decimal("3000.00")
        with pytest.raises(OperationNotPermittedError, match="immutable"):
            db.session.flush()
        db.session.rollback()
