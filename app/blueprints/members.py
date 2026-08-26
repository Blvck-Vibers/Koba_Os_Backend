"""
blueprints/members.py — Member Onboarding, KYC, and Roster
-----------------------------------------------------------
Provides routes for onboarding and managing group members:
  - POST  /api/groups/<id>/members          — Onboard a new member (guarded by Secretary)
  - GET   /api/groups/<id>/members          — Paginated roster of members with share/saving counts
  - GET   /api/groups/<id>/members/<uid>    — Detailed member profile
  - PATCH /api/groups/<id>/members/<uid>    — Edit contact details/roles (guarded by Secretary/Chairperson)
"""

import logging
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from uuid import UUID

from flask import Blueprint, jsonify, request
from flask_jwt_extended import jwt_required

from app.extensions import db
from app.models.group import Group
from app.models.group_member import GroupMember
from app.models.user import User, UserRole
from app.models.financial_transaction import FinancialTransaction, TransactionType
from app.utils.rbac import require_role, require_group_access

logger = logging.getLogger(__name__)

# Register blueprint with variable url_prefix
bp = Blueprint("members", __name__, url_prefix="/api/groups/<uuid:group_id>/members")

# Validation regexes
PHONE_REGEX = re.compile(r"^\+255\d{9}$")
NIDA_REGEX = re.compile(r"^\d{20}$")


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/members
# ---------------------------------------------------------------------------
@bp.post("")
@jwt_required()
@require_role("SECRETARY")
def onboard_member(group_id):
    """
    POST /api/groups/<group_id>/members
    Secretary KYC Onboarding: Add a new member to the group.
    """
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    body = request.get_json(silent=True) or {}
    phone_number = body.get("phone_number", "").strip()
    full_name = body.get("full_name", "").strip()
    nida_id = body.get("nida_id", "").strip()

    if not phone_number or not full_name or not nida_id:
        return jsonify({
            "error": "validation_error",
            "message": "phone_number, full_name, and nida_id are required fields."
        }), 400

    # Strict validations
    if not PHONE_REGEX.match(phone_number):
        return jsonify({
            "error": "validation_error",
            "message": "phone_number must match the Tanzanian format: +255XXXXXXXXX (13 chars)."
        }), 400

    if not NIDA_REGEX.match(nida_id):
        return jsonify({
            "error": "validation_error",
            "message": "nida_id must be exactly 20 digits."
        }), 400

    # Check if user already exists
    user: User | None = db.session.execute(
        db.select(User).filter_by(phone_number=phone_number)
    ).scalar_one_or_none()

    if user:
        # Check if user already has NIDA ID, update it if not set, else verify it matches
        if not user.nida_id:
            user.nida_id = nida_id
        elif user.nida_id != nida_id:
            return jsonify({
                "error": "validation_error",
                "message": "A user exists with this phone number but has a different NIDA ID."
            }), 400

        # Check if already a member of this group
        existing_member = db.session.execute(
            db.select(GroupMember).filter_by(group_id=group_id, user_id=user.user_id)
        ).scalar_one_or_none()

        if existing_member:
            return jsonify({
                "error": "bad_request",
                "message": "User is already a member of this group."
            }), 400
    else:
        # Create new user
        # NIDA ID uniqueness check
        nida_exists = db.session.execute(
            db.select(User).filter_by(nida_id=nida_id)
        ).scalar_one_or_none()
        if nida_exists:
            return jsonify({
                "error": "validation_error",
                "message": "This NIDA ID is already registered to another account."
            }), 400

        user = User(
            phone_number=phone_number,
            full_name=full_name,
            nida_id=nida_id,
            is_active=True,
        )
        db.session.add(user)
        db.session.flush()

    # Determine membership number
    membership_number = body.get("membership_number", "").strip()
    if not membership_number:
        seq = db.session.query(db.func.count(GroupMember.user_id)).filter(
            GroupMember.group_id == group_id
        ).scalar() + 1
        membership_number = f"{group.code}-{seq:03d}"

    # Verify membership number uniqueness within this group
    dup_mem_num = db.session.execute(
        db.select(GroupMember).filter_by(group_id=group_id, membership_number=membership_number)
    ).scalar_one_or_none()

    if dup_mem_num:
        return jsonify({
            "error": "validation_error",
            "message": f"Membership number '{membership_number}' is already assigned in this group."
        }), 400

    member = GroupMember(
        group_id=group_id,
        user_id=user.user_id,
        role=UserRole.MEMBER,
        membership_number=membership_number,
        is_active=True,
        is_guarantor=False,
        kyc_completed_at=datetime.now(timezone.utc),
    )
    db.session.add(member)
    db.session.commit()

    logger.info("Secretary onboarded member %s to group %s", user.user_id, group_id)

    return jsonify({
        "message": "Member onboarded successfully.",
        "user": {
            "user_id": str(user.user_id),
            "phone_number": user.phone_number,
            "full_name": user.full_name,
            "nida_id": user.nida_id,
            "is_active": user.is_active,
        },
        "membership": {
            "group_id": str(group_id),
            "role": member.role.value,
            "membership_number": member.membership_number,
            "is_active": member.is_active,
            "is_guarantor": member.is_guarantor,
            "kyc_completed_at": member.kyc_completed_at.isoformat(),
        }
    }), 201


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/members
# ---------------------------------------------------------------------------
@bp.get("")
@require_group_access
def list_members(group_id):
    """
    GET /api/groups/<group_id>/members
    Paginated member roster showing shares, savings, and credit scores.
    """
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 10, type=int)

    # Paginate over group members
    pagination = db.paginate(
        db.select(GroupMember).filter_by(group_id=group_id).order_by(GroupMember.membership_number),
        page=page,
        per_page=per_page,
        error_out=False
    )

    items = []
    for m in pagination.items:
        u = m.user
        # Compute total savings (SHARE_PURCHASE transactions)
        savings = db.session.query(db.func.sum(FinancialTransaction.amount)).filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.user_id == m.user_id,
            FinancialTransaction.transaction_type == TransactionType.SHARE_PURCHASE
        ).scalar() or Decimal("0.00")

        # Compute shares count = savings / group.share_value
        shares = int(savings / group.share_value)

        items.append({
            "user_id": str(u.user_id),
            "phone_number": u.phone_number,
            "full_name": u.full_name,
            "nida_id": u.nida_id,
            "role": m.role.value,
            "membership_number": m.membership_number,
            "is_active": m.is_active,
            "is_guarantor": m.is_guarantor,
            "kyc_completed_at": m.kyc_completed_at.isoformat() if m.kyc_completed_at else None,
            "shares": shares,
            "savings": str(savings),
            "credit_score": u.current_credit_score,
        })

    return jsonify({
        "members": items,
        "total": pagination.total,
        "page": pagination.page,
        "pages": pagination.pages,
        "per_page": pagination.per_page,
    }), 200


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/members/<user_id>
# ---------------------------------------------------------------------------
@bp.get("/<uuid:user_id>")
@require_group_access
def get_member_profile(group_id, user_id):
    """
    GET /api/groups/<group_id>/members/<user_id>
    Retrieve a detailed member profile.
    """
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    member: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(group_id=group_id, user_id=user_id)
    ).scalar_one_or_none()

    if not member:
        return jsonify({"error": "not_found", "message": "Member not found in this group."}), 404

    u = member.user

    # Compute savings & shares
    savings = db.session.query(db.func.sum(FinancialTransaction.amount)).filter(
        FinancialTransaction.group_id == group_id,
        FinancialTransaction.user_id == user_id,
        FinancialTransaction.transaction_type == TransactionType.SHARE_PURCHASE
    ).scalar() or Decimal("0.00")
    shares = int(savings / group.share_value)

    return jsonify({
        "user_id": str(u.user_id),
        "phone_number": u.phone_number,
        "full_name": u.full_name,
        "first_name": u.first_name,
        "last_name": u.last_name,
        "email": u.email,
        "nida_id": u.nida_id,
        "is_active_user": u.is_active,
        "role": member.role.value,
        "membership_number": member.membership_number,
        "is_active": member.is_active,
        "is_guarantor": member.is_guarantor,
        "kyc_completed_at": member.kyc_completed_at.isoformat() if member.kyc_completed_at else None,
        "shares": shares,
        "savings": str(savings),
        "credit_score": u.current_credit_score,
    }), 200


