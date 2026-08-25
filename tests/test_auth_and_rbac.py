"""
tests/test_auth_and_rbac.py
---------------------------
Verification tests for:
  - Auth Blueprint: login, verify-otp, refresh, /me
  - RBAC Decorators: @require_role, @require_group_access
  - WriteGuard: immutability on protected tables (DELETE blocking, immutable column UPDATE blocking)
"""

import pytest
import uuid
from decimal import Decimal
from app import create_app
from app.extensions import db
from app.models.user import User, UserRole
from app.models.group import Group, InterestType
from app.models.group_member import GroupMember
from app.models.meeting import Meeting, MeetingStatus, MeetingType
from app.models.financial_transaction import FinancialTransaction, TransactionType, PaymentMethod
from app.utils.write_guard import OperationNotPermittedError
from app.blueprints.auth import _hash_password


@pytest.fixture
def app():
    test_app = create_app("development")
    with test_app.app_context():
        yield test_app
        db.session.rollback()


@pytest.fixture
def client(app):
    return app.test_client()


def test_health_check(client):
    res = client.get("/api/health")
    assert res.status_code == 200
    data = res.get_json()
    assert data["status"] == "ok"
    assert data["service"] == "koba-os"


def test_auth_login_and_me(client, app):
    phone = f"+25571{uuid.uuid4().int % 100000000:08d}"
    with app.app_context():
        user = User(
            phone_number=phone,
            full_name="Juma Rashid",
            password_hash=_hash_password("Secret123!"),
            is_active=True,
        )
        db.session.add(user)
        db.session.commit()
        user_id = str(user.user_id)

    # Bad credentials
    res = client.post("/api/auth/login", json={
        "phone_number": phone,
        "password": "WrongPassword"
    })
    assert res.status_code == 401

    # Good credentials
    res = client.post("/api/auth/login", json={
        "phone_number": phone,
        "password": "Secret123!"
    })
    assert res.status_code == 200
    data = res.get_json()
    assert "access_token" in data
    assert "refresh_token" in data
    assert data["user"]["phone_number"] == phone
    access_token = data["access_token"]
    refresh_token = data["refresh_token"]

    # Test /api/auth/me
    res_me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {access_token}"})
    assert res_me.status_code == 200
    assert res_me.get_json()["user_id"] == user_id

    # Test /api/auth/refresh
    res_refresh = client.post("/api/auth/refresh", headers={"Authorization": f"Bearer {refresh_token}"})
    assert res_refresh.status_code == 200
    assert "access_token" in res_refresh.get_json()


def test_otp_flow(client, app):
    phone = f"+25572{uuid.uuid4().int % 100000000:08d}"
    with app.app_context():
        user = User(
            phone_number=phone,
            full_name="Fatma Ali",
            is_active=True,
        )
        db.session.add(user)
        db.session.commit()

    # Request OTP
    res = client.post("/api/auth/request-otp", json={"phone_number": phone})
    assert res.status_code == 200

    # Retrieve generated OTP from DB for testing
    with app.app_context():
        u = db.session.execute(db.select(User).filter_by(phone_number=phone)).scalar_one()
        otp = u.otp_secret
        assert otp is not None

    # Verify OTP
    res_v = client.post("/api/auth/verify-otp", json={
        "phone_number": phone,
        "otp_code": otp
    })
    assert res_v.status_code == 200
    tokens = res_v.get_json()
    assert "access_token" in tokens


def test_write_guard_blocks_delete(app):
    code = f"UMJ-{uuid.uuid4().hex[:6].upper()}"
    phone = f"+25573{uuid.uuid4().int % 100000000:08d}"
    with app.app_context():
        group = Group(
            name="Umoja Group",
            code=code,
            share_value=Decimal("5000.00"),
            monthly_contribution=Decimal("10000.00"),
            interest_rate=Decimal("10.00"),
        )
        user = User(
            phone_number=phone,
            full_name="Baraka John",
            is_active=True,
        )
        db.session.add_all([group, user])
        db.session.commit()

        tx = FinancialTransaction(
            group_id=group.group_id,
            user_id=user.user_id,
            amount=Decimal("50000.00"),
            transaction_type=TransactionType.SHARE_PURCHASE,
            payment_method=PaymentMethod.CASH,
            running_balance=Decimal("50000.00"),
        )
        db.session.add(tx)
        db.session.commit()

        # Attempt DELETE -> must raise OperationNotPermittedError
        db.session.delete(tx)
        with pytest.raises(OperationNotPermittedError, match="DELETE is not permitted"):
            db.session.flush()
        db.session.rollback()


