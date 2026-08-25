"""
tests/test_social_fund.py
-------------------------
Comprehensive test suite for the Social Fund Engine Blueprint.

Test inventory (22 tests):
  1.  test_record_single_contribution_default_amount
  2.  test_record_single_contribution_custom_amount
  3.  test_record_batch_contributions
  4.  test_record_contributions_non_cashier_rejected
  5.  test_submit_claim_success_self
  6.  test_submit_claim_by_executive_on_behalf
  7.  test_submit_claim_exceeds_incident_ceiling_rejected
  8.  test_submit_claim_tenure_too_short_rejected
  9.  test_submit_claim_tenure_waived_by_executive
  10. test_submit_claim_duplicate_active_case_rejected
  11. test_submit_claim_outsider_rejected
  12. test_approve_claim_success
  13. test_approve_claim_amount_exceeds_requested_rejected
  14. test_approve_claim_non_executive_rejected
  15. test_reject_claim_success
  16. test_reject_claim_missing_reason_rejected
  17. test_disburse_claim_success
  18. test_disburse_claim_insufficient_reserve_rejected
  19. test_disburse_claim_wrong_state_rejected
  20. test_get_social_fund_summary_and_claims_list
  21. test_get_claim_detail
  22. test_social_fund_write_guard_blocks_mutation
"""

import uuid
from datetime import datetime, timezone, timedelta
from decimal import Decimal

import pytest
from flask_jwt_extended import create_access_token

from app import create_app
from app.extensions import db
from app.models.financial_transaction import FinancialTransaction, TransactionType
from app.models.group import Group, InterestType
from app.models.group_member import GroupMember
from app.models.social_fund import (
    SocialFundCase,
    SocialFundCaseType,
    SocialFundStatus,
)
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


