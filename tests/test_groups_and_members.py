"""
tests/test_groups_and_members.py
---------------------------------
Automated tests for Groups & Members Blueprint features.
"""

import pytest
import uuid
from decimal import Decimal
from app import create_app
from app.extensions import db
from app.models.user import User, UserRole
from app.models.group import Group, InterestType
from app.models.group_member import GroupMember
from app.models.financial_transaction import FinancialTransaction, TransactionType, PaymentMethod
from app.models.loan import Loan, LoanStatus, LoanPurpose
from flask_jwt_extended import create_access_token


@pytest.fixture
def app():
    test_app = create_app("development")
    with test_app.app_context():
        # Setup tables if needed (already initialized, but clean up after test)
        yield test_app
        db.session.rollback()


@pytest.fixture
def client(app):
    return app.test_client()


def test_create_group_and_lookup(client, app):
    # Create user for JWT
    phone = f"+25578{uuid.uuid4().int % 10000000:07d}"
    with app.app_context():
        user = User(
            phone_number=phone,
            full_name="Alice Chairperson",
            is_active=True,
        )
        db.session.add(user)
        db.session.commit()
        token = create_access_token(identity=str(user.user_id))

    # Try creating group with missing fields
    res = client.post(
        "/api/groups",
        json={"name": ""},
        headers={"Authorization": f"Bearer {token}"}
    )
    assert res.status_code == 400

    # Create group successfully
    res = client.post(
        "/api/groups",
        json={
            "name": "Kikundi Cha Umoja",
            "share_value": 5000,
            "monthly_contribution": 10000,
            "interest_rate": 8.5,
            "max_shares_per_meeting": 10,
        },
        headers={"Authorization": f"Bearer {token}"}
    )
    assert res.status_code == 201
    data = res.get_json()
    assert "group" in data
    group_id = data["group"]["group_id"]
    code = data["group"]["code"]
    assert code.startswith("VKB-")
    assert data["membership"]["role"] == "CHAIRPERSON"

    # Public Lookup by code
    res_lookup = client.get(f"/api/groups/lookup?code={code}")
    assert res_lookup.status_code == 200
    assert res_lookup.get_json()["name"] == "Kikundi Cha Umoja"

    # Lookup non-existent group
    res_lookup_bad = client.get("/api/groups/lookup?code=VKB-NOTFOUND")
    assert res_lookup_bad.status_code == 404


def test_group_summary_indicators(client, app):
    phone_chair = f"+25579{uuid.uuid4().int % 10000000:07d}"
    phone_member = f"+25580{uuid.uuid4().int % 10000000:07d}"
    code = f"VKB-{uuid.uuid4().hex[:6].upper()}"

    with app.app_context():
        # Setup Group
        group = Group(
            name="Summary Test Group",
            code=code,
            share_value=Decimal("5000.00"),
            monthly_contribution=Decimal("10000.00"),
            interest_rate=Decimal("10.00"),
        )
        chair = User(phone_number=phone_chair, full_name="Group Chair", is_active=True)
        member = User(phone_number=phone_member, full_name="Group Member", is_active=True)
        db.session.add_all([group, chair, member])
        db.session.commit()

        # Add memberships
        m_chair = GroupMember(group_id=group.group_id, user_id=chair.user_id, role=UserRole.CHAIRPERSON)
        m_member = GroupMember(group_id=group.group_id, user_id=member.user_id, role=UserRole.MEMBER)
        db.session.add_all([m_chair, m_member])
        db.session.commit()

        # Add financial transactions to establish a Cash Balance of 150,000 TZS
        # (30 shares purchased total)
        tx1 = FinancialTransaction(
            group_id=group.group_id,
            user_id=member.user_id,
            amount=Decimal("150000.00"),
            transaction_type=TransactionType.SHARE_PURCHASE,
            payment_method=PaymentMethod.CASH,
            running_balance=Decimal("150000.00"),
        )
        db.session.add(tx1)
        db.session.commit()

        # Add an active loan and an overdue loan
        # Active Loan: 100,000 principal, 50,000 outstanding balance
        loan_active = Loan(
            group_id=group.group_id,
            member_id=member.user_id,
            principal_amount=Decimal("100000.00"),
            interest_rate=Decimal("10.00"),
            total_repayment_due=Decimal("110000.00"),
            amount_paid=Decimal("60000.00"),
            outstanding_balance=Decimal("50000.00"),
            status=LoanStatus.ACTIVE,
            purpose=LoanPurpose.BUSINESS,
            term_months=3,
            requested_at=db.func.now(),
        )
        # Overdue Loan: 50,000 principal, 30,000 outstanding balance
        loan_overdue = Loan(
            group_id=group.group_id,
            member_id=member.user_id,
            principal_amount=Decimal("50000.00"),
            interest_rate=Decimal("10.00"),
            total_repayment_due=Decimal("55000.00"),
            amount_paid=Decimal("25000.00"),
            outstanding_balance=Decimal("30000.00"),
            status=LoanStatus.OVERDUE,
            purpose=LoanPurpose.EMERGENCY,
            term_months=2,
            requested_at=db.func.now(),
        )
        db.session.add_all([loan_active, loan_overdue])
        db.session.commit()

        token_member = create_access_token(identity=str(member.user_id))
        group_id_str = str(group.group_id)

    # Fetch summary
    res = client.get(
        f"/api/groups/{group_id_str}/summary",
        headers={"Authorization": f"Bearer {token_member}"}
    )
    assert res.status_code == 200
    data = res.get_json()

    # Cash Balance = 150,000.00
    # Active Loans = 50,000.00 (active) + 30,000.00 (overdue) = 80,000.00
    # Total Pool = Cash Balance + Active Loans = 230,000.00
    # NPL Ratio = (30,000.00 / 80,000.00) * 100 = 37.50%
    assert float(data["cash_balance"]) == 150000.00
    assert float(data["active_loans"]) == 80000.00
    assert float(data["total_pool_capital_value"]) == 230000.00
    assert float(data["npl_ratio"]) == 37.50


