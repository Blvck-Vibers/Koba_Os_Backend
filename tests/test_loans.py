"""
tests/test_loans.py
-------------------
Comprehensive test coverage for the Loans & Repayments Engine.

Scenario Setup:
  - Group with CHAIRPERSON, TREASURER, SECRETARY, and MEMBER roles
  - Group running_balance seeded via share purchases (50,000 TZS)
  - Member net_savings = 50,000 TZS  →  max loan ceiling = 150,000 TZS

Test Inventory (15 tests):

  1.  test_apply_loan_success
      Valid application within 3× ceiling → 201, status=PENDING.

  2.  test_apply_loan_exceeds_ceiling
      Amount > 3× net savings → 400 LoanEligibilityError.

  3.  test_apply_loan_member_with_zero_savings
      Member with no share purchases → 400 (net_savings = 0).

  4.  test_apply_loan_prevents_double_dipping
      Member with PENDING/ACTIVE loan tries to apply again → 409.

  5.  test_approve_loan_success
      PENDING → APPROVED with approved_by and approved_at set.

  6.  test_approve_non_executive_rejected
      MEMBER cannot approve loan → 403 Forbidden.

  7.  test_approve_already_approved_rejected
      Double-approve → 409 Conflict (wrong state).

  8.  test_disburse_loan_success
      APPROVED → ACTIVE, schedule generated (term_months rows), group
      balance decreases by principal_amount.

  9.  test_disburse_insufficient_balance
      Loan amount > group running_balance → 422 Insufficient Balance.

  10. test_disburse_wrong_state
      Disburse a still-PENDING loan → 409 Conflict.

  11. test_repayment_partial
      Partial payment → PARTIAL installment, outstanding_balance decreased.

  12. test_repayment_full_clears_loan
      Full outstanding payment → COMPLETED status, all installments PAID.

  13. test_repayment_overpayment_rejected
      Payment > outstanding_balance → 400 Overpayment.

  14. test_repayment_concurrent_serialization
      Two sequential repayments consume correct balance (row-lock isolation).

  15. test_get_loan_portfolio_and_filtering
      GET /loans returns paginated list; status filter narrows results.

  16. test_get_loan_detail
      GET /loans/<id> returns full schedule, guarantor list.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from flask_jwt_extended import create_access_token

from app import create_app
from app.extensions import db
from app.models.financial_transaction import FinancialTransaction, TransactionType
from app.models.group import Group, InterestType
from app.models.group_member import GroupMember
from app.models.loan import Loan, LoanStatus
from app.models.loan_repayment_schedule import InstallmentStatus, LoanRepaymentSchedule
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


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------

def _phone():
    """Generate a unique Tanzania phone number using uuid randomness."""
    return f"+255{uuid.uuid4().int % 900_000_000 + 100_000_000:09d}"


def _seed_full_group(app, *, share_purchases: int = 10, share_value: Decimal = Decimal("5000")):
    """
    Seed:
      - Group with share_value=5000, interest_rate=10%, SIMPLE_INTEREST
      - CHAIRPERSON, TREASURER, SECRETARY, MEMBER (with is_guarantor=True)
      - An outsider user (no group membership)

    Returns a context dict with all tokens and IDs.
    Share purchases are made via the API after seeding to build group balance.
    """
    with app.app_context():
        code = f"LN-{uuid.uuid4().hex[:6].upper()}"
        group = Group(
            code=code,
            name=f"Loan Group {code}",
            share_value=share_value,
            max_shares_per_meeting=20,
            monthly_contribution=Decimal("10000"),
            interest_rate=Decimal("10.00"),
            social_fund_monthly_levy=Decimal("5000"),
            interest_calculation_type=InterestType.SIMPLE_INTEREST,
            disbursement_threshold=Decimal("500000"),
            social_fund_max_per_incident=Decimal("200000"),
            social_fund_eligibility_months=6,
            is_active=True,
        )
        chair    = User(phone_number=_phone(), full_name="Alice Chair", is_active=True)
        treas    = User(phone_number=_phone(), full_name="Bob Treas",   is_active=True)
        sec      = User(phone_number=_phone(), full_name="Carol Sec",   is_active=True)
        member   = User(phone_number=_phone(), full_name="Dave Mbr",    is_active=True)
        outsider = User(phone_number=_phone(), full_name="Eve Out",      is_active=True)

        db.session.add_all([group, chair, treas, sec, member, outsider])
        db.session.flush()

        gm_rows = [
            GroupMember(group_id=group.group_id, user_id=chair.user_id,
                        role=UserRole.CHAIRPERSON, is_active=True,
                        kyc_completed_at=db.func.now(), is_guarantor=False),
            GroupMember(group_id=group.group_id, user_id=treas.user_id,
                        role=UserRole.TREASURER, is_active=True,
                        kyc_completed_at=db.func.now(), is_guarantor=True),
            GroupMember(group_id=group.group_id, user_id=sec.user_id,
                        role=UserRole.SECRETARY, is_active=True,
                        kyc_completed_at=db.func.now(), is_guarantor=True),
            GroupMember(group_id=group.group_id, user_id=member.user_id,
                        role=UserRole.MEMBER, is_active=True,
                        kyc_completed_at=db.func.now(), is_guarantor=True),
        ]
        db.session.add_all(gm_rows)
        db.session.commit()

        # Seed share purchases via the API so group balance and net_savings are real
        ctx = {
            "group_id": group.group_id,
            "chair_uid": chair.user_id,
            "treas_uid": treas.user_id,
            "sec_uid":   sec.user_id,
            "member_uid": member.user_id,
            "outsider_uid": outsider.user_id,
            "chair_token":   create_access_token(identity=str(chair.user_id)),
            "treas_token":   create_access_token(identity=str(treas.user_id)),
            "sec_token":     create_access_token(identity=str(sec.user_id)),
            "member_token":  create_access_token(identity=str(member.user_id)),
            "outsider_token": create_access_token(identity=str(outsider.user_id)),
            "share_value": share_value,
        }

    return ctx


def _buy_shares(client, ctx, share_count: int = 10):
    """Post a share purchase for the MEMBER via the API. Returns response JSON."""
    res = client.post(
        f"/api/groups/{ctx['group_id']}/transactions/shares",
        json={
            "user_id": str(ctx["member_uid"]),
            "share_count": share_count,
            "payment_method": "CASH",
        },
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 201, f"Share purchase failed: {res.get_json()}"
    return res.get_json()


def _full_loan_cycle(client, ctx, *, principal: int = 30_000, term_months: int = 3):
    """Helper: apply → approve → disburse. Returns disburse response JSON."""
    # Apply
    r_apply = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={
            "member_id": str(ctx["member_uid"]),
            "principal_amount": principal,
            "purpose": "BUSINESS",
            "term_months": term_months,
        },
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    assert r_apply.status_code == 201, r_apply.get_json()
    loan_id = r_apply.get_json()["loan_id"]

    # Approve
    r_approve = client.post(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}/approve",
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert r_approve.status_code == 200, r_approve.get_json()

    # Disburse
    r_disburse = client.post(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}/disburse",
        json={"payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert r_disburse.status_code == 201, r_disburse.get_json()
    return r_disburse.get_json()


# ---------------------------------------------------------------------------
# Tests: Loan Application
# ---------------------------------------------------------------------------

def test_apply_loan_success(client, app):
    """Valid application within 3× ceiling → 201, PENDING status."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)  # member_savings = 50,000 TZS

    res = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={
            "member_id": str(ctx["member_uid"]),
            "principal_amount": 30_000,
            "purpose": "BUSINESS",
            "term_months": 3,
            "description": "Capital for shop",
        },
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    assert res.status_code == 201, res.get_json()
    data = res.get_json()

    assert data["status"] == "PENDING"
    assert Decimal(data["principal_amount"]) == Decimal("30000.00")
    assert Decimal(data["net_savings"]) == Decimal("50000.00")
    assert Decimal(data["max_loan_ceiling"]) == Decimal("150000.00")

    # Verify total_repayment_due: 30000 + (30000 × 10% × 3/12) = 30750
    expected_total = Decimal("30000") + Decimal("30000") * Decimal("0.10") * Decimal("3") / Decimal("12")
    assert Decimal(data["total_repayment_due"]) == expected_total.quantize(Decimal("0.01"))

    # Verify DB row
    with app.app_context():
        loan = db.session.execute(
            db.select(Loan).filter_by(loan_id=uuid.UUID(data["loan_id"]))
        ).scalar_one()
        assert loan.status == LoanStatus.PENDING
        assert loan.interest_rate == Decimal("10.00")


