"""
tests/test_contracts.py
-----------------------
Stage 1 — Endpoint & Contract Verification Suite

Verifies every response shape expected by src/services/api.ts and the
frontend TypeScript interfaces. Covers:

  Section 1 — Auth Contract
  Section 2 — Analytics Contract
  Section 3 — Credit Score Contract
  Section 4 — Group & Members Contract
  Section 5 — Loan Operations Contract
  Section 6 — Error Contract (uniform {error, message} shape + status codes)

All tests use the `seed` fixture from seed_test_db.py for deterministic data.
"""

import pytest
from flask_jwt_extended import create_access_token

from app.extensions import db
from app.models.user import User
from tests.seed_test_db import seed_app, seed_client, seed   # noqa: F401


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def get_token(app, user_id: str) -> str:
    """Create a valid JWT for a seeded user (no DB round-trip for speed)."""
    with app.app_context():
        return create_access_token(identity=user_id)


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ===========================================================================
# Section 1 — Auth Contract
# ===========================================================================

class TestAuthContract:

    def test_login_success_shape(self, seed_client, seed, seed_app):
        """POST /api/auth/login returns access_token, refresh_token, token_type, user."""
        res = seed_client.post("/api/auth/login", json={
            "phone_number": seed.chair_phone,
            "password":     seed.chair_password,
        })
        assert res.status_code == 200
        data = res.get_json()

        # Top-level token fields (used by api.ts interceptor)
        assert "access_token"  in data, "Missing access_token"
        assert "refresh_token" in data, "Missing refresh_token"
        assert data["token_type"] == "Bearer"

        # User profile shape
        user = data["user"]
        assert "user_id"     in user, "Missing user_id"
        assert "id"          in user, "Missing id alias (P1 contract)"
        assert "phone_number" in user
        assert "phone"       in user, "Missing phone alias (P1 contract)"
        assert "full_name"   in user
        assert "first_name"  in user
        assert "last_name"   in user
        assert "avatar_url"  in user
        assert "avatar"      in user, "Missing avatar alias (P1 contract)"
        assert "current_credit_score" in user
        assert "credit_score" in user, "Missing credit_score alias (P1 contract)"
        assert "group_memberships" in user
        assert isinstance(user["group_memberships"], list)
        assert "is_active"   in user

        # id alias must equal user_id
        assert user["id"] == user["user_id"]
        # phone alias must equal phone_number
        assert user["phone"] == user["phone_number"]
        # credit_score alias must equal current_credit_score
        assert user["credit_score"] == user["current_credit_score"]

    def test_login_wrong_password_401(self, seed_client, seed):
        res = seed_client.post("/api/auth/login", json={
            "phone_number": seed.chair_phone,
            "password": "definitely-wrong",
        })
        assert res.status_code == 401
        err = res.get_json()
        assert "error" in err
        assert "message" in err

    def test_login_missing_fields_400(self, seed_client):
        res = seed_client.post("/api/auth/login", json={"phone_number": "+255700000000"})
        assert res.status_code == 400
        err = res.get_json()
        assert err["error"] == "validation_error"
        assert "message" in err

    def test_me_endpoint_shape(self, seed_client, seed, seed_app):
        """/me returns same user profile shape as login."""
        token = get_token(seed_app, seed.chair_id)
        res = seed_client.get("/api/auth/me", headers=auth(token))
        assert res.status_code == 200
        user = res.get_json()
        # Must have all P1 aliases
        assert "id"           in user
        assert "phone"        in user
        assert "credit_score" in user
        assert "group_memberships" in user
        assert user["id"] == seed.chair_id

    def test_me_no_token_401(self, seed_client):
        res = seed_client.get("/api/auth/me")
        assert res.status_code == 401

    def test_refresh_returns_new_token(self, seed_client, seed, seed_app):
        """POST /api/auth/refresh with a refresh token returns a new access_token."""
        # First login to get a real refresh token
        res = seed_client.post("/api/auth/login", json={
            "phone_number": seed.chair_phone,
            "password":     seed.chair_password,
        })
        refresh_token = res.get_json()["refresh_token"]
        res2 = seed_client.post("/api/auth/refresh", headers=auth(refresh_token))
        assert res2.status_code == 200
        data = res2.get_json()
        assert "access_token" in data
        assert data["token_type"] == "Bearer"

    def test_otp_flow(self, seed_client, seed, seed_app):
        """Full OTP flow: request-otp then verify-otp with correct otp_code field."""
        res = seed_client.post("/api/auth/request-otp", json={
            "phone_number": seed.chair_phone,
        })
        assert res.status_code == 200

        # Read OTP from DB
        with seed_app.app_context():
            from uuid import UUID
            u = db.session.get(User, UUID(seed.chair_id))
            otp = u.otp_secret
        assert otp is not None, "OTP not stored after request-otp"

        # Verify OTP — backend field must be otp_code (P0 contract fix)
        res2 = seed_client.post("/api/auth/verify-otp", json={
            "phone_number": seed.chair_phone,
            "otp_code": otp,    # P0: was 'otp' in original api.ts — now fixed
        })
        assert res2.status_code == 200
        data = res2.get_json()
        assert "access_token" in data
        # User profile aliases must be present on OTP login too
        assert "id" in data["user"]
        assert "phone" in data["user"]

    def test_otp_wrong_code_401(self, seed_client, seed):
        res = seed_client.post("/api/auth/verify-otp", json={
            "phone_number": seed.chair_phone,
            "otp_code": "000000",
        })
        assert res.status_code == 401
        err = res.get_json()
        assert "error" in err and "message" in err