def test_write_guard_blocks_immutable_column_update(app):
    code = f"IMM-{uuid.uuid4().hex[:6].upper()}"
    phone = f"+25574{uuid.uuid4().int % 100000000:08d}"
    with app.app_context():
        group = Group(
            name="Immutability Group",
            code=code,
            share_value=Decimal("5000.00"),
            monthly_contribution=Decimal("10000.00"),
            interest_rate=Decimal("10.00"),
        )
        user = User(
            phone_number=phone,
            full_name="Salma Said",
            is_active=True,
        )
        db.session.add_all([group, user])
        db.session.commit()

        tx = FinancialTransaction(
            group_id=group.group_id,
            user_id=user.user_id,
            amount=Decimal("20000.00"),
            transaction_type=TransactionType.SHARE_PURCHASE,
            payment_method=PaymentMethod.CASH,
            running_balance=Decimal("20000.00"),
        )
        db.session.add(tx)
        db.session.commit()

        # Attempt to mutate amount on append-only financial transaction
        tx.amount = Decimal("30000.00")
        with pytest.raises(OperationNotPermittedError, match="UPDATE is not permitted"):
            db.session.flush()
        db.session.rollback()


def test_rbac_require_role(client, app):
    from flask import Blueprint, jsonify
    from app.utils.rbac import require_role, require_group_access
    from flask_jwt_extended import create_access_token

    bp_name = f"test_rbac_{uuid.uuid4().hex[:6]}"
    test_bp = Blueprint(bp_name, __name__, url_prefix=f"/api/{bp_name}")

    @test_bp.get("/groups/<group_id>/chairperson-only")
    @require_role("CHAIRPERSON")
    def chair_route(group_id):
        return jsonify({"message": "Chairperson access granted"}), 200

    @test_bp.get("/groups/<group_id>/member-only")
    @require_group_access
    def member_route(group_id):
        return jsonify({"message": "Member access granted"}), 200

    app.register_blueprint(test_bp)

    code = f"RBC-{uuid.uuid4().hex[:6].upper()}"
    phone_chair = f"+25575{uuid.uuid4().int % 100000000:08d}"
    phone_member = f"+25576{uuid.uuid4().int % 100000000:08d}"
    phone_outsider = f"+25577{uuid.uuid4().int % 100000000:08d}"

    with app.app_context():
        group = Group(
            name="RBAC Test Group",
            code=code,
            share_value=Decimal("5000.00"),
            monthly_contribution=Decimal("10000.00"),
            interest_rate=Decimal("10.00"),
        )
        chair = User(phone_number=phone_chair, full_name="Chair Person", is_active=True)
        member = User(phone_number=phone_member, full_name="Regular Member", is_active=True)
        outsider = User(phone_number=phone_outsider, full_name="Outsider", is_active=True)
        db.session.add_all([group, chair, member, outsider])
        db.session.commit()

        gm_chair = GroupMember(group_id=group.group_id, user_id=chair.user_id, role=UserRole.CHAIRPERSON)
        gm_member = GroupMember(group_id=group.group_id, user_id=member.user_id, role=UserRole.MEMBER)
        db.session.add_all([gm_chair, gm_member])
        db.session.commit()

        chair_token = create_access_token(identity=str(chair.user_id))
        member_token = create_access_token(identity=str(member.user_id))
        outsider_token = create_access_token(identity=str(outsider.user_id))
        group_id_str = str(group.group_id)

    # 1. Chairperson accesses chairperson-only route -> 200
    res = client.get(
        f"/api/{bp_name}/groups/{group_id_str}/chairperson-only",
        headers={"Authorization": f"Bearer {chair_token}"},
    )
    assert res.status_code == 200

    # 2. Member accesses chairperson-only route -> 403 Forbidden
    res = client.get(
        f"/api/{bp_name}/groups/{group_id_str}/chairperson-only",
        headers={"Authorization": f"Bearer {member_token}"},
    )
    assert res.status_code == 403

    # 3. Outsider accesses member-only route -> 403 Forbidden
    res = client.get(
        f"/api/{bp_name}/groups/{group_id_str}/member-only",
        headers={"Authorization": f"Bearer {outsider_token}"},
    )
    assert res.status_code == 403

    # 4. Member accesses member-only route -> 200 OK
    res = client.get(
        f"/api/{bp_name}/groups/{group_id_str}/member-only",
        headers={"Authorization": f"Bearer {member_token}"},
    )
    assert res.status_code == 200

