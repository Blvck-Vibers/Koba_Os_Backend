"""
rbac.py — Role-Based Access Control decorators for Koba-OS.
------------------------------------------------------------
Two decorator patterns for securing API routes:

  @require_role('CHAIRPERSON', 'TREASURER')
      Validates the caller's JWT claims AND their GroupMember.role in
      the target group.  Requires a group_id to be resolvable from
      the request (query param, JSON body, or URL path).

  @require_group_access
      Weaker check — only verifies the caller is a member of the
      target group.  Used on read-only group endpoints.

Both decorators attach a `g.current_user` (User ORM object) and
`g.current_membership` (GroupMember ORM object) to Flask's request
context for downstream use in the route handler.

JWT claim structure (set by auth blueprint on login):
    {
      "sub":          "<user_id UUID string>",
      "is_platform_admin": <bool>,
      "exp":          <unix timestamp>
    }

Group-scoped role resolution:
    Role is NOT stored in the JWT (to avoid stale role tokens after
    Secretary role changes).  It is always read fresh from GroupMember
    at request time — one DB lookup per request.

Usage example:
    @bp.patch('/api/groups/<group_id>/meetings/<meeting_id>')
    @jwt_required()
    @require_role('CHAIRPERSON', 'SECRETARY')
    def update_meeting(group_id, meeting_id):
        # g.current_user and g.current_membership are available here
        ...
"""

from __future__ import annotations

import logging
from functools import wraps
from uuid import UUID

from flask import g, jsonify, request
from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request

from app.extensions import db
from app.models.user import User
from app.models.group_member import GroupMember

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _get_group_id_from_request() -> str | None:
    """
    Attempt to extract group_id from the request in this priority order:
      1. URL path variable  (e.g. /api/groups/<group_id>/...)
      2. JSON body field    { "group_id": "..." }
      3. Query string       ?group_id=...
    """
    # 1. URL path keyword
    group_id = request.view_args.get("group_id") if request.view_args else None
    if group_id:
        return str(group_id)

    # 2. JSON body
    try:
        body = request.get_json(silent=True) or {}
        if "group_id" in body:
            return str(body["group_id"])
    except Exception:
        pass

    # 3. Query string
    return request.args.get("group_id")


def _load_current_user_and_membership(
    group_id: str | None,
    required_roles: tuple[str, ...] | None,
) -> tuple[User | None, GroupMember | None, dict | None]:
    """
    Core RBAC resolution logic.
    Returns (user, membership, error_response) — error_response is None on success.
    """
    # ------------------------------------------------------------------
    # 1. Validate JWT and extract identity
    # ------------------------------------------------------------------
    try:
        verify_jwt_in_request()
    except Exception as exc:
        logger.debug("JWT validation failed: %s", exc)
        return None, None, ({"error": "unauthorized", "message": "Valid JWT required."}, 401)

    user_id_str = get_jwt_identity()
    if not user_id_str:
        return None, None, ({"error": "unauthorized", "message": "JWT identity missing."}, 401)

    # ------------------------------------------------------------------
    # 2. Load the User
    # ------------------------------------------------------------------
    try:
        user_id = UUID(user_id_str)
    except (ValueError, AttributeError):
        return None, None, ({"error": "unauthorized", "message": "Invalid user identity in token."}, 401)

    user: User | None = db.session.get(User, user_id)
    if user is None:
        return None, None, ({"error": "unauthorized", "message": "User not found."}, 401)

    if not user.is_active:
        return None, None, ({"error": "forbidden", "message": "Account is deactivated."}, 403)

    # ------------------------------------------------------------------
    # 3. Platform admin bypass (cross-group superpowers)
    # ------------------------------------------------------------------
    if user.is_platform_admin and required_roles is not None:
        logger.debug("RBAC: Platform admin %s bypassing role check.", user_id)
        g.current_user = user
        g.current_membership = None
        return user, None, None

    # ------------------------------------------------------------------
    # 4. If group context required, resolve GroupMember
    # ------------------------------------------------------------------
    if group_id is None:
        return user, None, None  # no group context needed

    try:
        group_uuid = UUID(str(group_id))
    except (ValueError, AttributeError):
        return None, None, ({"error": "bad_request", "message": "Invalid group_id format."}, 400)

    membership: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(user_id=user_id, group_id=group_uuid)
    ).scalar_one_or_none()

    if membership is None:
        return (
            None, None,
            ({"error": "forbidden", "message": "You are not a member of this group."}, 403)
        )

    if not membership.is_active:
        return (
            None, None,
            ({"error": "forbidden", "message": "Your membership in this group is inactive."}, 403)
        )

    # ------------------------------------------------------------------
    # 5. Role check
    # ------------------------------------------------------------------
    if required_roles and membership.role.value not in required_roles:
        logger.warning(
            "RBAC: User %s has role %s in group %s — required: %s",
            user_id, membership.role, group_uuid, required_roles,
        )
        return (
            None, None,
            (
                {
                    "error": "forbidden",
                    "message": (
                        f"This action requires one of: {', '.join(required_roles)}. "
                        f"Your role in this group is: {membership.role.value}."
                    ),
                },
                403
            )
        )

    g.current_user = user
    g.current_membership = membership
    return user, membership, None


# ---------------------------------------------------------------------------
# Public decorators
# ---------------------------------------------------------------------------

def require_role(*roles: str):
    """
    Decorator factory: verifies the caller holds one of the specified roles
    in the group derived from the request context.

    Usage:
        @bp.post('/api/groups/<group_id>/loans')
        @jwt_required()
        @require_role('CHAIRPERSON', 'SECRETARY')
        def create_loan(group_id):
            ...

    Args:
        *roles: One or more role names from UserRole enum
                ('CHAIRPERSON', 'TREASURER', 'SECRETARY', 'MEMBER').
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            group_id = _get_group_id_from_request()
            user, membership, error = _load_current_user_and_membership(group_id, roles)
            if error:
                resp, status = error if isinstance(error, tuple) else (error, 403)
                return jsonify(resp), status
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def require_group_access(fn):
    """
    Decorator: verifies the caller is an active member of the target group.
    Does NOT check specific role — use require_role for role-gated routes.

    Usage:
        @bp.get('/api/groups/<group_id>/dashboard')
        @jwt_required()
        @require_group_access
        def group_dashboard(group_id):
            member = g.current_membership  # available here
            ...
    """
    @wraps(fn)
    def wrapper(*args, **kwargs):
        group_id = _get_group_id_from_request()
        user, membership, error = _load_current_user_and_membership(group_id, required_roles=None)
        if error:
            resp, status = error if isinstance(error, tuple) else (error, 403)
            return jsonify(resp), status
        if group_id and membership is None and (user is None or not user.is_platform_admin):
            return jsonify({"error": "forbidden", "message": "Group membership required."}), 403
        return fn(*args, **kwargs)
    return wrapper