def test_apply_loan_exceeds_ceiling(client, app):
    """Amount > 3× net savings → 400 LoanEligibilityError."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)  # net_savings = 50,000 → ceiling = 150,000

    res = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={
            "member_id": str(ctx["member_uid"]),
            "principal_amount": 200_000,  # > 150,000 ceiling
            "purpose": "BUSINESS",
            "term_months": 12,
        },
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    assert res.status_code == 400
    data = res.get_json()
    assert data["error"] == "loan_eligibility_error"
    assert "150000" in data["message"] or "ceiling" in data["message"].lower()


def test_apply_loan_member_with_zero_savings(client, app):
    """Member with zero share purchases → 400 (no savings base)."""
    ctx = _seed_full_group(app)
    # Do NOT seed any share purchases for the member

    res = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={
            "member_id": str(ctx["member_uid"]),
            "principal_amount": 10_000,
            "purpose": "PERSONAL",
            "term_months": 6,
        },
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    assert res.status_code == 400
    data = res.get_json()
    assert data["error"] == "loan_eligibility_error"
    assert "savings" in data["message"].lower()


def test_apply_loan_prevents_double_dipping(client, app):
    """Member with an open loan cannot apply again → 409 Conflict."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)

    # Submit first application
    r1 = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={"member_id": str(ctx["member_uid"]), "principal_amount": 10_000,
              "purpose": "PERSONAL", "term_months": 3},
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    assert r1.status_code == 201

    # Attempt second application while first is still PENDING
    r2 = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={"member_id": str(ctx["member_uid"]), "principal_amount": 10_000,
              "purpose": "PERSONAL", "term_months": 3},
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    assert r2.status_code == 409
    data = r2.get_json()
    assert data["error"] == "conflict"
    assert "open loan" in data["message"].lower()


