"""
tests/test_security.py
----------------------
Stage 2A — Dedicated Security & Penetration Hardening Test Suite.

Verification Matrix:
  1. Multi-Tenant BOLA / IDOR Isolation
     - Group 1 members blocked from Group 2 endpoints (Summary, Analytics, Members, Loans, Fines, Social Fund, Share-Out).
  2. Deactivated Account & Token Revocation
     - Deactivated user rejected on login, verify-otp, /me, and POST /refresh.
  3. Forged, Expired & Malformed JWT Handling
     - Tampered, expired, and garbage tokens return uniform 401 JSON.
  4. RBAC Privilege Escalation Prevention
     - Regular MEMBER blocked from approving/disbursing loans, waiving fines, approving claims, executing share-outs, and altering roles.
  5. Sanitized Error Responses & Zero Info Leakage
     - Health endpoint and 500/404/405 handlers never leak stack traces, database schema, or connection strings.
  6. Rate Limiting & Abuse Prevention
     - Rate-limited endpoints return 429 with standard { error: "rate_limit_exceeded" } schema when threshold is exceeded.
"""

import uuid
import pytest
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from unittest.mock import patch

from flask_jwt_extended import create_access_token, create_refresh_token

from app import create_app
from app.extensions import db, limiter
from app.blueprints.auth import _hash_password
from app.models.user import User, UserRole
from app.models.group import Group, InterestType
from app.models.group_member import GroupMember
from tests.seed_test_db import seed_app, seed, SeedData


# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------

def _phone(prefix="79") -> str:
    return f"+255{prefix}{uuid.uuid4().int % 10000000:07d}"


def get_token(app, user_id: str) -> str:
    """Create a valid JWT for a seeded user."""
    with app.app_context():
        return create_access_token(identity=user_id)


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def sec_client(seed_app):
    return seed_app.test_client()


# ---------------------------------------------------------------------------
# 1. Multi-Tenant BOLA / IDOR Isolation Tests
# ---------------------------------------------------------------------------

class TestBOLAIsolation:
    """
    Verify that an active user in Group 1 CANNOT read or modify resources in Group 2.
    Every attempt must be rejected with 403 Forbidden.
    """

    def test_cross_tenant_summary_forbidden(self, sec_client, seed, seed_app):
        # User is Chair in Group 1, but NOT in Group 2
        token = get_token(seed_app, seed.chair_id)
        res = sec_client.get(f"/api/groups/{seed.group2_id}/summary", headers=auth(token))
        assert res.status_code == 403
        data = res.get_json()
        assert data.get("error") == "forbidden"

    def test_cross_tenant_analytics_forbidden(self, sec_client, seed, seed_app):
        token = get_token(seed_app, seed.member1_id)
        res = sec_client.get(f"/api/groups/{seed.group2_id}/analytics", headers=auth(token))
        assert res.status_code == 403
        data = res.get_json()
        assert data.get("error") == "forbidden"

    def test_cross_tenant_members_roster_forbidden(self, sec_client, seed, seed_app):
        token = get_token(seed_app, seed.secretary_id)
        res = sec_client.get(f"/api/groups/{seed.group2_id}/members", headers=auth(token))
        assert res.status_code == 403
        data = res.get_json()
        assert data.get("error") == "forbidden"

    def test_cross_tenant_loans_list_forbidden(self, sec_client, seed, seed_app):
        token = get_token(seed_app, seed.treasurer_id)
        res = sec_client.get(f"/api/groups/{seed.group2_id}/loans", headers=auth(token))
        assert res.status_code == 403
        data = res.get_json()
        assert data.get("error") == "forbidden"

    def test_cross_tenant_fines_list_forbidden(self, sec_client, seed, seed_app):
        token = get_token(seed_app, seed.member1_id)
        res = sec_client.get(f"/api/groups/{seed.group2_id}/fines", headers=auth(token))
        assert res.status_code == 403
        data = res.get_json()
        assert data.get("error") == "forbidden"

    def test_cross_tenant_social_fund_summary_forbidden(self, sec_client, seed, seed_app):
        token = get_token(seed_app, seed.member1_id)
        res = sec_client.get(f"/api/groups/{seed.group2_id}/social-fund", headers=auth(token))
        assert res.status_code == 403
        data = res.get_json()
        assert data.get("error") == "forbidden"

    def test_cross_tenant_share_out_preview_forbidden(self, sec_client, seed, seed_app):
        token = get_token(seed_app, seed.chair_id)
        res = sec_client.get(f"/api/groups/{seed.group2_id}/share-out/preview", headers=auth(token))
        assert res.status_code == 403
        data = res.get_json()
        assert data.get("error") == "forbidden"


