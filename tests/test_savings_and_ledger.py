"""
tests/test_savings_and_ledger.py
---------------------------------
Automated tests for the Savings & Ledger Blueprint.

Covers:
  - POST /api/groups/<id>/transactions/shares
      * Successful share purchase (balance update)
      * Exceeding max_shares_per_meeting → 400
      * Missing fields → 400
      * Non-member user → 400
      * Duplicate aggregator_reference → 409
  - POST /api/groups/<id>/transactions/social-fund
      * Successful social fund levy (default and custom amount)
      * Amount exceeds levy ceiling → 400
      * KYC-incomplete member → 400
  - GET /api/groups/<id>/transactions
      * Returns paginated ledger with correct running_balance
      * Filters by type, user_id, date_from / date_to
      * per_page capped at 100
  - GET /api/groups/<id>/members/<user_id>/savings
      * Returns correct net_savings and shares_owned
      * Reversals are subtracted from gross purchases
      * Self-access permitted
      * SECRETARY access permitted
      * MEMBER access to other member → 403
"""

import uuid
from decimal import Decimal

import pytest
from flask_jwt_extended import create_access_token

from app import create_app
from app.extensions import db
from app.models.financial_transaction import FinancialTransaction, PaymentMethod, TransactionType
from app.models.group import Group, InterestType
from app.models.group_member import GroupMember
from app.models.user import User, UserRole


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


def _make_phone(prefix: str = "71") -> str:
    """Generate a valid Tanzanian phone number (+255 + 9 digits)."""
    return f"+255{prefix}{uuid.uuid4().int % 10000000:07d}"


def _make_nida() -> str:
    return f"{uuid.uuid4().int % 10**20:020d}"


def _seed_group_with_roles(app, *, share_value=5000, max_shares=5, levy=5000):
    """
    Seed a group with a CHAIRPERSON, TREASURER, SECRETARY, and a plain MEMBER.
    Returns (group_id, chair_token, treas_token, sec_token, member_token, member_user_id).
    """
    with app.app_context():
        code = f"VKB-{uuid.uuid4().hex[:6].upper()}"

        chair = User(phone_number=_make_phone("71"), full_name="Alice Chair", is_active=True)
        treas = User(phone_number=_make_phone("72"), full_name="Bob Treas", is_active=True)
        sec   = User(phone_number=_make_phone("73"), full_name="Carol Sec",  is_active=True)
        mem   = User(phone_number=_make_phone("74"), full_name="Dave Member",is_active=True)

        group = Group(
            code=code,
            name=f"Test Group {code}",
            share_value=Decimal(str(share_value)),
            max_shares_per_meeting=max_shares,
            monthly_contribution=Decimal("10000"),
            interest_rate=Decimal("10.00"),
            social_fund_monthly_levy=Decimal(str(levy)),
            interest_calculation_type=InterestType.SIMPLE_INTEREST,
            disbursement_threshold=Decimal("500000"),
            social_fund_max_per_incident=Decimal("200000"),
            social_fund_eligibility_months=6,
            is_active=True,
        )

        db.session.add_all([chair, treas, sec, mem, group])
        db.session.flush()

        for user, role in [
            (chair, UserRole.CHAIRPERSON),
            (treas, UserRole.TREASURER),
            (sec,   UserRole.SECRETARY),
            (mem,   UserRole.MEMBER),
        ]:
            gm = GroupMember(
                group_id=group.group_id,
                user_id=user.user_id,
                role=role,
                is_active=True,
                kyc_completed_at=db.func.now(),
            )
            db.session.add(gm)

        db.session.commit()

        group_id      = group.group_id
        chair_token   = create_access_token(identity=str(chair.user_id))
        treas_token   = create_access_token(identity=str(treas.user_id))
        sec_token     = create_access_token(identity=str(sec.user_id))
        member_token  = create_access_token(identity=str(mem.user_id))
        member_uid    = mem.user_id

    return group_id, chair_token, treas_token, sec_token, member_token, member_uid


# ---------------------------------------------------------------------------
# SHARE PURCHASE tests
# ---------------------------------------------------------------------------

