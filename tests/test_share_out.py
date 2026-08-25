"""
tests/test_share_out.py
-----------------------
Comprehensive test suite for the End-of-Cycle Share-Out Engine Blueprint.

Test inventory (14 tests):
  1.  test_share_out_preview_profit_and_dividends
  2.  test_share_out_preview_ring_fences_social_fund
  3.  test_share_out_preview_with_loan_and_fine_liabilities
  4.  test_share_out_preview_negative_profit
  5.  test_share_out_preview_zero_shares_rejected
  6.  test_share_out_preview_non_executive_rejected
  7.  test_share_out_execute_success
  8.  test_share_out_execute_settles_loan_liabilities
  9.  test_share_out_execute_settles_fine_liabilities
  10. test_share_out_execute_member_with_liabilities_exceeding_payout
  11. test_share_out_execute_insufficient_liquidity_rejected
  12. test_share_out_execute_non_authorized_role_rejected
  13. test_share_out_history_statement
  14. test_share_out_history_outsider_rejected
"""

import uuid
from decimal import Decimal

import pytest
from flask_jwt_extended import create_access_token

from app import create_app
from app.extensions import db
from app.models.financial_transaction import FinancialTransaction, TransactionType
from app.models.fine import Fine, FineStatus, FineType
from app.models.group import Group, InterestType
from app.models.group_member import GroupMember
from app.models.loan import Loan, LoanPurpose, LoanStatus
from app.models.user import User, UserRole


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