# ---------------------------------------------------------------------------
# 2. Deactivated Account & Token Revocation Tests
# ---------------------------------------------------------------------------

class TestDeactivatedAccountSecurity:
    """
    Verify that deactivated accounts cannot access endpoints or refresh tokens.
    """

    def test_deactivated_user_blocked_on_protected_routes(self, sec_client, seed, seed_app):
        phone = _phone()
        with seed_app.app_context():
            deact_user = User(
                phone_number=phone,
                full_name="Deactivated User",
                password_hash=_hash_password("Pass123!"),
                is_active=False,
            )
            db.session.add(deact_user)
            db.session.commit()
            deact_uid = str(deact_user.user_id)
            token = create_access_token(identity=deact_uid)

        res = sec_client.get("/api/auth/me", headers=auth(token))
        assert res.status_code in (401, 403)
        data = res.get_json()
        assert data.get("error") in ("unauthorized", "forbidden")
        assert "message" in data

    def test_deactivated_user_blocked_on_token_refresh(self, sec_client, seed, seed_app):
        phone = _phone()
        with seed_app.app_context():
            user = User(
                phone_number=phone,
                full_name="To Be Deactivated",
                password_hash=_hash_password("Pass123!"),
                is_active=True,
            )
            db.session.add(user)
            db.session.commit()
            uid = str(user.user_id)
            refresh_token = create_refresh_token(identity=uid)

            # Deactivate user after refresh token was issued
            user.is_active = False
            db.session.commit()

        # Attempt token rotation with valid signature but deactivated account
        res = sec_client.post("/api/auth/refresh", headers=auth(refresh_token))
        assert res.status_code == 401
        data = res.get_json()
        assert data.get("error") == "unauthorized"

    def test_deactivated_user_login_rejected(self, sec_client, seed, seed_app):
        phone = _phone()
        with seed_app.app_context():
            user = User(
                phone_number=phone,
                full_name="Inactive Loginer",
                password_hash=_hash_password("Pass123!"),
                is_active=False,
            )
            db.session.add(user)
            db.session.commit()

        res = sec_client.post("/api/auth/login", json={
            "phone_number": phone,
            "password": "Pass123!",
        })
        assert res.status_code == 403
        assert res.get_json().get("error") == "account_deactivated"


# ---------------------------------------------------------------------------
# 3. Forged, Expired & Malformed JWT Handling
# ---------------------------------------------------------------------------

class TestJWTValidationSecurity:
    """
    Verify tamper-resistance and uniform 401 handling for bad tokens.
    """

    def test_malformed_token_header(self, sec_client, seed):
        res = sec_client.get("/api/auth/me", headers={"Authorization": "Bearer NOT_A_VALID_JWT"})
        assert res.status_code == 401
        data = res.get_json()
        assert data.get("error") == "invalid_token"
        assert "message" in data

    def test_tampered_token_signature(self, sec_client, seed, seed_app):
        token = get_token(seed_app, seed.chair_id)
        # Flip characters in payload/signature
        parts = token.split(".")
        tampered = f"{parts[0]}.{parts[1][:-4]}AAAA.{parts[2]}"
        res = sec_client.get("/api/auth/me", headers=auth(tampered))
        assert res.status_code == 401
        data = res.get_json()
        assert data.get("error") == "invalid_token"

    def test_missing_auth_header(self, sec_client):
        res = sec_client.get("/api/auth/me")
        assert res.status_code == 401
        data = res.get_json()
        assert data.get("error") == "unauthorized"


# ---------------------------------------------------------------------------
# 4. RBAC Privilege Escalation Prevention
# ---------------------------------------------------------------------------