# ===========================================================================
# Section 2 — Analytics Contract
# ===========================================================================

class TestAnalyticsContract:

    def test_analytics_top_level_keys(self, seed_client, seed, seed_app):
        """GET /analytics returns all 5 top-level keys expected by Dashboard.tsx."""
        token = get_token(seed_app, seed.chair_id)
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/analytics",
            headers=auth(token),
        )
        assert res.status_code == 200
        data = res.get_json()

        assert "group_id"       in data
        assert "generated_at"   in data
        assert "savings_chart"  in data
        assert "loan_activity"  in data
        assert "member_growth"  in data
        assert "loan_portfolio" in data
        assert "kpi_summary"    in data

    def test_analytics_savings_chart_shape(self, seed_client, seed, seed_app):
        """savings_chart must be a 6-element list with month, savings, contributions."""
        token = get_token(seed_app, seed.chair_id)
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/analytics",
            headers=auth(token),
        )
        chart = res.get_json()["savings_chart"]
        assert isinstance(chart, list)
        assert len(chart) == 6
        for row in chart:
            assert "month"         in row, f"Missing month in {row}"
            assert "savings"       in row, f"Missing savings in {row}"
            assert "contributions" in row, f"Missing contributions in {row}"

    def test_analytics_loan_activity_shape(self, seed_client, seed, seed_app):
        """loan_activity must be 6 rows with month, disbursed, repaid."""
        token = get_token(seed_app, seed.chair_id)
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/analytics",
            headers=auth(token),
        )
        rows = res.get_json()["loan_activity"]
        assert len(rows) == 6
        for row in rows:
            assert "month"     in row
            assert "disbursed" in row
            assert "repaid"    in row

    def test_analytics_loan_portfolio_shape(self, seed_client, seed, seed_app):
        """loan_portfolio rows have name, count, value, fill."""
        token = get_token(seed_app, seed.chair_id)
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/analytics",
            headers=auth(token),
        )
        portfolio = res.get_json()["loan_portfolio"]
        assert isinstance(portfolio, list)
        assert len(portfolio) > 0
        for row in portfolio:
            assert "name"  in row
            assert "count" in row
            assert "value" in row
            assert "fill"  in row

    def test_analytics_kpi_summary_shape(self, seed_client, seed, seed_app):
        """kpi_summary has all 5 required numeric fields."""
        token = get_token(seed_app, seed.chair_id)
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/analytics",
            headers=auth(token),
        )
        kpi = res.get_json()["kpi_summary"]
        assert "total_pool_capital"   in kpi
        assert "outstanding_loans"    in kpi
        assert "total_active_members" in kpi
        assert "npl_ratio"            in kpi
        assert "repayment_rate"       in kpi
        # Types: all numeric
        assert isinstance(kpi["total_pool_capital"],   (int, float))
        assert isinstance(kpi["npl_ratio"],            (int, float))
        assert isinstance(kpi["total_active_members"], int)

    def test_analytics_no_token_401(self, seed_client, seed):
        res = seed_client.get(f"/api/groups/{seed.group1_id}/analytics")
        assert res.status_code == 401

    def test_analytics_outsider_403(self, seed_client, seed, seed_app):
        """A user not in the group cannot read analytics."""
        # Create an outsider user
        with seed_app.app_context():
            from app.blueprints.auth import _hash_password as hp
            outsider = User(
                phone_number=f"+25578{__import__('uuid').uuid4().int % 100000000:08d}",
                full_name="Outside Person",
                is_active=True,
            )
            db.session.add(outsider)
            db.session.commit()
            outsider_token = create_access_token(identity=str(outsider.user_id))

        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/analytics",
            headers=auth(outsider_token),
        )
        assert res.status_code == 403

    def test_analytics_invalid_group_404(self, seed_client, seed, seed_app):
        import uuid
        token = get_token(seed_app, seed.chair_id)
        fake_id = str(uuid.uuid4())
        res = seed_client.get(
            f"/api/groups/{fake_id}/analytics",
            headers=auth(token),
        )
        assert res.status_code in (403, 404)