def _seed_social_fund_group(app, *, member_tenure_months=7):
    """
    Seed a group with CHAIRPERSON, TREASURER, SECRETARY, and 2 MEMBERs.
    The primary member (m1) is backdated by `member_tenure_months` to satisfy eligibility.
    """
    with app.app_context():
        code = f"SF-{uuid.uuid4().hex[:6].upper()}"
        group = Group(
            code=code,
            name=f"Social Fund Group {code}",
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
        member1  = User(phone_number=_phone(), full_name="Dave Senior", is_active=True)
        member2  = User(phone_number=_phone(), full_name="Dan Junior",  is_active=True)
        outsider = User(phone_number=_phone(), full_name="Eve Out",    is_active=True)

        db.session.add_all([group, chair, treas, sec, member1, member2, outsider])
        db.session.flush()

        # Backdate member1's created_at timestamp
        backdated_date = datetime.now(timezone.utc) - timedelta(days=member_tenure_months * 31)

        gm_chair = GroupMember(group_id=group.group_id, user_id=chair.user_id, role=UserRole.CHAIRPERSON, is_active=True, kyc_completed_at=db.func.now())
        gm_treas = GroupMember(group_id=group.group_id, user_id=treas.user_id, role=UserRole.TREASURER, is_active=True, kyc_completed_at=db.func.now())
        gm_sec   = GroupMember(group_id=group.group_id, user_id=sec.user_id, role=UserRole.SECRETARY, is_active=True, kyc_completed_at=db.func.now())
        gm_m1    = GroupMember(group_id=group.group_id, user_id=member1.user_id, role=UserRole.MEMBER, is_active=True, kyc_completed_at=db.func.now())
        gm_m1.created_at = backdated_date
        gm_m2    = GroupMember(group_id=group.group_id, user_id=member2.user_id, role=UserRole.MEMBER, is_active=True, kyc_completed_at=db.func.now())
        # gm_m2 created_at is fresh (today), so tenure < 6 months

        db.session.add_all([gm_chair, gm_treas, gm_sec, gm_m1, gm_m2])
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


# ---------------------------------------------------------------------------
# Test Cases
# ---------------------------------------------------------------------------

def test_record_single_contribution_default_amount(client, app):
    """Recording contribution without amount defaults to 5,000 TZS levy."""
    ctx = _seed_social_fund_group(app)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/contributions",
        json={
            "member_id": str(ctx["m1_uid"]),
            "payment_method": "CASH",
        },
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 201, res.get_json()
    data = res.get_json()

    assert data["recorded_count"] == 1
    assert Decimal(data["total_amount_recorded"]) == Decimal("5000.00")
    assert Decimal(data["social_fund_reserve_balance"]) == Decimal("5000.00")

    # Verify ledger entry
    with app.app_context():
        tx = db.session.execute(
            db.select(FinancialTransaction).filter_by(
                group_id=ctx["group_id"],
                user_id=ctx["m1_uid"],
                transaction_type=TransactionType.SOCIAL_FUND,
            )
        ).scalar_one()
        assert tx.amount == Decimal("5000.00")
        assert tx.running_balance == Decimal("5000.00")


def test_record_single_contribution_custom_amount(client, app):
    """Recording contribution with explicit amount override uses that amount."""
    ctx = _seed_social_fund_group(app)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/contributions",
        json={
            "member_id": str(ctx["m1_uid"]),
            "amount": 15000.00,
            "payment_method": "CASH",
        },
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    assert res.status_code == 201, res.get_json()
    assert Decimal(res.get_json()["total_amount_recorded"]) == Decimal("15000.00")


def test_record_batch_contributions(client, app):
    """Recording batch contributions across multiple members in a single request."""
    ctx = _seed_social_fund_group(app)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/contributions",
        json={
            "payment_method": "CASH",
            "contributions": [
                {"member_id": str(ctx["m1_uid"]), "amount": 10000.00},
                {"member_id": str(ctx["m2_uid"]), "amount": 5000.00},
            ],
        },
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 201, res.get_json()
    data = res.get_json()

    assert data["recorded_count"] == 2
    assert Decimal(data["total_amount_recorded"]) == Decimal("15000.00")
    assert Decimal(data["social_fund_reserve_balance"]) == Decimal("15000.00")


def test_record_contributions_non_cashier_rejected(client, app):
    """Plain member cannot record contributions -> 403 Forbidden."""
    ctx = _seed_social_fund_group(app)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/contributions",
        json={"member_id": str(ctx["m1_uid"]), "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert res.status_code == 403


def test_submit_claim_success_self(client, app):
    """Eligible active member submits a claim for themselves -> 201 PENDING."""
    ctx = _seed_social_fund_group(app)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={
            "member_id": str(ctx["m1_uid"]),
            "case_type": "MEDICAL_EMERGENCY",
            "amount_requested": 150000.00,
            "description": "Hospital admission for malaria treatment",
        },
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert res.status_code == 201, res.get_json()
    data = res.get_json()

    assert data["status"] == "PENDING"
    assert data["case_type"] == "MEDICAL_EMERGENCY"
    assert Decimal(data["amount_requested"]) == Decimal("150000.00")
    assert data["member_id"] == str(ctx["m1_uid"])


def test_submit_claim_by_executive_on_behalf(client, app):
    """Executive submits a claim on behalf of another member."""
    ctx = _seed_social_fund_group(app)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={
            "member_id": str(ctx["m1_uid"]),
            "case_type": "FUNERAL_SUPPORT",
            "amount_requested": 100000.00,
            "description": "Bereavement support for family",
        },
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 201, res.get_json()
    assert res.get_json()["case_type"] == "FUNERAL_SUPPORT"


def test_submit_claim_exceeds_incident_ceiling_rejected(client, app):
    """Amount requested exceeding social_fund_max_per_incident (200,000) -> 400."""
    ctx = _seed_social_fund_group(app)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={
            "member_id": str(ctx["m1_uid"]),
            "case_type": "MEDICAL_EMERGENCY",
            "amount_requested": 250000.00,  # exceeds 200,000 ceiling
            "description": "Extensive surgery",
        },
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert res.status_code == 400
    assert "exceeds" in res.get_json()["message"]


def test_submit_claim_tenure_too_short_rejected(client, app):
    """Member active for < 6 months cannot claim without waiver -> 400."""
    ctx = _seed_social_fund_group(app)

    # m2 has fresh membership (< 6 months)
    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={
            "member_id": str(ctx["m2_uid"]),
            "case_type": "MEDICAL_EMERGENCY",
            "amount_requested": 50000.00,
            "description": "Medical visit",
        },
        headers={"Authorization": f"Bearer {ctx['m2_token']}"},
    )
    assert res.status_code == 400
    assert "tenure" in res.get_json()["message"].lower()


def test_submit_claim_tenure_waived_by_executive(client, app):
    """Executive sets tenure_waived=True allowing a newer member to claim."""
    ctx = _seed_social_fund_group(app)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={
            "member_id": str(ctx["m2_uid"]),
            "case_type": "MEDICAL_EMERGENCY",
            "amount_requested": 50000.00,
            "description": "Emergency surgery (tenure waived)",
            "tenure_waived": True,
        },
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 201, res.get_json()
    assert res.get_json()["status"] == "PENDING"


def test_submit_claim_duplicate_active_case_rejected(client, app):
    """Submitting duplicate active claim of same case_type -> 409 Conflict."""
    ctx = _seed_social_fund_group(app)

    # First claim
    r1 = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={
            "member_id": str(ctx["m1_uid"]),
            "case_type": "MEDICAL_EMERGENCY",
            "amount_requested": 100000.00,
            "description": "First claim",
        },
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert r1.status_code == 201

    # Second claim for same case_type
    r2 = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={
            "member_id": str(ctx["m1_uid"]),
            "case_type": "MEDICAL_EMERGENCY",
            "amount_requested": 50000.00,
            "description": "Second claim",
        },
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert r2.status_code == 409
    assert "already exists" in r2.get_json()["message"]


def test_submit_claim_outsider_rejected(client, app):
    """Non-member cannot submit claims -> 403 Forbidden."""
    ctx = _seed_social_fund_group(app)

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={
            "member_id": str(ctx["m1_uid"]),
            "case_type": "MEDICAL_EMERGENCY",
            "amount_requested": 50000.00,
            "description": "Outsider attempt",
        },
        headers={"Authorization": f"Bearer {ctx['outsider_token']}"},
    )
    assert res.status_code == 403