# ---------------------------------------------------------------------------
# PATCH /api/groups/<group_id>/members/<user_id>
# ---------------------------------------------------------------------------
@bp.patch("/<uuid:user_id>")
@jwt_required()
@require_role("SECRETARY", "CHAIRPERSON")
def edit_member(group_id, user_id):
    """
    PATCH /api/groups/<group_id>/members/<user_id>
    Contact details/role editing, guarded by Secretary/Chairperson.
    """
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    member: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(group_id=group_id, user_id=user_id)
    ).scalar_one_or_none()

    if not member:
        return jsonify({"error": "not_found", "message": "Member not found in this group."}), 404

    u = member.user
    body = request.get_json(silent=True) or {}

    # User-level metadata edits
    if "full_name" in body:
        full_name = body["full_name"].strip()
        if not full_name:
            return jsonify({"error": "validation_error", "message": "full_name cannot be empty."}), 400
        u.full_name = full_name

    if "phone_number" in body:
        phone_number = body["phone_number"].strip()
        if not PHONE_REGEX.match(phone_number):
            return jsonify({
                "error": "validation_error",
                "message": "phone_number must match the Tanzanian format: +255XXXXXXXXX (13 chars)."
            }), 400
        # Check uniqueness
        dup_phone = db.session.execute(
            db.select(User).filter(User.phone_number == phone_number, User.user_id != user_id)
        ).scalar_one_or_none()
        if dup_phone:
            return jsonify({"error": "validation_error", "message": "This phone number is already registered."}), 400
        u.phone_number = phone_number

    if "nida_id" in body:
        nida_id = body["nida_id"].strip()
        if not NIDA_REGEX.match(nida_id):
            return jsonify({
                "error": "validation_error",
                "message": "nida_id must be exactly 20 digits."
            }), 400
        # Check uniqueness
        dup_nida = db.session.execute(
            db.select(User).filter(User.nida_id == nida_id, User.user_id != user_id)
        ).scalar_one_or_none()
        if dup_nida:
            return jsonify({"error": "validation_error", "message": "This NIDA ID is already registered."}), 400
        u.nida_id = nida_id

    # Group-scoped metadata edits
    if "is_active" in body:
        if not isinstance(body["is_active"], bool):
            return jsonify({"error": "validation_error", "message": "is_active must be a boolean."}), 400
        member.is_active = body["is_active"]

    if "is_guarantor" in body:
        if not isinstance(body["is_guarantor"], bool):
            return jsonify({"error": "validation_error", "message": "is_guarantor must be a boolean."}), 400
        member.is_guarantor = body["is_guarantor"]

    if "role" in body:
        role_str = body["role"].strip()
        try:
            new_role = UserRole(role_str)
        except ValueError:
            return jsonify({
                "error": "validation_error",
                "message": f"Invalid role. Allowed values: {[r.value for r in UserRole]}"
            }), 400

        # Enforce single-admin constraints for CHAIRPERSON, SECRETARY, TREASURER
        if new_role in [UserRole.CHAIRPERSON, UserRole.SECRETARY, UserRole.TREASURER]:
            dup_admin = db.session.execute(
                db.select(GroupMember).filter(
                    GroupMember.group_id == group_id,
                    GroupMember.role == new_role,
                    GroupMember.user_id != user_id,
                    GroupMember.is_active == True
                )
            ).scalar_one_or_none()
            if dup_admin:
                return jsonify({
                    "error": "validation_error",
                    "message": f"An active {new_role.value} already exists in this group. Only one allowed at a time."
                }), 400

        member.role = new_role

    db.session.commit()
    logger.info("Member profile updated for user %s in group %s", user_id, group_id)

    return jsonify({
        "message": "Member updated successfully.",
        "user": {
            "user_id": str(u.user_id),
            "phone_number": u.phone_number,
            "full_name": u.full_name,
            "nida_id": u.nida_id,
        },
        "membership": {
            "group_id": str(group_id),
            "role": member.role.value,
            "is_active": member.is_active,
            "is_guarantor": member.is_guarantor,
        }
    }), 200


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/members/<user_id>/credit-score
# ---------------------------------------------------------------------------
@bp.get("/<uuid:user_id>/credit-score")
@jwt_required()
@require_group_access
def get_member_credit_score(group_id: UUID, user_id: UUID):
    """
    GET /api/groups/<group_id>/members/<user_id>/credit-score

    Compute (or re-compute) and return the Blueprint §2.2 Financial Health Score
    for a specific member:

        S = (0.20 × A) + (0.30 × C) + (0.40 × R) + (0.10 × G)

    Also returns the last 10 historical score snapshots from credit_score_log.

    Access:
      - The member themselves (self-view)
      - Any executive (CHAIRPERSON, TREASURER, SECRETARY) in the group
    """
    from flask_jwt_extended import get_jwt_identity
    from app.models.credit_score_log import CreditScoreLog
    from app.services.credit_score import compute_and_record_credit_score, CreditScoreError

    # Verify target user is an active member of this group
    target_membership: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(
            group_id=group_id,
            user_id=user_id,
            is_active=True,
        )
    ).scalar_one_or_none()

    if not target_membership:
        return jsonify({"error": "not_found", "message": "Member not found in this group."}), 404

    # Permission check: self or executive
    caller_id = UUID(get_jwt_identity())
    caller_membership: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(group_id=group_id, user_id=caller_id, is_active=True)
    ).scalar_one_or_none()

    is_self = caller_id == user_id
    is_executive = caller_membership and caller_membership.role.value in (
        "CHAIRPERSON", "TREASURER", "SECRETARY"
    )
    if not (is_self or is_executive):
        return jsonify({
            "error": "forbidden",
            "message": "You may only view your own credit score or must be a group executive.",
        }), 403

    # Compute fresh score and record it
    try:
        result = compute_and_record_credit_score(user_id=user_id)
    except CreditScoreError as exc:
        return jsonify({"error": "score_error", "message": str(exc)}), 422

    # Fetch last 10 historical scores for this member
    history_rows = db.session.execute(
        db.select(CreditScoreLog)
        .filter_by(user_id=user_id)
        .order_by(CreditScoreLog.calculated_at.desc())
        .limit(10)
    ).scalars().all()

    history = [
        {
            "score_total":   row.score_total,
            "sub_score_a":   float(row.sub_score_a),
            "sub_score_c":   float(row.sub_score_c),
            "sub_score_r":   float(row.sub_score_r),
            "sub_score_g":   float(row.sub_score_g),
            "calculated_at": row.calculated_at.isoformat(),
        }
        for row in history_rows
    ]

    return jsonify({
        "user_id":       str(user_id),
        "group_id":      str(group_id),
        "score_total":   result["score_total"],
        "sub_scores":    result["sub_scores"],
        "calculated_at": result["calculated_at"],
        "history":       history,
    }), 200