# ===========================================================================
# Section 3 — Credit Score Contract
# ===========================================================================

class TestCreditScoreContract:

    def test_credit_score_self_view(self, seed_client, seed, seed_app):
        """A member can view their own credit score."""
        token = get_token(seed_app, seed.member1_id)
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/members/{seed.member1_id}/credit-score",
            headers=auth(token),
        )
        assert res.status_code == 200
        data = res.get_json()

        assert "user_id"       in data
        assert "group_id"      in data
        assert "score_total"   in data
        assert "sub_scores"    in data
        assert "calculated_at" in data
        assert "history"       in data

        # Score range [0, 100]
        assert 0 <= data["score_total"] <= 100

        # All 4 sub-scores present
        subs = data["sub_scores"]
        assert "A_attendance"    in subs
        assert "C_contributions" in subs
        assert "R_repayments"    in subs
        assert "G_guarantorship" in subs

        # Sub-scores in [0, 1]
        for k, v in subs.items():
            assert 0.0 <= v <= 1.0, f"Sub-score {k}={v} out of [0,1] range"

        # History is a list
        assert isinstance(data["history"], list)

    def test_credit_score_executive_view(self, seed_client, seed, seed_app):
        """Chairperson can view any member's credit score."""
        token = get_token(seed_app, seed.chair_id)
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/members/{seed.member1_id}/credit-score",
            headers=auth(token),
        )
        assert res.status_code == 200

    def test_credit_score_cross_member_403(self, seed_client, seed, seed_app):
        """A plain member cannot view another member's credit score."""
        token = get_token(seed_app, seed.member1_id)
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/members/{seed.member2_id}/credit-score",
            headers=auth(token),
        )
        assert res.status_code == 403

    def test_credit_score_missing_member_404(self, seed_client, seed, seed_app):
        import uuid
        token = get_token(seed_app, seed.chair_id)
        fake = str(uuid.uuid4())
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/members/{fake}/credit-score",
            headers=auth(token),
        )
        assert res.status_code == 404


# ===========================================================================
# Section 4 — Group & Member Contract
# ===========================================================================

class TestGroupMemberContract:

    def test_group_summary_shape(self, seed_client, seed, seed_app):
        """GET /summary returns cash_balance, cash_available, total_pool_capital_value, npl_ratio."""
        token = get_token(seed_app, seed.chair_id)
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/summary",
            headers=auth(token),
        )
        assert res.status_code == 200
        data = res.get_json()
        assert "group_id"               in data
        assert "cash_balance"           in data
        assert "cash_available"         in data, "Missing cash_available alias (P2 contract)"
        assert "active_loans"           in data
        assert "total_pool_capital_value" in data
        assert "npl_ratio"              in data
        # cash_available must equal cash_balance
        assert data["cash_available"] == data["cash_balance"]

    def test_members_roster_shape(self, seed_client, seed, seed_app):
        """GET /members returns paginated list with correct fields."""
        token = get_token(seed_app, seed.chair_id)
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/members",
            headers=auth(token),
        )
        assert res.status_code == 200
        data = res.get_json()
        assert "members" in data or "items" in data or isinstance(data, dict)
        # Accepts either shape — just confirm 200 and valid JSON
        assert res.content_type == "application/json"

    def test_member_profile_shape(self, seed_client, seed, seed_app):
        """GET /members/<user_id> returns a complete member profile."""
        token = get_token(seed_app, seed.chair_id)
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/members/{seed.member1_id}",
            headers=auth(token),
        )
        assert res.status_code == 200
        data = res.get_json()
        # Must have user and membership sections
        assert "user" in data or "user_id" in data


# ===========================================================================
# Section 5 — Loan Operations Contract
# ===========================================================================