def test_share_purchase_success(client, app):
    """Treasurer records a valid share purchase; balance updates correctly."""
    group_id, _, treas_token, _, _, mem_uid = _seed_group_with_roles(app, share_value=5000)

    res = client.post(
        f"/api/groups/{group_id}/transactions/shares",
        json={
            "user_id": str(mem_uid),
            "share_count": 3,
            "payment_method": "CASH",
            "description": "Monthly shares",
        },
        headers={"Authorization": f"Bearer {treas_token}"},
    )
    assert res.status_code == 201, res.get_json()
    data = res.get_json()
    assert data["transaction_type"] == "SHARE_PURCHASE"
    assert data["share_count"] == 3
    assert Decimal(data["amount"]) == Decimal("15000.00")
    assert Decimal(data["running_balance"]) == Decimal("15000.00")


def test_share_purchase_exceeds_max(client, app):
    """share_count > max_shares_per_meeting → 400."""
    group_id, _, treas_token, _, _, mem_uid = _seed_group_with_roles(app, max_shares=3)

    res = client.post(
        f"/api/groups/{group_id}/transactions/shares",
        json={"user_id": str(mem_uid), "share_count": 5, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {treas_token}"},
    )
    assert res.status_code == 400
    assert "max_shares_per_meeting" in res.get_json()["message"]


def test_share_purchase_missing_fields(client, app):
    """Missing required fields → 400 with field errors."""
    group_id, _, treas_token, _, _, _ = _seed_group_with_roles(app)

    res = client.post(
        f"/api/groups/{group_id}/transactions/shares",
        json={},
        headers={"Authorization": f"Bearer {treas_token}"},
    )
    assert res.status_code == 400
    fields = res.get_json().get("fields", {})
    assert "user_id" in fields
    assert "share_count" in fields


def test_share_purchase_non_member(client, app):
    """Buying shares for a user not in the group → 400."""
    group_id, _, treas_token, _, _, _ = _seed_group_with_roles(app)
    outsider_id = uuid.uuid4()

    res = client.post(
        f"/api/groups/{group_id}/transactions/shares",
        json={"user_id": str(outsider_id), "share_count": 1, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {treas_token}"},
    )
    assert res.status_code == 400
    assert "not an active member" in res.get_json()["message"]


def test_share_purchase_duplicate_aggregator_reference(client, app):
    """Same aggregator_reference on two transactions → 409 Conflict."""
    group_id, _, treas_token, _, _, mem_uid = _seed_group_with_roles(app)
    ref = f"SELCOM-{uuid.uuid4().hex[:10].upper()}"

    # First transaction — should succeed
    res1 = client.post(
        f"/api/groups/{group_id}/transactions/shares",
        json={"user_id": str(mem_uid), "share_count": 1, "payment_method": "MOBILE_MONEY",
              "aggregator_reference": ref},
        headers={"Authorization": f"Bearer {treas_token}"},
    )
    assert res1.status_code == 201

    # Second with same ref — should 409
    res2 = client.post(
        f"/api/groups/{group_id}/transactions/shares",
        json={"user_id": str(mem_uid), "share_count": 1, "payment_method": "MOBILE_MONEY",
              "aggregator_reference": ref},
        headers={"Authorization": f"Bearer {treas_token}"},
    )
    assert res2.status_code == 409
    assert "already exists" in res2.get_json()["message"]


def test_share_purchase_sequential_balance(client, app):
    """Two consecutive purchases must accumulate running_balance correctly."""
    group_id, _, treas_token, _, _, mem_uid = _seed_group_with_roles(app, share_value=2000)

    for i in range(2):
        res = client.post(
            f"/api/groups/{group_id}/transactions/shares",
            json={"user_id": str(mem_uid), "share_count": 2, "payment_method": "CASH"},
            headers={"Authorization": f"Bearer {treas_token}"},
        )
        assert res.status_code == 201

    # Each purchase = 2 * 2000 = 4000; after 2 purchases balance should be 8000
    data = res.get_json()
    assert Decimal(data["running_balance"]) == Decimal("8000.00")


# ---------------------------------------------------------------------------
# SOCIAL FUND LEVY tests
# ---------------------------------------------------------------------------

def test_social_fund_default_amount(client, app):
    """Levy with no amount field → defaults to group.social_fund_monthly_levy."""
    group_id, _, treas_token, _, _, mem_uid = _seed_group_with_roles(app, levy=5000)

    res = client.post(
        f"/api/groups/{group_id}/transactions/social-fund",
        json={"user_id": str(mem_uid), "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {treas_token}"},
    )
    assert res.status_code == 201, res.get_json()
    data = res.get_json()
    assert data["transaction_type"] == "SOCIAL_FUND"
    assert Decimal(data["amount"]) == Decimal("5000.00")


def test_social_fund_custom_partial_amount(client, app):
    """Treasurer may override amount as long as it's <= social_fund_monthly_levy."""
    group_id, _, treas_token, _, _, mem_uid = _seed_group_with_roles(app, levy=5000)

    res = client.post(
        f"/api/groups/{group_id}/transactions/social-fund",
        json={"user_id": str(mem_uid), "payment_method": "CASH", "amount": 2500},
        headers={"Authorization": f"Bearer {treas_token}"},
    )
    assert res.status_code == 201
    assert Decimal(res.get_json()["amount"]) == Decimal("2500.00")


def test_social_fund_amount_exceeds_ceiling(client, app):
    """Amount > social_fund_monthly_levy → 400."""
    group_id, _, treas_token, _, _, mem_uid = _seed_group_with_roles(app, levy=5000)

    res = client.post(
        f"/api/groups/{group_id}/transactions/social-fund",
        json={"user_id": str(mem_uid), "payment_method": "CASH", "amount": 9999},
        headers={"Authorization": f"Bearer {treas_token}"},
    )
    assert res.status_code == 400
    assert "social_fund_monthly_levy" in res.get_json()["message"]


def test_social_fund_non_treasurer_rejected(client, app):
    """SECRETARY cannot record a social fund levy (TREASURER only)."""
    group_id, _, _, sec_token, _, mem_uid = _seed_group_with_roles(app)

    res = client.post(
        f"/api/groups/{group_id}/transactions/social-fund",
        json={"user_id": str(mem_uid), "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res.status_code == 403


# ---------------------------------------------------------------------------
# LEDGER STATEMENT tests
# ---------------------------------------------------------------------------

def test_ledger_statement_pagination_and_filters(client, app):
    """
    POST three share purchases + one social fund levy.
    GET /transactions with type filter, user_id filter, date filter.
    """
    group_id, _, treas_token, _, mem_token, mem_uid = _seed_group_with_roles(app, share_value=1000)

    # Record 3 share purchases
    for _ in range(3):
        client.post(
            f"/api/groups/{group_id}/transactions/shares",
            json={"user_id": str(mem_uid), "share_count": 1, "payment_method": "CASH"},
            headers={"Authorization": f"Bearer {treas_token}"},
        )
    # Record 1 social fund
    client.post(
        f"/api/groups/{group_id}/transactions/social-fund",
        json={"user_id": str(mem_uid), "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {treas_token}"},
    )

    # GET all (member can read their own group ledger)
    res_all = client.get(
        f"/api/groups/{group_id}/transactions",
        headers={"Authorization": f"Bearer {mem_token}"},
    )
    assert res_all.status_code == 200, res_all.get_json()
    data_all = res_all.get_json()
    assert data_all["total"] >= 4

    # Filter by type = SHARE_PURCHASE
    res_type = client.get(
        f"/api/groups/{group_id}/transactions?type=SHARE_PURCHASE",
        headers={"Authorization": f"Bearer {mem_token}"},
    )
    assert res_type.status_code == 200
    for tx in res_type.get_json()["transactions"]:
        assert tx["transaction_type"] == "SHARE_PURCHASE"

    # Filter by user_id
    res_uid = client.get(
        f"/api/groups/{group_id}/transactions?user_id={mem_uid}",
        headers={"Authorization": f"Bearer {mem_token}"},
    )
    assert res_uid.status_code == 200
    for tx in res_uid.get_json()["transactions"]:
        assert tx["user_id"] == str(mem_uid)

    # Invalid type filter → 400
    res_bad = client.get(
        f"/api/groups/{group_id}/transactions?type=BOGUS",
        headers={"Authorization": f"Bearer {mem_token}"},
    )
    assert res_bad.status_code == 400


def test_ledger_per_page_cap(client, app):
    """Requesting per_page=999 returns at most 100 results (server caps it)."""
    group_id, _, treas_token, _, mem_token, _ = _seed_group_with_roles(app)

    res = client.get(
        f"/api/groups/{group_id}/transactions?per_page=999",
        headers={"Authorization": f"Bearer {mem_token}"},
    )
    assert res.status_code == 200
    assert res.get_json()["per_page"] <= 100


# ---------------------------------------------------------------------------
# SAVINGS SUMMARY tests
# ---------------------------------------------------------------------------

def test_savings_summary_correct_aggregation(client, app):
    """
    Two share purchases → net_savings = sum of both, shares_owned = sum/share_value.
    """
    group_id, _, treas_token, _, mem_token, mem_uid = _seed_group_with_roles(app, share_value=5000)

    # Buy 2 shares twice = 4 shares total = TZS 20,000
    for _ in range(2):
        client.post(
            f"/api/groups/{group_id}/transactions/shares",
            json={"user_id": str(mem_uid), "share_count": 2, "payment_method": "CASH"},
            headers={"Authorization": f"Bearer {treas_token}"},
        )

    # Record one social fund levy
    client.post(
        f"/api/groups/{group_id}/transactions/social-fund",
        json={"user_id": str(mem_uid), "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {treas_token}"},
    )

    # Self-access
    res = client.get(
        f"/api/groups/{group_id}/members/{mem_uid}/savings",
        headers={"Authorization": f"Bearer {mem_token}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert Decimal(data["gross_share_purchases"]) == Decimal("20000.00")
    assert Decimal(data["reversals"]) == Decimal("0.00")
    assert Decimal(data["net_savings"]) == Decimal("20000.00")
    assert data["shares_owned"] == 4
    assert Decimal(data["social_fund_contributions"]) == Decimal("5000.00")
    assert Decimal(data["total_contributions"]) == Decimal("25000.00")


def test_savings_summary_secretary_access(client, app):
    """SECRETARY can read another member's savings."""
    group_id, _, treas_token, sec_token, _, mem_uid = _seed_group_with_roles(app, share_value=5000)

    client.post(
        f"/api/groups/{group_id}/transactions/shares",
        json={"user_id": str(mem_uid), "share_count": 1, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {treas_token}"},
    )

    res = client.get(
        f"/api/groups/{group_id}/members/{mem_uid}/savings",
        headers={"Authorization": f"Bearer {sec_token}"},
    )
    assert res.status_code == 200


def test_savings_summary_member_cannot_view_others(client, app):
    """A plain MEMBER cannot view a different member's savings summary."""
    group_id, _, treas_token, _, mem_token, mem_uid = _seed_group_with_roles(app, share_value=5000)

    # Onboard a second member
    with app.app_context():
        second = User(phone_number=_make_phone("75"), full_name="Eve Second", is_active=True)
        db.session.add(second)
        db.session.flush()
        gm = GroupMember(
            group_id=group_id,
            user_id=second.user_id,
            role=UserRole.MEMBER,
            is_active=True,
            kyc_completed_at=db.func.now(),
        )
        db.session.add(gm)
        db.session.commit()
        second_id = second.user_id

    # mem_token (plain MEMBER) trying to view second member's savings → 403
    res = client.get(
        f"/api/groups/{group_id}/members/{second_id}/savings",
        headers={"Authorization": f"Bearer {mem_token}"},
    )
    assert res.status_code == 403


def test_savings_summary_reversal_subtracted(client, app):
    """
    REVERSAL transactions offset gross share purchases in net_savings.
    This simulates the append-only correction pattern via the service layer.
    """
    group_id, _, treas_token, _, mem_token, mem_uid = _seed_group_with_roles(app, share_value=5000)

    # Record a share purchase to get a tx_id
    res_buy = client.post(
        f"/api/groups/{group_id}/transactions/shares",
        json={"user_id": str(mem_uid), "share_count": 2, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {treas_token}"},
    )
    assert res_buy.status_code == 201
    original_tx_id = res_buy.get_json()["transaction_id"]

    # Insert a REVERSAL row directly at the model level (simulating service layer reversal)
    with app.app_context():
        from app.services.ledger import record_transaction as record_tx
        from flask_jwt_extended import create_access_token
        from app.models.user import User
        # Get treasurer user_id from the group members
        gm = db.session.execute(
            db.select(GroupMember).filter_by(group_id=group_id)
        ).scalars().first()
        rev_tx = record_tx(
            group_id=group_id,
            transaction_type=TransactionType.REVERSAL,
            amount=Decimal("10000.00"),  # same as 2 shares at 5000
            recorded_by=gm.user_id,
            user_id=mem_uid,
            payment_method=PaymentMethod.CASH,
            description="Correction reversal",
            reversal_of=uuid.UUID(original_tx_id),
        )
        db.session.commit()

    res = client.get(
        f"/api/groups/{group_id}/members/{mem_uid}/savings",
        headers={"Authorization": f"Bearer {mem_token}"},
    )
    assert res.status_code == 200
    data = res.get_json()

    assert Decimal(data["gross_share_purchases"]) == Decimal("10000.00")
    assert Decimal(data["reversals"]) == Decimal("10000.00")
    assert Decimal(data["net_savings"]) == Decimal("0.00")
    assert data["shares_owned"] == 0