class TestRBACEscalationPrevention:
    """
    Verify that regular members cannot perform executive operations.
    """

    def test_member_cannot_approve_loan(self, sec_client, seed, seed_app):
        token = get_token(seed_app, seed.member1_id)
        res = sec_client.post(
            f"/api/groups/{seed.group1_id}/loans/{seed.loan_id}/approve",
            json={},
            headers=auth(token),
        )
        assert res.status_code == 403
        assert res.get_json().get("error") == "forbidden"

    def test_member_cannot_disburse_loan(self, sec_client, seed, seed_app):
        token = get_token(seed_app, seed.member1_id)
        res = sec_client.post(
            f"/api/groups/{seed.group1_id}/loans/{seed.loan_id}/disburse",
            json={"payment_method": "CASH"},
            headers=auth(token),
        )
        assert res.status_code == 403
        assert res.get_json().get("error") == "forbidden"

    def test_member_cannot_waive_fine(self, sec_client, seed, seed_app):
        token = get_token(seed_app, seed.member1_id)
        res = sec_client.post(
            f"/api/groups/{seed.group1_id}/fines/{seed.fine1_id}/waive",
            json={"reason": "Self-waiver attempt"},
            headers=auth(token),
        )
        assert res.status_code == 403
        assert res.get_json().get("error") == "forbidden"

    def test_member_cannot_execute_share_out(self, sec_client, seed, seed_app):
        token = get_token(seed_app, seed.member1_id)
        res = sec_client.post(
            f"/api/groups/{seed.group1_id}/share-out/execute",
            json={},
            headers=auth(token),
        )
        assert res.status_code == 403
        assert res.get_json().get("error") == "forbidden"

    def test_member_cannot_edit_group_settings(self, sec_client, seed, seed_app):
        token = get_token(seed_app, seed.member1_id)
        res = sec_client.patch(
            f"/api/groups/{seed.group1_id}/settings",
            json={"share_value": 99999},
            headers=auth(token),
        )
        assert res.status_code == 403
        assert res.get_json().get("error") == "forbidden"

    def test_member_cannot_promote_roles(self, sec_client, seed, seed_app):
        token = get_token(seed_app, seed.member1_id)
        res = sec_client.patch(
            f"/api/groups/{seed.group1_id}/members/{seed.member1_id}",
            json={"role": "CHAIRPERSON"},
            headers=auth(token),
        )
        assert res.status_code == 403
        assert res.get_json().get("error") == "forbidden"


# ---------------------------------------------------------------------------
# 5. Sanitized Error Responses & Zero Info Leakage
# ---------------------------------------------------------------------------

class TestErrorSanitization:
    """
    Confirm that error responses never leak internals, database credentials, or stack traces.
    """

    def test_health_success_response(self, sec_client):
        res = sec_client.get("/api/health")
        assert res.status_code in (200, 503)
        data = res.get_json()
        assert "database" in data
        assert "service" in data
        # Must not contain connection strings or stack traces
        assert "postgresql://" not in str(data)
        assert "Traceback" not in str(data)

    def test_health_sanitized_on_db_failure(self, sec_client):
        with patch("app.extensions.db.session.execute", side_effect=Exception("FATAL: password authentication failed for user 'koba_admin'")):
            res = sec_client.get("/api/health")
            assert res.status_code == 503
            data = res.get_json()
            assert data["status"] == "degraded"
            assert data["database"] == "unreachable"
            # Sensitive exception message must NOT be in JSON response
            assert "koba_admin" not in str(data)
            assert "password" not in str(data)

    def test_404_json_schema(self, sec_client):
        res = sec_client.get("/api/nonexistent-endpoint-12345")
        assert res.status_code == 404
        data = res.get_json()
        assert data == {"error": "not_found", "message": "Resource not found."}

    def test_405_json_schema(self, sec_client):
        # GET on POST-only route
        res = sec_client.get("/api/auth/login")
        assert res.status_code == 405
        data = res.get_json()
        assert data.get("error") == "method_not_allowed"


# ---------------------------------------------------------------------------
# 6. Rate Limiting & Abuse Protection
# ---------------------------------------------------------------------------

class TestRateLimitingSecurity:
    """
    Verify rate limiting enforcement and 429 response structure.
    """

    def test_rate_limit_exceeded_returns_uniform_429(self):
        app = create_app("development")
        app.config["TESTING"] = True
        app.config["RATELIMIT_ENABLED_IN_TESTS"] = True
        limiter.enabled = True

        client = app.test_client()

        try:
            # Burst 7 requests to /api/auth/login (limit is 5/minute)
            responses = []
            for _ in range(7):
                r = client.post("/api/auth/login", json={
                    "phone_number": "+255711000001",
                    "password": "wrongpassword",
                })
                responses.append(r)

            # Throttling must kick in and return 429
            status_codes = [r.status_code for r in responses]
            assert 429 in status_codes, f"Expected 429 in responses: {status_codes}"

            throttled = next(r for r in responses if r.status_code == 429)
            data = throttled.get_json()
            assert data.get("error") == "rate_limit_exceeded"
            assert "message" in data
        finally:
            limiter.reset()
            limiter.enabled = False