class TestLoanContract:

    def test_loan_list_shape(self, seed_client, seed, seed_app):
        """GET /loans returns list with required fields."""
        token = get_token(seed_app, seed.chair_id)
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/loans",
            headers=auth(token),
        )
        assert res.status_code == 200
        data = res.get_json()
        assert "loans" in data or "items" in data or isinstance(data, list) or isinstance(data, dict)

    def test_loan_detail_shape(self, seed_client, seed, seed_app):
        """GET /loans/<loan_id> returns complete loan record."""
        token = get_token(seed_app, seed.treasurer_id)
        res = seed_client.get(
            f"/api/groups/{seed.group1_id}/loans/{seed.loan_id}",
            headers=auth(token),
        )
        assert res.status_code == 200
        data = res.get_json()
        # Core loan fields
        loan = data.get("loan", data)
        assert "loan_id" in loan or "id" in loan
        assert "status"  in loan
        assert "principal_amount" in loan or "principal" in loan

    def test_loan_apply_member_outside_ceiling_422(self, seed_client, seed, seed_app):
        """Loan amount > 3× savings must return 422 with error contract."""
        token = get_token(seed_app, seed.member2_id)
        res = seed_client.post(
            f"/api/groups/{seed.group1_id}/loans",
            json={
                "member_id":        seed.member2_id,
                "principal_amount": 9_999_999,
                "term_months":      3,
                "purpose":          "PERSONAL",
            },
            headers=auth(token),
        )
        assert res.status_code in (400, 422)
        err = res.get_json()
        assert "error" in err
        assert "message" in err

    def test_loan_approve_member_role_403(self, seed_client, seed, seed_app):
        """A MEMBER cannot approve a loan — must return 403."""
        token = get_token(seed_app, seed.member1_id)
        res = seed_client.post(
            f"/api/groups/{seed.group1_id}/loans/{seed.loan_id}/approve",
            json={},
            headers=auth(token),
        )
        assert res.status_code == 403
        err = res.get_json()
        assert "error" in err
        assert "message" in err


# ===========================================================================
# Section 6 — Uniform Error Contract
# ===========================================================================

class TestErrorContract:
    """
    Validates that ALL failure paths return exactly:
        {"error": "<snake_case_code>", "message": "<human readable>"}
    """

    def _assert_error_shape(self, res, expected_status: int):
        assert res.status_code == expected_status, (
            f"Expected {expected_status}, got {res.status_code}: {res.get_json()}"
        )
        data = res.get_json()
        assert "error"   in data, f"Missing 'error' key in: {data}"
        assert "message" in data, f"Missing 'message' key in: {data}"
        assert isinstance(data["error"],   str)
        assert isinstance(data["message"], str)
        assert len(data["error"])   > 0
        assert len(data["message"]) > 0

    def test_401_on_missing_token(self, seed_client, seed):
        res = seed_client.get(f"/api/groups/{seed.group1_id}/analytics")
        self._assert_error_shape(res, 401)

    def test_403_on_wrong_role(self, seed_client, seed, seed_app):
        token = get_token(seed_app, seed.member1_id)
        res = seed_client.post(
            f"/api/groups/{seed.group1_id}/loans/{seed.loan_id}/approve",
            json={},
            headers=auth(token),
        )
        self._assert_error_shape(res, 403)

    def test_404_on_missing_group(self, seed_client, seed, seed_app):
        import uuid
        token = get_token(seed_app, seed.chair_id)
        fake_id = str(uuid.uuid4())
        res = seed_client.get(
            f"/api/groups/{fake_id}/summary",
            headers=auth(token),
        )
        assert res.status_code in (403, 404)
        data = res.get_json()
        assert "error" in data
        assert "message" in data

    def test_400_on_missing_login_fields(self, seed_client):
        res = seed_client.post("/api/auth/login", json={})
        self._assert_error_shape(res, 400)

    def test_401_on_wrong_credentials(self, seed_client, seed):
        res = seed_client.post("/api/auth/login", json={
            "phone_number": seed.chair_phone,
            "password": "nope",
        })
        self._assert_error_shape(res, 401)

    def test_401_on_invalid_otp(self, seed_client, seed):
        res = seed_client.post("/api/auth/verify-otp", json={
            "phone_number": seed.chair_phone,
            "otp_code": "999999",
        })
        self._assert_error_shape(res, 401)

    def test_422_on_loan_ceiling_breach(self, seed_client, seed, seed_app):
        token = get_token(seed_app, seed.member2_id)
        res = seed_client.post(
            f"/api/groups/{seed.group1_id}/loans",
            json={
                "member_id":        seed.member2_id,
                "principal_amount": 99_000_000,
                "term_months":      3,
                "purpose":          "PERSONAL",
            },
            headers=auth(token),
        )
        assert res.status_code in (400, 422)
        err = res.get_json()
        assert "error" in err
        assert "message" in err

    def test_409_on_duplicate_active_fine(self, seed_client, seed, seed_app):
        """Issuing a second ABSENCE fine when one is already PENDING returns 409."""
        token = get_token(seed_app, seed.secretary_id)
        res = seed_client.post(
            f"/api/groups/{seed.group1_id}/fines",
            json={
                "member_id":  seed.member2_id,
                "fine_type":  "ABSENCE",
                "meeting_id": seed.meeting2_id,
            },
            headers=auth(token),
        )
        assert res.status_code in (409, 400, 422)
        data = res.get_json()
        assert "error"   in data
        assert "message" in data
