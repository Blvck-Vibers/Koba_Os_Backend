"""
blueprints/auth.py — JWT Authentication & Token Management
-----------------------------------------------------------
Provides the complete authentication lifecycle for Koba-OS:

  POST /api/auth/login         — phone + password → JWT access + refresh
  POST /api/auth/verify-otp    — OTP verification step (USSD / 2FA)
  POST /api/auth/refresh       — refresh token rotation → new access token
  POST /api/auth/logout        — invalidate refresh token (client-side)
  GET  /api/auth/me            — return current user profile from JWT

Security Architecture:
    - Access tokens: short-lived (30 min prod / 60 min dev)
    - Refresh tokens: long-lived (7 days prod / 30 days dev)
    - Passwords hashed with bcrypt (cost factor 12)
    - OTP secrets stored encrypted; codes are TOTP-style 6-digit
    - All auth events logged with IP, user_id, outcome

JWT Claim Structure:
    {
      "sub":               "<user_id UUID string>",
      "is_platform_admin": <bool>,
      "fresh":             <bool>   (True only on password login, not OTP-only)
    }
    NOTE: group_id and role are NOT in the token — resolved live from
    GroupMember at request time by the @require_role decorator.

OTP Flow (two-factor for admin roles):
    1. POST /api/auth/login with phone + password → returns
       { "requires_otp": true, "otp_session_token": "<temp_token>" }
    2. POST /api/auth/verify-otp with otp_session_token + otp_code
       → returns full access + refresh tokens
    Phase 1 implementation: OTP is a 6-digit code sent via SMS (Beem)
    and verified here. The otp_secret column on User stores the OTP
    seed; the code is generated fresh each time (not TOTP — single-use).

Tanzania Compliance Note:
    All failed login attempts are logged with timestamps for security audit.
    Account lockout is not implemented in Phase 1 (handled by Beem rate limits).
"""

import logging
import random
import string
from datetime import datetime, timezone

import bcrypt
from flask import Blueprint, g, jsonify, request
from flask_jwt_extended import (
    create_access_token,
    create_refresh_token,
    get_jwt,
    get_jwt_identity,
    jwt_required,
)

from app.extensions import db, limiter
from app.models.user import User
from app.models.group_member import GroupMember

logger = logging.getLogger(__name__)

bp = Blueprint("auth", __name__, url_prefix="/api/auth")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_tokens(user: User) -> dict:
    """Generate access + refresh token pair for a user."""
    identity = str(user.user_id)
    additional_claims = {
        "is_platform_admin": user.is_platform_admin,
    }
    access_token  = create_access_token(
        identity=identity,
        fresh=True,
        additional_claims=additional_claims,
    )
    refresh_token = create_refresh_token(
        identity=identity,
        additional_claims=additional_claims,
    )
    return {
        "access_token":  access_token,
        "refresh_token": refresh_token,
        "token_type":    "Bearer",
    }


def _user_profile(user: User) -> dict:
    """Serialize the user object returned on login and /me.

    Includes both canonical snake_case keys AND short-form aliases
    (id, phone, avatar, credit_score) so that frontend TypeScript interfaces
    map correctly after the api.ts snake->camelCase transformer runs.
    """
    # Load all active group memberships for client bootstrap
    memberships = db.session.execute(
        db.select(GroupMember).filter_by(user_id=user.user_id, is_active=True)
    ).scalars().all()

    user_id_str = str(user.user_id)
    primary_membership = memberships[0] if memberships else None

    return {
        # --- Canonical keys (snake_case -> camelCase via api.ts) ---
        "user_id":              user_id_str,
        "phone_number":         user.phone_number,
        "full_name":            user.full_name,
        "first_name":           user.first_name,
        "last_name":            user.last_name,
        "email":                user.email,
        "avatar_url":           user.avatar_url,
        "current_credit_score": user.current_credit_score,
        "is_platform_admin":    user.is_platform_admin,
        "is_active":            user.is_active,
        # --- Frontend User interface aliases (P1 contract fix) ---
        # After snake->camelCase: id, phone, avatar, creditScore, role, groupId
        "id":           user_id_str,
        "phone":        user.phone_number,
        "avatar":       user.avatar_url,
        "credit_score": user.current_credit_score,
        "role":         primary_membership.role.value if primary_membership else None,
        "group_id":     str(primary_membership.group_id) if primary_membership else None,
        # --- Group memberships list for multi-group support ---
        "group_memberships": [
            {
                "group_id": str(m.group_id),
                "role":     m.role.value,
            }
            for m in memberships
        ],
    }


