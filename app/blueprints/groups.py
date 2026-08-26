"""
blueprints/groups.py — VICOBA Group Management
---------------------------------------------
Provides routes for creating and managing groups:
  - POST /api/groups            — Create group + assign creator as Chairperson
  - GET  /api/groups/lookup     — Public lookup by join-code
  - GET  /api/groups/<id>/summary — Summary dashboard indicators (Total Pool, Active Loans, NPL Ratio, Cash Balance)
  - PATCH /api/groups/<id>/settings — Edit constitutional settings (guarded by Chairperson)
"""

import logging
import random
import string
from decimal import Decimal, InvalidOperation
from uuid import UUID

from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required

from app.extensions import db
from app.models.group import Group, InterestType
from app.models.group_member import GroupMember
from app.models.user import User, UserRole
from app.models.financial_transaction import FinancialTransaction
from app.models.loan import Loan, LoanStatus
from app.utils.rbac import require_role, require_group_access

logger = logging.getLogger(__name__)
bp = Blueprint("groups", __name__, url_prefix="/api/groups")


def _generate_unique_code() -> str:
    """Generate a unique group code VKB-XXXXXX."""
    while True:
        suffix = "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
        code = f"VKB-{suffix}"
        exists = db.session.execute(
            db.select(Group).filter_by(code=code)
        ).scalar_one_or_none()
        if not exists:
            return code


# ---------------------------------------------------------------------------
# POST /api/groups
# ---------------------------------------------------------------------------
@bp.post("")
@jwt_required()
def create_group():
    """
    POST /api/groups
    Create a new VICOBA group. The creator is registered as the Chairperson.
    """
    user_id_str = get_jwt_identity()
    user: User | None = db.session.get(User, UUID(user_id_str))
    if not user or not user.is_active:
        return jsonify({"error": "unauthorized", "message": "User not found or inactive."}), 401

    body = request.get_json(silent=True) or {}
    name = body.get("name", "").strip()
    if not name:
        return jsonify({"error": "validation_error", "message": "name is required."}), 400

    try:
        share_value = Decimal(str(body.get("share_value", "")))
        if share_value <= 0:
            raise ValueError()
    except (ValueError, InvalidOperation):
        return jsonify({"error": "validation_error", "message": "share_value must be a positive number."}), 400

    try:
        monthly_contribution = Decimal(str(body.get("monthly_contribution", "")))
        if monthly_contribution < 0:
            raise ValueError()
    except (ValueError, InvalidOperation):
        return jsonify({"error": "validation_error", "message": "monthly_contribution must be a non-negative number."}), 400

    # Optional constitutional fields
    max_shares_per_meeting = body.get("max_shares_per_meeting", 5)
    try:
        max_shares_per_meeting = int(max_shares_per_meeting)
        if max_shares_per_meeting <= 0:
            raise ValueError()
    except ValueError:
        return jsonify({"error": "validation_error", "message": "max_shares_per_meeting must be a positive integer."}), 400

    interest_rate = body.get("interest_rate", 10.00)
    try:
        interest_rate = Decimal(str(interest_rate))
        if interest_rate < 0 or interest_rate > 100:
            raise ValueError()
    except (ValueError, InvalidOperation):
        return jsonify({"error": "validation_error", "message": "interest_rate must be between 0 and 100."}), 400

    interest_calc_type_str = body.get("interest_calculation_type", InterestType.SIMPLE_INTEREST.value)
    try:
        interest_calculation_type = InterestType(interest_calc_type_str)
    except ValueError:
        return jsonify({
            "error": "validation_error",
            "message": f"Invalid interest_calculation_type. Allowed: {[e.value for e in InterestType]}"
        }), 400

    disbursement_threshold = body.get("disbursement_threshold", 500000.00)
    try:
        disbursement_threshold = Decimal(str(disbursement_threshold))
        if disbursement_threshold < 0:
            raise ValueError()
    except (ValueError, InvalidOperation):
        return jsonify({"error": "validation_error", "message": "disbursement_threshold must be a non-negative number."}), 400

    social_fund_monthly_levy = body.get("social_fund_monthly_levy", 5000.00)
    try:
        social_fund_monthly_levy = Decimal(str(social_fund_monthly_levy))
        if social_fund_monthly_levy < 0:
            raise ValueError()
    except (ValueError, InvalidOperation):
        return jsonify({"error": "validation_error", "message": "social_fund_monthly_levy must be a non-negative number."}), 400

    social_fund_max_per_incident = body.get("social_fund_max_per_incident", 200000.00)
    try:
        social_fund_max_per_incident = Decimal(str(social_fund_max_per_incident))
        if social_fund_max_per_incident < 0:
            raise ValueError()
    except (ValueError, InvalidOperation):
        return jsonify({"error": "validation_error", "message": "social_fund_max_per_incident must be a non-negative number."}), 400

    social_fund_eligibility_months = body.get("social_fund_eligibility_months", 6)
    try:
        social_fund_eligibility_months = int(social_fund_eligibility_months)
        if social_fund_eligibility_months < 0:
            raise ValueError()
    except ValueError:
        return jsonify({"error": "validation_error", "message": "social_fund_eligibility_months must be a non-negative integer."}), 400

    # Auto generate group join code
    code = _generate_unique_code()

    # Create Group
    group = Group(
        name=name,
        code=code,
        description=body.get("description", "").strip() or None,
        location=body.get("location", "").strip() or None,
        share_value=share_value,
        monthly_contribution=monthly_contribution,
        max_shares_per_meeting=max_shares_per_meeting,
        interest_rate=interest_rate,
        interest_calculation_type=interest_calculation_type,
        disbursement_threshold=disbursement_threshold,
        social_fund_monthly_levy=social_fund_monthly_levy,
        social_fund_max_per_incident=social_fund_max_per_incident,
        social_fund_eligibility_months=social_fund_eligibility_months,
        is_active=True,
    )
    db.session.add(group)
    db.session.flush()  # Populates group.group_id

    # Automatically register creator as CHAIRPERSON
    member = GroupMember(
        group_id=group.group_id,
        user_id=user.user_id,
        role=UserRole.CHAIRPERSON,
        membership_number=f"{code}-001",
        is_active=True,
        is_guarantor=True,
    )
    db.session.add(member)
    db.session.commit()

    logger.info("VICOBA group created: %s (%s) by user %s", name, code, user.user_id)

    return jsonify({
        "message": "VICOBA group created successfully.",
        "group": {
            "group_id": str(group.group_id),
            "name": group.name,
            "code": group.code,
            "description": group.description,
            "location": group.location,
            "share_value": str(group.share_value),
            "monthly_contribution": str(group.monthly_contribution),
            "max_shares_per_meeting": group.max_shares_per_meeting,
            "interest_rate": str(group.interest_rate),
            "interest_calculation_type": group.interest_calculation_type.value,
            "disbursement_threshold": str(group.disbursement_threshold),
            "is_active": group.is_active,
        },
        "membership": {
            "role": member.role.value,
            "membership_number": member.membership_number,
        }
    }), 201