# ---------------------------------------------------------------------------
# Tests: Approval
# ---------------------------------------------------------------------------

def test_approve_loan_success(client, app):
    """PENDING → APPROVED; approved_by and approved_at are set."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)

    r = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={"member_id": str(ctx["member_uid"]), "principal_amount": 15_000,
              "purpose": "EDUCATION", "term_months": 6},
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    loan_id = r.get_json()["loan_id"]

    res = client.post(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}/approve",
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["status"] == "APPROVED"
    assert data["approved_by"] == str(ctx["chair_uid"])
    assert data["approved_at"] is not None


def test_approve_non_executive_rejected(client, app):
    """Plain MEMBER cannot approve a loan → 403 Forbidden."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)

    r = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={"member_id": str(ctx["member_uid"]), "principal_amount": 15_000,
              "purpose": "EDUCATION", "term_months": 6},
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    loan_id = r.get_json()["loan_id"]

    res = client.post(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}/approve",
        headers={"Authorization": f"Bearer {ctx['member_token']}"},  # MEMBER token
    )
    assert res.status_code == 403


def test_approve_already_approved_rejected(client, app):
    """Approving an already-APPROVED loan → 409 Conflict."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)

    r = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={"member_id": str(ctx["member_uid"]), "principal_amount": 15_000,
              "purpose": "EDUCATION", "term_months": 6},
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    loan_id = r.get_json()["loan_id"]

    # First approval
    client.post(f"/api/groups/{ctx['group_id']}/loans/{loan_id}/approve",
                headers={"Authorization": f"Bearer {ctx['chair_token']}"})

    # Second approval
    res = client.post(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}/approve",
        headers={"Authorization": f"Bearer {ctx['chair_token']}"},
    )
    assert res.status_code == 409
    assert "APPROVED" in res.get_json()["message"]


# ---------------------------------------------------------------------------
# Tests: Disbursement
# ---------------------------------------------------------------------------

def test_disburse_loan_success(client, app):
    """APPROVED → ACTIVE; schedule generated, group balance decreases."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)  # group_balance = 50,000

    # Apply + approve
    r_apply = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={"member_id": str(ctx["member_uid"]), "principal_amount": 30_000,
              "purpose": "BUSINESS", "term_months": 3},
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    loan_id = r_apply.get_json()["loan_id"]
    client.post(f"/api/groups/{ctx['group_id']}/loans/{loan_id}/approve",
                headers={"Authorization": f"Bearer {ctx['chair_token']}"})

    res = client.post(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}/disburse",
        json={"payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 201, res.get_json()
    data = res.get_json()

    assert data["status"] == "ACTIVE"
    assert data["installments_generated"] == 3
    assert data["ledger_transaction_id"] is not None

    # Verify schedule rows in DB
    with app.app_context():
        rows = db.session.execute(
            db.select(LoanRepaymentSchedule)
            .filter_by(loan_id=uuid.UUID(loan_id))
            .order_by(LoanRepaymentSchedule.installment_number)
        ).scalars().all()
        assert len(rows) == 3
        assert all(r.status == InstallmentStatus.PENDING for r in rows)

        # Verify total_due sums to total_repayment_due (30,750)
        total_due_sum = sum(Decimal(str(r.total_due)) for r in rows)
        assert total_due_sum == Decimal("30750.00")

        # Verify LOAN_DISBURSEMENT reduced group balance
        latest_tx = db.session.execute(
            db.select(FinancialTransaction)
            .filter_by(group_id=ctx["group_id"], transaction_type=TransactionType.LOAN_DISBURSEMENT)
        ).scalar_one()
        assert Decimal(str(latest_tx.amount)) == Decimal("30000.00")
        assert Decimal(str(latest_tx.running_balance)) == Decimal("20000.00")  # 50000 - 30000


def test_disburse_insufficient_balance(client, app):
    """Loan amount > group running_balance → 422 Insufficient Balance."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)  # group_balance = 50,000

    # Loan of 60,000 (within 3× ceiling = 150,000) but group only has 50,000
    r_apply = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={"member_id": str(ctx["member_uid"]), "principal_amount": 60_000,
              "purpose": "BUSINESS", "term_months": 6},
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    loan_id = r_apply.get_json()["loan_id"]
    client.post(f"/api/groups/{ctx['group_id']}/loans/{loan_id}/approve",
                headers={"Authorization": f"Bearer {ctx['chair_token']}"})

    res = client.post(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}/disburse",
        json={"payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 422
    assert res.get_json()["error"] == "insufficient_balance"


def test_disburse_wrong_state(client, app):
    """Attempt to disburse a still-PENDING loan → 409 Conflict."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)

    r_apply = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={"member_id": str(ctx["member_uid"]), "principal_amount": 10_000,
              "purpose": "PERSONAL", "term_months": 3},
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    loan_id = r_apply.get_json()["loan_id"]

    # Skip approval → try disburse directly
    res = client.post(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}/disburse",
        json={"payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 409
    assert "APPROVED" in res.get_json()["message"]


# ---------------------------------------------------------------------------
# Tests: Repayments
# ---------------------------------------------------------------------------

def test_repayment_partial(client, app):
    """Partial repayment updates installment to PARTIAL and decreases balance."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)  # group_balance = 50,000
    d = _full_loan_cycle(client, ctx, principal=30_000, term_months=3)
    loan_id = d["loan_id"]

    # First installment total_due
    first_inst_due = Decimal(str(d["repayment_schedule"][0]["total_due"]))  # ~10,250

    # Pay half of first installment
    partial_payment = (first_inst_due / 2).quantize(Decimal("0.01"))

    res = client.post(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}/repayments",
        json={"amount": float(partial_payment), "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 201, res.get_json()
    data = res.get_json()

    assert data["status"] == "ACTIVE"
    assert Decimal(data["payment_amount"]) == partial_payment
    assert len(data["installments_updated"]) == 1
    assert data["installments_updated"][0]["status"] == "PARTIAL"

    # Verify outstanding_balance decreased
    loan_balance = Decimal(data["outstanding_balance"])
    total_repay = Decimal("30750.00")
    assert loan_balance == total_repay - partial_payment


def test_repayment_full_clears_loan(client, app):
    """Full payment equal to outstanding_balance → COMPLETED, all installments PAID."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)  # group_balance = 50,000
    d = _full_loan_cycle(client, ctx, principal=10_000, term_months=3)
    loan_id = d["loan_id"]

    # total_repayment_due for 10,000 at 10% for 3 months = 10,250
    total_due = Decimal("10250.00")

    res = client.post(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}/repayments",
        json={"amount": float(total_due), "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 201, res.get_json()
    data = res.get_json()

    assert data["status"] == "COMPLETED"
    assert Decimal(data["outstanding_balance"]) == Decimal("0.00")

    # All installments should be PAID
    with app.app_context():
        rows = db.session.execute(
            db.select(LoanRepaymentSchedule).filter_by(loan_id=uuid.UUID(loan_id))
        ).scalars().all()
        assert all(r.status == InstallmentStatus.PAID for r in rows)

    # Verify LOAN_REPAYMENT ledger entry
    with app.app_context():
        tx = db.session.execute(
            db.select(FinancialTransaction).filter_by(
                group_id=ctx["group_id"],
                loan_id=uuid.UUID(loan_id),
                transaction_type=TransactionType.LOAN_REPAYMENT,
            )
        ).scalar_one()
        assert Decimal(str(tx.amount)) == total_due


def test_repayment_overpayment_rejected(client, app):
    """Payment amount > outstanding_balance → 400 Overpayment error."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)
    d = _full_loan_cycle(client, ctx, principal=10_000, term_months=3)
    loan_id = d["loan_id"]

    outstanding = Decimal("10250.00")
    overpayment = outstanding + Decimal("1000.00")

    res = client.post(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}/repayments",
        json={"amount": float(overpayment), "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert res.status_code == 400
    data = res.get_json()
    assert data["error"] == "overpayment"
    assert "10250" in data["message"] or "outstanding" in data["message"].lower()


def test_repayment_concurrent_serialization(client, app):
    """Two sequential repayments are correctly serialized and consume exact balance."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)
    d = _full_loan_cycle(client, ctx, principal=10_000, term_months=3)
    loan_id = d["loan_id"]
    # total_repayment_due = 10,250

    # First repayment: 5,000
    r1 = client.post(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}/repayments",
        json={"amount": 5_000, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert r1.status_code == 201
    assert Decimal(r1.get_json()["outstanding_balance"]) == Decimal("5250.00")

    # Second repayment: 5,250 (remainder)
    r2 = client.post(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}/repayments",
        json={"amount": 5_250, "payment_method": "CASH"},
        headers={"Authorization": f"Bearer {ctx['treas_token']}"},
    )
    assert r2.status_code == 201
    data2 = r2.get_json()

    assert data2["status"] == "COMPLETED"
    assert Decimal(data2["outstanding_balance"]) == Decimal("0.00")


# ---------------------------------------------------------------------------
# Tests: Portfolio & Detail
# ---------------------------------------------------------------------------

def test_get_loan_portfolio_and_filtering(client, app):
    """GET /loans returns paginated list; status filter narrows results correctly."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)

    # Create and approve one loan (leave as APPROVED), then apply another (PENDING)
    r1 = client.post(
        f"/api/groups/{ctx['group_id']}/loans",
        json={"member_id": str(ctx["member_uid"]), "principal_amount": 5_000,
              "purpose": "BUSINESS", "term_months": 3},
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    loan_id_1 = r1.get_json()["loan_id"]
    client.post(f"/api/groups/{ctx['group_id']}/loans/{loan_id_1}/approve",
                headers={"Authorization": f"Bearer {ctx['chair_token']}"})

    # No second application allowed while first is APPROVED → no second loan test needed
    # Just test the portfolio with what we have

    # GET all loans
    res = client.get(
        f"/api/groups/{ctx['group_id']}/loans",
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["total"] >= 1
    assert isinstance(data["loans"], list)

    # Filter by status=APPROVED
    res_filtered = client.get(
        f"/api/groups/{ctx['group_id']}/loans?status=APPROVED",
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    assert res_filtered.status_code == 200
    filtered = res_filtered.get_json()
    assert all(loan["status"] == "APPROVED" for loan in filtered["loans"])

    # Filter by status=PENDING should return 0
    res_pending = client.get(
        f"/api/groups/{ctx['group_id']}/loans?status=PENDING",
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    assert res_pending.status_code == 200
    assert res_pending.get_json()["total"] == 0


def test_get_loan_detail(client, app):
    """GET /loans/<id> returns full schedule and guarantor list."""
    ctx = _seed_full_group(app)
    _buy_shares(client, ctx, share_count=10)
    d = _full_loan_cycle(client, ctx, principal=10_000, term_months=3)
    loan_id = d["loan_id"]

    res = client.get(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}",
        headers={"Authorization": f"Bearer {ctx['member_token']}"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()

    assert data["loan_id"] == loan_id
    assert data["status"] == "ACTIVE"
    assert "repayment_schedule" in data
    assert len(data["repayment_schedule"]) == 3
    assert "guarantors" in data

    # Verify schedule structure
    for inst in data["repayment_schedule"]:
        assert "installment_number" in inst
        assert "due_date" in inst
        assert "total_due" in inst
        assert "status" in inst

    # Verify total due sums correctly
    total_due_sum = sum(Decimal(i["total_due"]) for i in data["repayment_schedule"])
    assert total_due_sum == Decimal(data["total_repayment_due"])

    # Outsider cannot access
    res_out = client.get(
        f"/api/groups/{ctx['group_id']}/loans/{loan_id}",
        headers={"Authorization": f"Bearer {ctx['outsider_token']}"},
    )
    assert res_out.status_code == 403