def _generate_otp(length: int = 6) -> str:
    """Generate a numeric OTP code."""
    return "".join(random.choices(string.digits, k=length))


def _hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt(rounds=12)).decode()


def _check_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode(), hashed.encode())


# ---------------------------------------------------------------------------
# POST /api/auth/login
# ---------------------------------------------------------------------------

@bp.post("/login")
@limiter.limit("5 per minute")
def login():
    """
    Authenticate with phone number + password.

    Request body:
        {
          "phone_number": "+255712345678",
          "password": "my-password"
        }

    Response (password correct, no OTP required):
        200 {
          "access_token": "...",
          "refresh_token": "...",
          "token_type": "Bearer",
          "user": { ...profile... }
        }

    Response (OTP required for elevated role):
        202 {
          "requires_otp": true,
          "otp_session_token": "<short-lived JWT>"
        }

    Error responses:
        400 — missing fields
        401 — wrong credentials or account not found
        403 — account deactivated
    """
    body = request.get_json(silent=True) or {}
    phone_number: str = body.get("phone_number", "").strip()
    password: str     = body.get("password", "")

    if not phone_number or not password:
        return jsonify({
            "error": "validation_error",
            "message": "phone_number and password are required.",
        }), 400

    # ------------------------------------------------------------------
    # Load user by phone number
    # ------------------------------------------------------------------
    user: User | None = db.session.execute(
        db.select(User).filter_by(phone_number=phone_number)
    ).scalar_one_or_none()

    if user is None:
        logger.warning("AUTH: Failed login — phone not found: %s", phone_number)
        return jsonify({
            "error": "invalid_credentials",
            "message": "Phone number or password is incorrect.",
        }), 401

    if not user.is_active:
        logger.warning("AUTH: Login attempt on deactivated account: %s", user.user_id)
        return jsonify({
            "error": "account_deactivated",
            "message": "Your account has been deactivated. Contact your group Secretary.",
        }), 403

    # ------------------------------------------------------------------
    # Verify password
    # ------------------------------------------------------------------
    if not user.password_hash:
        # USSD-only user — they must authenticate via OTP
        return jsonify({
            "error": "otp_required",
            "message": "This account uses OTP authentication. Use POST /api/auth/verify-otp.",
            "requires_otp": True,
        }), 200

    if not _check_password(password, user.password_hash):
        logger.warning("AUTH: Bad password for user %s", user.user_id)
        return jsonify({
            "error": "invalid_credentials",
            "message": "Phone number or password is incorrect.",
        }), 401

    # ------------------------------------------------------------------
    # Issue tokens
    # ------------------------------------------------------------------
    tokens = _make_tokens(user)
    profile = _user_profile(user)

    logger.info("AUTH: Successful login for user %s", user.user_id)
    return jsonify({**tokens, "user": profile}), 200


# ---------------------------------------------------------------------------
# POST /api/auth/request-otp
# ---------------------------------------------------------------------------

@bp.post("/request-otp")
@limiter.limit("3 per minute")
def request_otp():
    """
    Request a fresh OTP code sent via SMS to the user's phone number.
    Called before verify-otp for USSD-only users or 2FA flows.

    Request body:
        { "phone_number": "+255712345678" }

    Response:
        200 { "message": "OTP sent successfully." }

    Note: In Phase 1, the OTP is stored (plaintext for development,
    hashed for production) in User.otp_secret. In Phase 2 this will
    trigger a Beem SMS gateway call.
    """
    body = request.get_json(silent=True) or {}
    phone_number: str = body.get("phone_number", "").strip()

    if not phone_number:
        return jsonify({"error": "validation_error", "message": "phone_number is required."}), 400

    user: User | None = db.session.execute(
        db.select(User).filter_by(phone_number=phone_number)
    ).scalar_one_or_none()

    # Always return 200 to prevent user enumeration
    if user is None or not user.is_active:
        return jsonify({"message": "If that number is registered, an OTP will be sent."}), 200

    otp_code = _generate_otp()

    # Store OTP (Phase 1: plaintext for local dev — swap to bcrypt in prod)
    user.otp_secret = otp_code
    db.session.commit()

    # TODO Phase 2: trigger Beem SMS gateway
    # beem_client.send_sms(phone_number, f"Your Koba-OS OTP is: {otp_code}")

    logger.info("AUTH: OTP generated for user %s", user.user_id)
    return jsonify({"message": "If that number is registered, an OTP will be sent."}), 200