def test_onboard_member_and_roster(client, app):
    phone_chair = f"+25581{uuid.uuid4().int % 10000000:07d}"
    phone_sec = f"+25582{uuid.uuid4().int % 10000000:07d}"
    code = f"VKB-{uuid.uuid4().hex[:6].upper()}"

    with app.app_context():
        group = Group(
            name="Onboarding Test Group",
            code=code,
            share_value=Decimal("5000.00"),
            monthly_contribution=Decimal("10000.00"),
            interest_rate=Decimal("10.00"),
        )
        chair = User(phone_number=phone_chair, full_name="Group Chair", is_active=True)
        secretary = User(phone_number=phone_sec, full_name="Group Secretary", is_active=True)
        db.session.add_all([group, chair, secretary])
        db.session.commit()

        # Memberships
        m_chair = GroupMember(group_id=group.group_id, user_id=chair.user_id, role=UserRole.CHAIRPERSON)
        m_sec = GroupMember(group_id=group.group_id, user_id=secretary.user_id, role=UserRole.SECRETARY)
        db.session.add_all([m_chair, m_sec])
        db.session.commit()

        token_sec = create_access_token(identity=str(secretary.user_id))
        group_id_str = str(group.group_id)

    # 1. Onboard member with invalid NIDA ID
    res = client.post(
        f"/api/groups/{group_id_str}/members",
        json={
            "phone_number": "+255711111111",
            "full_name": "Invalid Nida",
            "nida_id": "123" # too short
        },
        headers={"Authorization": f"Bearer {token_sec}"}
    )
    assert res.status_code == 400

    # 2. Onboard member successfully
    member_phone = f"+25583{uuid.uuid4().int % 10000000:07d}"
    member_nida = f"{uuid.uuid4().int % 10**20:020d}"
    res = client.post(
        f"/api/groups/{group_id_str}/members",
        json={
            "phone_number": member_phone,
            "full_name": "Juma Omari",
            "nida_id": member_nida,
        },
        headers={"Authorization": f"Bearer {token_sec}"}
    )
    assert res.status_code == 201
    data = res.get_json()
    new_user_id = data["user"]["user_id"]
    assert data["membership"]["role"] == "MEMBER"

    # 3. Check Paginated roster
    res_roster = client.get(
        f"/api/groups/{group_id_str}/members?page=1&per_page=5",
        headers={"Authorization": f"Bearer {token_sec}"}
    )
    assert res_roster.status_code == 200
    roster_data = res_roster.get_json()
    assert roster_data["total"] >= 3  # Chair, Secretary, Juma

    # 4. View detailed profile
    res_profile = client.get(
        f"/api/groups/{group_id_str}/members/{new_user_id}",
        headers={"Authorization": f"Bearer {token_sec}"}
    )
    assert res_profile.status_code == 200
    assert res_profile.get_json()["full_name"] == "Juma Omari"


def test_member_updates_and_single_admin_constraint(client, app):
    phone_chair = f"+25584{uuid.uuid4().int % 10000000:07d}"
    phone_sec = f"+25585{uuid.uuid4().int % 10000000:07d}"
    phone_member = f"+25586{uuid.uuid4().int % 10000000:07d}"
    code = f"VKB-{uuid.uuid4().hex[:6].upper()}"

    with app.app_context():
        group = Group(
            name="Updates Test Group",
            code=code,
            share_value=Decimal("5000.00"),
            monthly_contribution=Decimal("10000.00"),
            interest_rate=Decimal("10.00"),
        )
        chair = User(phone_number=phone_chair, full_name="Group Chair", is_active=True)
        secretary = User(phone_number=phone_sec, full_name="Group Secretary", is_active=True)
        member = User(phone_number=phone_member, full_name="Regular Member", is_active=True)
        db.session.add_all([group, chair, secretary, member])
        db.session.commit()

        # Memberships
        m_chair = GroupMember(group_id=group.group_id, user_id=chair.user_id, role=UserRole.CHAIRPERSON)
        m_sec = GroupMember(group_id=group.group_id, user_id=secretary.user_id, role=UserRole.SECRETARY)
        m_member = GroupMember(group_id=group.group_id, user_id=member.user_id, role=UserRole.MEMBER)
        db.session.add_all([m_chair, m_sec, m_member])
        db.session.commit()

        token_chair = create_access_token(identity=str(chair.user_id))
        group_id_str = str(group.group_id)
        member_id_str = str(member.user_id)

    # 1. Chairperson updates member's role to another SECRETARY -> Must fail (already exists)
    res = client.patch(
        f"/api/groups/{group_id_str}/members/{member_id_str}",
        json={"role": "SECRETARY"},
        headers={"Authorization": f"Bearer {token_chair}"}
    )
    assert res.status_code == 400
    assert "already exists" in res.get_json()["message"]

    # 2. Chairperson updates member's role to TREASURER -> Must succeed (none exists yet)
    res = client.patch(
        f"/api/groups/{group_id_str}/members/{member_id_str}",
        json={"role": "TREASURER"},
        headers={"Authorization": f"Bearer {token_chair}"}
    )
    assert res.status_code == 200
    assert res.get_json()["membership"]["role"] == "TREASURER"