def test_approve_claim_success(client, app):
    """Chairperson approves claim (PENDING -> APPROVED)."""
    ctx = _seed_social_fund_group(app)

    r_claim = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={"member_id": str(ctx["m1_uid"]), "case_type": "EDUCATION", "amount_requested": 80000.00, "description": "School fees"},
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    claim_id = r_claim.get_json()["case_id"]

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims/{claim_id}/approve",
        json={"amount_approved": 80000.00},
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["status"] == "APPROVED"
    assert Decimal(data["amount_disbursed"]) == Decimal("80000.00")
    assert data["approved_by"] == str(ctx["chair_uid"])
    assert data["decided_at"] is not None


def test_approve_claim_amount_exceeds_requested_rejected(client, app):
    """Approving amount > amount_requested returns 400 validation error."""
    ctx = _seed_social_fund_group(app)

    r_claim = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={"member_id": str(ctx["m1_uid"]), "case_type": "EDUCATION", "amount_requested": 50000.00, "description": "Fees"},
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    claim_id = r_claim.get_json()["case_id"]

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims/{claim_id}/approve",
        json={"amount_approved": 70000.00},  # > 50000
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    assert res.status_code == 400
    assert "Cannot approve more than requested" in res.get_json()["fields"]["amount_approved"]


def test_approve_claim_non_executive_rejected(client, app):
    """Plain member cannot approve claims -> 403 Forbidden."""
    ctx = _seed_social_fund_group(app)

    r_claim = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={"member_id": str(ctx["m1_uid"]), "case_type": "EDUCATION", "amount_requested": 50000.00, "description": "Fees"},
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    claim_id = r_claim.get_json()["case_id"]

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims/{claim_id}/approve",
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert res.status_code == 403


def test_reject_claim_success(client, app):
    """Rejecting a claim sets status REJECTED and saves rejection_reason."""
    ctx = _seed_social_fund_group(app)

    r_claim = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={"member_id": str(ctx["m1_uid"]), "case_type": "OTHER", "amount_requested": 50000.00, "description": "Miscellaneous"},
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    claim_id = r_claim.get_json()["case_id"]

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims/{claim_id}/reject",
        json={"rejection_reason": "Outside established group welfare guidelines."},
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["status"] == "REJECTED"
    assert "Outside established" in data["rejection_reason"]


def test_reject_claim_missing_reason_rejected(client, app):
    """Rejecting without rejection_reason returns 400 validation error."""
    ctx = _seed_social_fund_group(app)

    r_claim = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={"member_id": str(ctx["m1_uid"]), "case_type": "OTHER", "amount_requested": 50000.00, "description": "Misc"},
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    claim_id = r_claim.get_json()["case_id"]

    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims/{claim_id}/reject",
        json={},
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 400
    assert "rejection_reason" in res.get_json()["fields"]