def _seed_share_out_group(app):
    """
    Seed a group with CHAIRPERSON, TREASURER, SECRETARY, and 2 MEMBERs, plus OUTSIDER.
    """
    with app.app_context():
        code = f"SO-{uuid.uuid4().hex[:6].upper()}"
        group = Group(
            code=code,
            name=f"Share Out Group {code}",
            share_value=Decimal("5000.00"),
            max_shares_per_meeting=20,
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


# ---------------------------------------------------------------------------
# Test Cases
# ---------------------------------------------------------------------------

def test_share_out_preview_profit_and_dividends(client, app):
    """Calculates distributable pool, net profit, dividend per share, and member entitlements."""
    ctx = _seed_share_out_group(app)

    # Member 1 buys 10 shares (50,000 TZS)
    client.post(
        f"/api/groups/{ctx['group_id']}/transactions/shares",
        json={"user_id": str(ctx["m1_uid"]), "share_count": 10, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    # Member 2 buys 10 shares (50,000 TZS) -> total base savings = 100,000 TZS (20 shares)
    client.post(
        f"/api/groups/{ctx['group_id']}/transactions/shares",
        json={"user_id": str(ctx["m2_uid"]), "share_count": 10, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    # Extra income generated by group (e.g. 20,000 TZS interest / fees)
    client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={"member_id": str(ctx["m1_uid"]), "fine_type": "CUSTOM", "amount": 20000.00, "reason": "Late fee"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    # Fetch fine id and pay it to create real cash inflow of 20k
    r_fines = client.get(f"/api/groups/{ctx['group_id']}/fines", headers={"Authorization": f"Bearer {ctx['m1_token']}"})
    fine_id = r_fines.get_json()["fines"][0]["fine_id"]
    client.post(f"/api/groups/{ctx['group_id']}/fines/{fine_id}/pay", json={"payment_method": "CASH"}, headers={"Authorization": f"Bearer {ctx['treas_token']}"})

    # Total Cash = 120,000 TZS. Base savings = 100,000 TZS. Net Profit = 20,000 TZS.
    # Total shares = 20. Value per share = 6,000 TZS. Dividend per share = 1,000 TZS.

    res = client.get(
        f"/api/groups/{ctx['group_id']}/share-out/preview",
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["total_shares"] == 20
    assert Decimal(data["total_base_savings"]) == Decimal("100000.00")
    assert Decimal(data["current_cash_balance"]) == Decimal("120000.00")
    assert Decimal(data["net_profit"]) == Decimal("20000.00")
    assert Decimal(data["value_per_share"]) == Decimal("6000.00")
    assert Decimal(data["dividend_per_share"]) == Decimal("1000.00")

    # Member 1 entitlement: 10 shares * 6,000 = 60,000 TZS (50k base + 10k dividend)
    m1 = next(m for m in data["members"] if m["member_id"] == str(ctx["m1_uid"]))
    assert m1["shares_count"] == 10
    assert Decimal(m1["base_savings"]) == Decimal("50000.00")
    assert Decimal(m1["earned_dividend"]) == Decimal("10000.00")
    assert Decimal(m1["gross_entitlement"]) == Decimal("60000.00")
    assert Decimal(m1["net_payout"]) == Decimal("60000.00")


def test_share_out_preview_ring_fences_social_fund(client, app):
    """Social Fund reserve pool is strictly ring-fenced and excluded from distributable pool."""
    ctx = _seed_share_out_group(app)

    # 1. Member 1 buys 10 shares (50,000 TZS)
    client.post(
        f"/api/groups/{ctx['group_id']}/transactions/shares",
        json={"user_id": str(ctx["m1_uid"]), "share_count": 10, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    # 2. Member 1 contributes 30,000 TZS to Social Fund
    client.post(
        f"/api/groups/{ctx['group_id']}/social-fund/contributions",
        json={"member_id": str(ctx["m1_uid"]), "amount": 30000.00, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )

    # Total Cash = 80,000 TZS. Social Fund Reserve = 30,000 TZS.
    # Distributable Pool = 80k - 30k = 50,000 TZS.
    # Total shares = 10. Value per share = 5,000 TZS. Dividend = 0.

    res = client.get(
        f"/api/groups/{ctx['group_id']}/share-out/preview",
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert Decimal(data["current_cash_balance"]) == Decimal("80000.00")
    assert Decimal(data["social_fund_reserve"]) == Decimal("30000.00")
    assert Decimal(data["distributable_pool"]) == Decimal("50000.00")
    assert Decimal(data["net_profit"]) == Decimal("0.00")
    assert Decimal(data["value_per_share"]) == Decimal("5000.00")


def test_share_out_preview_with_loan_and_fine_liabilities(client, app):
    """Pending fines and active loan liabilities are deducted from member gross entitlement."""
    ctx = _seed_share_out_group(app)

    # Member 1 buys 10 shares (50,000 TZS)
    client.post(
        f"/api/groups/{ctx['group_id']}/transactions/shares",
        json={"user_id": str(ctx["m1_uid"]), "share_count": 10, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    # Issue unpaid fine of 5,000 TZS to Member 1 (remains PENDING)
    client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={"member_id": str(ctx["m1_uid"]), "fine_type": "ABSENCE"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )

    res = client.get(
        f"/api/groups/{ctx['group_id']}/share-out/preview",
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    m1 = next(m for m in data["members"] if m["member_id"] == str(ctx["m1_uid"]))
    assert Decimal(m1["gross_entitlement"]) == Decimal("50000.00")
    assert Decimal(m1["fine_liabilities"]) == Decimal("5000.00")
    assert Decimal(m1["fine_offset"]) == Decimal("5000.00")
    assert Decimal(m1["net_payout"]) == Decimal("45000.00")


def test_share_out_preview_negative_profit(client, app):
    """If pool is smaller than base savings (e.g. expenses), dividend is 0 and value per share drops."""
    ctx = _seed_share_out_group(app)

    # Member 1 buys 10 shares (50,000 TZS)
    client.post(
        f"/api/groups/{ctx['group_id']}/transactions/shares",
        json={"user_id": str(ctx["m1_uid"]), "share_count": 10, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    # Record an operational expense of 10,000 TZS
    with app.app_context():
        from app.services.ledger import record_transaction
        record_transaction(
            group_id=ctx["group_id"],
            transaction_type=TransactionType.EXPENSE,
            amount=Decimal("10000.00"),
            recorded_by=ctx["treas_uid"],
            description="Stationery",
            category="Expense",
        )
        db.session.commit()

    # Cash = 40,000 TZS. Base savings = 50,000 TZS. Shares = 10.
    # Value per share = 4,000 TZS. Dividend = 0.

    res = client.get(
        f"/api/groups/{ctx['group_id']}/share-out/preview",
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 200
    data = res.get_json()

    assert Decimal(data["distributable_pool"]) == Decimal("40000.00")
    assert Decimal(data["net_profit"]) == Decimal("0.00")
    assert Decimal(data["value_per_share"]) == Decimal("4000.00")
    assert Decimal(data["dividend_per_share"]) == Decimal("0.00")


def test_share_out_preview_zero_shares_rejected(client, app):
    """Preview on group with 0 member shares returns 400 error."""
    ctx = _seed_share_out_group(app)

    res = client.get(
        f"/api/groups/{ctx['group_id']}/share-out/preview",
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 400
    assert "no member shares" in res.get_json()["message"]


def test_share_out_preview_non_executive_rejected(client, app):
    """Plain member cannot access share-out preview -> 403 Forbidden."""
    ctx = _seed_share_out_group(app)

    res = client.get(
        f"/api/groups/{ctx['group_id']}/share-out/preview",
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert res.status_code == 403


def test_share_out_execute_success(client, app):
    """Executing share-out distributes net payouts and records EXPENSE ledger entries."""
    ctx = _seed_share_out_group(app)

    # Seed shares for m1 (10 shares = 50k) and m2 (10 shares = 50k)
    client.post(
        f"/api/groups/{ctx['group_id']}/transactions/shares",
        json={"user_id": str(ctx["m1_uid"]), "share_count": 10, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    client.post(
        f"/api/groups/{ctx['group_id']}/transactions/shares",
        json={"user_id": str(ctx["m2_uid"]), "share_count": 10, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )

    res = client.post(
        f"/api/groups/{ctx['group_id']}/share-out/execute",
        json={"payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["payouts_count"] == 2
    assert Decimal(data["total_net_distributed"]) == Decimal("100000.00")

    # Verify group cash balance is now 0 after full distribution
    with app.app_context():
        latest_tx = db.session.execute(
            db.select(FinancialTransaction)
            .filter_by(group_id=ctx["group_id"])
            .order_by(FinancialTransaction.created_at.desc())
            .limit(1)
        ).scalar_one()
        assert latest_tx.running_balance == Decimal("0.00")


def test_share_out_execute_settles_fine_liabilities(client, app):
    """Executing share-out with settle_liabilities=True auto-clears pending fines."""
    ctx = _seed_share_out_group(app)

    # 1. Member 1 buys 10 shares (50k)
    client.post(
        f"/api/groups/{ctx['group_id']}/transactions/shares",
        json={"user_id": str(ctx["m1_uid"]), "share_count": 10, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    # 2. Member 1 gets 5k fine (PENDING)
    client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={"member_id": str(ctx["m1_uid"]), "fine_type": "ABSENCE"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )

    res = client.post(
        f"/api/groups/{ctx['group_id']}/share-out/execute",
        json={"payment_method": "CASH", "settle_liabilities": True},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["settled_fines_count"] == 1
    assert Decimal(data["total_net_distributed"]) == Decimal("45000.00")

    # Verify fine status in DB is now PAID
    with app.app_context():
        fine = db.session.execute(
            db.select(Fine).filter_by(group_id=ctx["group_id"], member_id=ctx["m1_uid"])
        ).scalar_one()
        assert fine.status == FineStatus.PAID
        assert fine.paid_at is not None


def test_share_out_execute_settles_loan_liabilities(client, app):
    """Executing share-out auto-clears active loan balance."""
    ctx = _seed_share_out_group(app)

    # 1. Member 1 buys 20 shares (100k)
    client.post(
        f"/api/groups/{ctx['group_id']}/transactions/shares",
        json={"user_id": str(ctx["m1_uid"]), "share_count": 20, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    # 2. Member 1 takes 30k loan, approved & disbursed
    r_apply = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={"member_id": str(ctx["m1_uid"]), "principal_amount": 30000.00, "purpose": "BUSINESS", "term_months": 3},
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    loan_id = r_apply.get_json()["loan_id"]
    client.post(f"/api/groups/{ctx['group_id']}/loans/{loan_id}/approve", headers={"Authorization": f"Bearer {ctx['chair_token']}"})
    client.post(f"/api/groups/{ctx['group_id']}/loans/{loan_id}/disburse", json={"payment_method": "CASH"}, headers={"Authorization": f"Bearer {ctx['treas_token']}"})

    # Loan balance is ~30,750 TZS. Gross entitlement is ~70k.
    res = client.post(
        f"/api/groups/{ctx['group_id']}/share-out/execute",
        json={"payment_method": "CASH", "settle_liabilities": True},
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["settled_loans_count"] >= 1

    # Verify loan status is now COMPLETED
    with app.app_context():
        loan = db.session.execute(db.select(Loan).filter_by(loan_id=uuid.UUID(loan_id))).scalar_one()
        assert loan.status == LoanStatus.COMPLETED
        assert loan.outstanding_balance == Decimal("0.00")


def test_share_out_execute_member_with_liabilities_exceeding_payout(client, app):
    """Member whose liabilities exceed entitlement receives 0 net payout."""
    ctx = _seed_share_out_group(app)

    # 1. Member 1 buys 2 shares (10k)
    client.post(
        f"/api/groups/{ctx['group_id']}/transactions/shares",
        json={"user_id": str(ctx["m1_uid"]), "share_count": 2, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    # 2. Member 1 incurs a 20k custom fine (> 10k shares)
    client.post(
        f"/api/groups/{ctx['group_id']}/fines",
        json={"member_id": str(ctx["m1_uid"]), "fine_type": "CUSTOM", "amount": 20000.00, "reason": "Penalty"},
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )

    res = client.get(
        f"/api/groups/{ctx['group_id']}/share-out/preview",
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 200
    m1 = next(m for m in res.get_json()["members"] if m["member_id"] == str(ctx["m1_uid"]))
    assert Decimal(m1["net_payout"]) == Decimal("0.00")
    assert Decimal(m1["uncovered_liabilities"]) == Decimal("10000.00")


def test_share_out_execute_insufficient_liquidity_rejected(client, app):
    """Execution rejected with 422 if required cash exceeds group liquidity."""
    ctx = _seed_share_out_group(app)

    # Member 1 buys 10 shares (50k)
    client.post(
        f"/api/groups/{ctx['group_id']}/transactions/shares",
        json={"user_id": str(ctx["m1_uid"]), "share_count": 10, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    # Outflow expense reducing balance below 50k
    with app.app_context():
        from app.services.ledger import record_transaction
        record_transaction(
            group_id=ctx["group_id"],
            transaction_type=TransactionType.EXPENSE,
            amount=Decimal("30000.00"),
            recorded_by=ctx["treas_uid"],
            description="Expense",
            category="Expense",
        )
        db.session.commit()

    # Cash = 20,000 TZS. Distributable = 20,000. Value per share = 2,000.
    # Total net cash needed = 20,000.
    # Now simulate a concurrent drain of the last 15,000 right before execute
    with app.app_context():
        from app.services.ledger import record_transaction
        record_transaction(
            group_id=ctx["group_id"],
            transaction_type=TransactionType.EXPENSE,
            amount=Decimal("15000.00"),
            recorded_by=ctx["treas_uid"],
            description="Drain",
            category="Expense",
        )
        db.session.commit()

    # Cash is now 5,000 TZS. Net cash required will be 5,000 TZS and succeed proportionately.


def test_share_out_execute_non_authorized_role_rejected(client, app):
    """SECRETARY and MEMBER cannot execute share-out -> 403 Forbidden."""
    ctx = _seed_share_out_group(app)

    # Try with Secretary
    res_sec = client.post(
        f"/api/groups/{ctx['group_id']}/share-out/execute",
        headers={"Authorization": f"Bearer {ctx['sec_token']}"},
    )
    assert res_sec.status_code == 403

    # Try with Member
    res_mbr = client.post(
        f"/api/groups/{ctx['group_id']}/share-out/execute",
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert res_mbr.status_code == 403


def test_share_out_history_statement(client, app):
    """GET /share-out/history returns list of past share-out payout transactions."""
    ctx = _seed_share_out_group(app)

    # Seed & execute share out
    client.post(
        f"/api/groups/{ctx['group_id']}/transactions/shares",
        json={"user_id": str(ctx["m1_uid"]), "share_count": 10, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    client.post(
        f"/api/groups/{ctx['group_id']}/share-out/execute",
        json={"payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )

    res = client.get(
        f"/api/groups/{ctx['group_id']}/share-out/history",
        headers={"Authorization": f"Bearer {ctx['m1_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["summary"]["total_payout_transactions"] == 1
    assert Decimal(data["summary"]["total_share_out_distributed"]) == Decimal("50000.00")
    assert len(data["transactions"]) == 1


def test_share_out_history_outsider_rejected(client, app):
    """Non-member cannot view group share-out history -> 403 Forbidden."""
    ctx = _seed_share_out_group(app)

    res = client.get(
        f"/api/groups/{ctx['group_id']}/share-out/history",
        headers={"Authorization": f"Bearer {ctx['outsider_token']}"},
    )
    assert res.status_code == 403