# ---------------------------------------------------------------------------
# GET /api/groups/lookup
# ---------------------------------------------------------------------------
@bp.get("/lookup")
def lookup_group():
    """
    GET /api/groups/lookup?code=<code>
    Public endpoint for prospective members to find a group.
    """
    code = request.args.get("code", "").strip()
    if not code:
        return jsonify({"error": "validation_error", "message": "code query parameter is required."}), 400

    group = db.session.execute(
        db.select(Group).filter_by(code=code)
    ).scalar_one_or_none()

    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Active group with that code not found."}), 404

    return jsonify({
        "group_id": str(group.group_id),
        "name": group.name,
        "code": group.code,
        "description": group.description,
        "location": group.location,
        "country": group.country,
        "share_value": str(group.share_value),
        "is_active": group.is_active,
    }), 200


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/summary
# ---------------------------------------------------------------------------
@bp.get("/<uuid:group_id>/summary")
@require_group_access
def group_summary(group_id):
    """
    GET /api/groups/<group_id>/summary
    Aggregated dashboard indicators for the group.
    """
    # 1. Cash Balance: Latest FinancialTransaction's running_balance
    latest_tx = db.session.execute(
        db.select(FinancialTransaction)
        .filter_by(group_id=group_id)
        .order_by(FinancialTransaction.created_at.desc(), FinancialTransaction.transaction_id.desc())
        .limit(1)
    ).scalar_one_or_none()

    cash_balance = latest_tx.running_balance if latest_tx else Decimal("0.00")

    # 2. Active Loans: Sum of outstanding_balance for active/overdue loans
    active_loans = db.session.execute(
        db.select(db.func.sum(Loan.outstanding_balance))
        .filter(Loan.group_id == group_id, Loan.status.in_([LoanStatus.ACTIVE, LoanStatus.OVERDUE]))
    ).scalar() or Decimal("0.00")

    # 3. Total Pool Capital Value = Cash Balance + Active Loans
    total_pool_capital = cash_balance + active_loans

    # 4. NPL Ratio = (Overdue Loans / Active Loans) * 100
    overdue_loans = db.session.execute(
        db.select(db.func.sum(Loan.outstanding_balance))
        .filter(Loan.group_id == group_id, Loan.status == LoanStatus.OVERDUE)
    ).scalar() or Decimal("0.00")

    npl_ratio = Decimal("0.00")
    if active_loans > 0:
        npl_ratio = (overdue_loans / active_loans) * Decimal("100.00")

    return jsonify({
        "group_id":              str(group_id),
        "cash_balance":          str(cash_balance),
        "cash_available":        str(cash_balance),   # alias for frontend Group.cashAvailable
        "active_loans":          str(active_loans),
        "total_pool_capital_value": str(total_pool_capital),
        "npl_ratio":             str(npl_ratio.quantize(Decimal("0.01"))),
    }), 200