def test_disburse_claim_success(client, app):
    """Disbursing an approved claim transitions APPROVED -> DISBURSED and creates EXPENSE ledger outflow."""
    ctx = _seed_social_fund_group(app)

    # 1. Seed Social Fund reserve pool with 100,000 TZS
    client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/contributions",
        json={"member_id": str(ctx["m1_uid"]), "amount": 100000.00, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )

    # 2. Submit & Approve claim for 50,000 TZS
    r_claim = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={"member_id": str(ctx["m1_uid"]), "case_type": "MEDICAL_EMERGENCY", "amount_requested": 50000.00, "description": "Emergency"},
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    claim_id = r_claim.get_json()["case_id"]

    client.post(f"/api/groups/{ctx['group_id']}/social-fund/claims/{claim_id}/approve",
                headers={"Authorization": f"Bearer {ctx['chair_token']}"})

    # 3. Disburse
    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims/{claim_id}/disburse",
        json={"payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["status"] == "DISBURSED"
    assert data["disbursed_by"] == str(ctx["treas_uid"])
    assert data["disbursed_at"] is not None
    assert "payment_transaction" in data
    assert Decimal(data["payment_transaction"]["amount"]) == Decimal("50000.00")

    # 4. Verify reserve pool balance in summary: 100k - 50k = 50k
    r_summary = client.get(f"/api/groups/{ctx['group_id']}/social-fund",
                           headers={"Authorization": f"Bearer {ctx['m1_token']}"})
    sum_data = r_summary.get_json()["summary"]
    assert Decimal(sum_data["reserve_balance"]) == Decimal("50000.00")
    assert Decimal(sum_data["total_contributions"]) == Decimal("100000.00")
    assert Decimal(sum_data["total_disbursements"]) == Decimal("50000.00")


def test_disburse_claim_insufficient_reserve_rejected(client, app):
    """Disbursing when claim amount exceeds Social Fund reserve pool -> 422 Unprocessable."""
    ctx = _seed_social_fund_group(app)

    # 1. Seed only 10,000 TZS into Social Fund reserve
    client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/contributions",
        json={"member_id": str(ctx["m1_uid"]), "amount": 10000.00, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )

    # 2. Submit & Approve claim for 50,000 TZS (> 10,000 available in reserve)
    r_claim = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={"member_id": str(ctx["m1_uid"]), "case_type": "MEDICAL_EMERGENCY", "amount_requested": 50000.00, "description": "Emergency"},
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    claim_id = r_claim.get_json()["case_id"]

    client.post(f"/api/groups/{ctx['group_id']}/social-fund/claims/{claim_id}/approve",
                headers={"Authorization": f"Bearer {ctx['chair_token']}"})

    # 3. Disburse attempt
    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims/{claim_id}/disburse",
        json={"payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 422
    assert "Insufficient Social Fund pool reserve" in res.get_json()["message"]


def test_disburse_claim_wrong_state_rejected(client, app):
    """Attempting to disburse a PENDING or REJECTED claim returns 409 Conflict."""
    ctx = _seed_social_fund_group(app)

    r_claim = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={"member_id": str(ctx["m1_uid"]), "case_type": "MEDICAL_EMERGENCY", "amount_requested": 50000.00, "description": "Emergency"},
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    claim_id = r_claim.get_json()["case_id"]

    # Try disburse while still PENDING
    res = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims/{claim_id}/disburse",
        json={"payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 409
    assert "APPROVED" in res.get_json()["message"]


def test_get_social_fund_summary_and_claims_list(client, app):
    """GET /social-fund returns reserve metrics and filtered claims."""
    ctx = _seed_social_fund_group(app)

    # Submit a claim
    client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={"member_id": str(ctx["m1_uid"]), "case_type": "MATERNITY", "amount_requested": 40000.00, "description": "Maternity support"},
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )

    res = client.get(
        f"/api/groups/{ctx['group_id']}/social-fund?case_type=MATERNITY",
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert "summary" in data
    assert len(data["claims"]) == 1
    assert data["claims"][0]["case_type"] == "MATERNITY"


def test_get_claim_detail(client, app):
    """GET /social-fund/claims/<id> returns complete claim details."""
    ctx = _seed_social_fund_group(app)

    r_claim = client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/claims",
        json={"member_id": str(ctx["m1_uid"]), "case_type": "MATERNITY", "amount_requested": 40000.00, "description": "Maternity support"},
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    claim_id = r_claim.get_json()["case_id"]

    res = client.get(
        f"/api/groups/{ctx['group_id']}/social-fund/claims/{claim_id}",
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    assert res.get_json()["case_id"] == claim_id
    assert res.get_json()["member_name"] == "Dave Senior"


def test_social_fund_write_guard_blocks_mutation(app):
    """Direct ORM modification of immutable columns on SocialFundCase raises OperationNotPermittedError."""
    ctx = _seed_social_fund_group(app)

    with app.app_context():
        case = SocialFundCase(
            group_id=ctx["group_id"],
            member_id=ctx["m1_uid"],
            case_type=SocialFundCaseType.MEDICAL_EMERGENCY,
            amount_requested=Decimal("50000.00"),
            description="Emergency",
            status=SocialFundStatus.PENDING,
            submitted_at=datetime.now(timezone.utc),
            recorded_by=ctx["m1_uid"],
        )
        db.session.add(case)
        db.session.commit()
        cid = case.case_id

        # Attempt to mutate amount_requested
        c = db.session.get(SocialFundCase, cid)
        c.amount_requested = Decimal("60000.00")
        with pytest.raises(OperationNotPermittedError, match="immutable"):
            db.session.flush()
        db.session.rollback()