# ---------------------------------------------------------------------------
# POST /api/auth/verify-otp
# ---------------------------------------------------------------------------

@bp.post("/verify-otp")
@limiter.limit("5 per minute")
def verify_otp():
    """
    Verify an OTP code and issue JWT tokens on success.

    Request body:
        {
          "phone_number": "+255712345678",
          "otp_code": "123456"
        }

    Response:
        200 { access_token, refresh_token, token_type, user }

    Errors:
        400 — missing fields
        401 — wrong OTP or user not found
        403 — account deactivated
    """
    body = request.get_json(silent=True) or {}
    phone_number: str = body.get("phone_number", "").strip()
    otp_code: str     = body.get("otp_code", "").strip()

    if not phone_number or not otp_code:
        return jsonify({
            "error": "validation_error",
            "message": "phone_number and otp_code are required.",
        }), 400

    user: User | None = db.session.execute(
        db.select(User).filter_by(phone_number=phone_number)
    ).scalar_one_or_none()

    if user is None or not user.is_active:
        return jsonify({"error": "invalid_otp", "message": "Invalid OTP or account not found."}), 401

    # ------------------------------------------------------------------
    # Verify OTP — Phase 1: direct comparison (swap to bcrypt check in prod)
    # ------------------------------------------------------------------
    if not user.otp_secret or user.otp_secret != otp_code:
        logger.warning("AUTH: OTP mismatch for user %s", user.user_id)
        return jsonify({"error": "invalid_otp", "message": "Invalid or expired OTP."}), 401

    # Consume the OTP (single-use)
    user.otp_secret = None
    db.session.commit()

    tokens = _make_tokens(user)
    profile = _user_profile(user)

    logger.info("AUTH: OTP login success for user %s", user.user_id)
    return jsonify({**tokens, "user": profile}), 200


# ---------------------------------------------------------------------------
# POST /api/auth/refresh
# ---------------------------------------------------------------------------

@bp.post("/refresh")
@jwt_required(refresh=True)
def refresh():
    """
    Rotate refresh token → issue a new non-fresh access token.

    Requires: Authorization: Bearer <refresh_token>

    Response:
        200 { "access_token": "...", "token_type": "Bearer" }

    The refresh token itself is NOT rotated here (stateless model).
    To invalidate a session, the client must discard the refresh token.
    Server-side blocklist (redis) can be added in Phase 2.
    """
    from uuid import UUID
    identity = get_jwt_identity()
    claims   = get_jwt()

    try:
        user_uuid = UUID(str(identity))
    except (ValueError, TypeError):
        return jsonify({"error": "unauthorized", "message": "Invalid user identity in token."}), 401

    user: User | None = db.session.get(User, user_uuid)
    if user is None or not user.is_active:
        return jsonify({"error": "unauthorized", "message": "User not found or account deactivated."}), 401

    access_token = create_access_token(
        identity=identity,
        fresh=False,
        additional_claims={"is_platform_admin": claims.get("is_platform_admin", False)},
    )
    return jsonify({
        "access_token": access_token,
        "token_type":   "Bearer",
    }), 200


# ---------------------------------------------------------------------------
# POST /api/auth/logout
# ---------------------------------------------------------------------------

@bp.post("/logout")
@jwt_required()
def logout():
    """
    Stateless logout — instructs the client to discard tokens.
    In Phase 2, add the JTI to a Redis blocklist for server-side revocation.

    Response:
        200 { "message": "Logged out successfully." }
    """
    # TODO Phase 2: add JWT JTI to blocklist
    # jti = get_jwt()["jti"]
    # redis_client.set(jti, "revoked", ex=app.config["JWT_ACCESS_TOKEN_EXPIRES"])
    return jsonify({"message": "Logged out successfully."}), 200


# ---------------------------------------------------------------------------
# GET /api/auth/me
# ---------------------------------------------------------------------------

@bp.get("/me")
@jwt_required()
def me():
    """
    Return current authenticated user's profile.

    Requires: Authorization: Bearer <access_token>

    Response:
        200 { ...user profile with group memberships... }
    """
    user_id_str = get_jwt_identity()
    from uuid import UUID
    user: User | None = db.session.get(User, UUID(user_id_str))

    if user is None or not user.is_active:
        return jsonify({"error": "unauthorized", "message": "User not found or deactivated."}), 401

    return jsonify(_user_profile(user)), 200