# ---------------------------------------------------------------------------
# PATCH /api/groups/<group_id>/settings
# ---------------------------------------------------------------------------
@bp.patch("/<uuid:group_id>/settings")
@jwt_required()
@require_role("CHAIRPERSON")
def update_settings(group_id):
    """
    PATCH /api/groups/<group_id>/settings
    Modify group settings, restricted to group Chairperson.
    """
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    body = request.get_json(silent=True) or {}

    if "name" in body:
        name = body["name"].strip()
        if not name:
            return jsonify({"error": "validation_error", "message": "name cannot be empty."}), 400
        group.name = name

    if "description" in body:
        group.description = body["description"].strip() or None

    if "location" in body:
        group.location = body["location"].strip() or None

    if "share_value" in body:
        try:
            val = Decimal(str(body["share_value"]))
            if val <= 0:
                raise ValueError()
            group.share_value = val
        except (ValueError, InvalidOperation):
            return jsonify({"error": "validation_error", "message": "share_value must be a positive number."}), 400

    if "monthly_contribution" in body:
        try:
            val = Decimal(str(body["monthly_contribution"]))
            if val < 0:
                raise ValueError()
            group.monthly_contribution = val
        except (ValueError, InvalidOperation):
            return jsonify({"error": "validation_error", "message": "monthly_contribution must be a non-negative number."}), 400

    if "max_shares_per_meeting" in body:
        try:
            val = int(body["max_shares_per_meeting"])
            if val <= 0:
                raise ValueError()
            group.max_shares_per_meeting = val
        except ValueError:
            return jsonify({"error": "validation_error", "message": "max_shares_per_meeting must be a positive integer."}), 400

    if "interest_rate" in body:
        try:
            val = Decimal(str(body["interest_rate"]))
            if val < 0 or val > 100:
                raise ValueError()
            group.interest_rate = val
        except (ValueError, InvalidOperation):
            return jsonify({"error": "validation_error", "message": "interest_rate must be between 0 and 100."}), 400

    if "interest_calculation_type" in body:
        try:
            group.interest_calculation_type = InterestType(body["interest_calculation_type"])
        except ValueError:
            return jsonify({
                "error": "validation_error",
                "message": f"Invalid interest_calculation_type. Allowed: {[e.value for e in InterestType]}"
            }), 400

    if "disbursement_threshold" in body:
        try:
            val = Decimal(str(body["disbursement_threshold"]))
            if val < 0:
                raise ValueError()
            group.disbursement_threshold = val
        except (ValueError, InvalidOperation):
            return jsonify({"error": "validation_error", "message": "disbursement_threshold must be a non-negative number."}), 400

    if "social_fund_monthly_levy" in body:
        try:
            val = Decimal(str(body["social_fund_monthly_levy"]))
            if val < 0:
                raise ValueError()
            group.social_fund_monthly_levy = val
        except (ValueError, InvalidOperation):
            return jsonify({"error": "validation_error", "message": "social_fund_monthly_levy must be a non-negative number."}), 400

    if "social_fund_max_per_incident" in body:
        try:
            val = Decimal(str(body["social_fund_max_per_incident"]))
            if val < 0:
                raise ValueError()
            group.social_fund_max_per_incident = val
        except (ValueError, InvalidOperation):
            return jsonify({"error": "validation_error", "message": "social_fund_max_per_incident must be a non-negative number."}), 400

    if "social_fund_eligibility_months" in body:
        try:
            val = int(body["social_fund_eligibility_months"])
            if val < 0:
                raise ValueError()
            group.social_fund_eligibility_months = val
        except ValueError:
            return jsonify({"error": "validation_error", "message": "social_fund_eligibility_months must be a non-negative integer."}), 400

    if "is_active" in body:
        # Check type
        if not isinstance(body["is_active"], bool):
            return jsonify({"error": "validation_error", "message": "is_active must be a boolean."}), 400
        group.is_active = body["is_active"]

    db.session.commit()
    logger.info("VICOBA group settings updated for group %s by chairperson %s", group_id, get_jwt_identity())

    return jsonify({
        "message": "Group settings updated successfully.",
        "group": {
            "group_id": str(group.group_id),
            "name": group.name,
            "code": group.code,
            "description": group.description,
            "location": group.location,
            "share_value": str(group.share_value),
            "monthly_contribution": str(group.monthly_contribution),
            "max_shares_per_meeting": group.max_shares_per_meeting,
            "interest_rate": str(group.interest_rate),
            "interest_calculation_type": group.interest_calculation_type.value,
            "disbursement_threshold": str(group.disbursement_threshold),
            "is_active": group.is_active,
        }
    }), 200
