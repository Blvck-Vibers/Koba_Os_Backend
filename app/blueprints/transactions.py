"""
blueprints/transactions.py — Savings & Ledger Blueprint
--------------------------------------------------------
Provides routes for group-level financial transactions:

  POST /api/groups/<id>/transactions/shares
      Record a share purchase for a member (TREASURER).
      Enforces max_shares_per_meeting ceiling per-request.
      Computes amount = share_count * group.share_value.

  POST /api/groups/<id>/transactions/social-fund
      Record a social fund levy collection for a member (TREASURER).
      Defaults to group.social_fund_monthly_levy; allows partial overrides.

  GET  /api/groups/<id>/transactions
      Paginated, filterable group ledger statement (any active member).
      Filters: type, user_id, date_from, date_to. Cap: per_page <= 100.

  GET  /api/groups/<id>/members/<user_id>/savings
      Member savings summary: net share savings, shares owned, social fund
      contributions. Restricted to self OR SECRETARY/CHAIRPERSON/TREASURER.

All write endpoints delegate to services/ledger.py for:
  - Pessimistic SELECT FOR UPDATE group-row locking
  - Directional running_balance computation
  - Duplicate aggregator_reference → 409 Conflict
"""

import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from uuid import UUID

from flask import Blueprint, g, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required
from sqlalchemy import func

from app.extensions import db
from app.models.financial_transaction import (
    FinancialTransaction,
    PaymentMethod,
    TransactionType,
)
from app.models.group import Group
from app.models.group_member import GroupMember
from app.models.user import User
from app.services.ledger import DuplicateReferenceError, InsufficientBalanceError, record_transaction
from app.utils.rbac import require_group_access, require_role

logger = logging.getLogger(__name__)

bp = Blueprint(
    "transactions",
    __name__,
    url_prefix="/api/groups/<uuid:group_id>",
)

_MAX_PER_PAGE = 100


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_decimal(value, field_name: str) -> Decimal:
    try:
        d = Decimal(str(value))
        if d <= 0:
            raise ValueError
        return d
    except (InvalidOperation, ValueError):
        raise ValueError(f"'{field_name}' must be a positive number.")


def _parse_int(value, field_name: str) -> int:
    try:
        i = int(value)
        if i <= 0:
            raise ValueError
        return i
    except (ValueError, TypeError):
        raise ValueError(f"'{field_name}' must be a positive integer.")


def _tx_to_dict(tx: FinancialTransaction, user_name: str | None = None) -> dict:
    return {
        "transaction_id": str(tx.transaction_id),
        "user_id": str(tx.user_id) if tx.user_id else None,
        "user_name": user_name,
        "transaction_type": tx.transaction_type.value,
        "amount": str(tx.amount),
        "payment_method": tx.payment_method.value if tx.payment_method else None,
        "source_wallet": tx.source_wallet,
        "aggregator_reference": tx.aggregator_reference,
        "description": tx.description,
        "category": tx.category,
        "running_balance": str(tx.running_balance) if tx.running_balance is not None else None,
        "created_at": tx.created_at.isoformat() if tx.created_at else None,
    }


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/transactions/shares
# ---------------------------------------------------------------------------

@bp.post("/transactions/shares")
@bp.post("/shares/buy")
@jwt_required()
@require_role("TREASURER", "SECRETARY", "CHAIRPERSON")
def purchase_shares(group_id):
    """
    Record a share purchase transaction for a group member.

    Role: TREASURER or SECRETARY
    Body:
        user_id          (str, required)  — member UUID purchasing shares
        share_count      (int, required)  — number of shares (>= 1, <= max_shares_per_meeting)
        payment_method   (str, required)  — CASH | MOBILE_MONEY | BANK
        source_wallet    (str, optional)  — wallet name for MOBILE_MONEY payments
        aggregator_reference (str, opt)  — Selcom/Beem unique reference
        description      (str, optional) — custom ledger description
    """
    body = request.get_json(silent=True) or {}

    # --- Validate required fields ---
    errors = {}

    # user_id
    raw_uid = body.get("user_id")
    if not raw_uid:
        errors["user_id"] = "Required."
    else:
        try:
            member_user_id = UUID(str(raw_uid))
        except ValueError:
            errors["user_id"] = "Must be a valid UUID."

    # share_count
    raw_count = body.get("share_count")
    if raw_count is None:
        errors["share_count"] = "Required."
    else:
        try:
            share_count = _parse_int(raw_count, "share_count")
        except ValueError as exc:
            errors["share_count"] = str(exc)

    # payment_method
    raw_pm = body.get("payment_method", "").upper()
    try:
        payment_method = PaymentMethod(raw_pm)
    except ValueError:
        errors["payment_method"] = f"Must be one of: {[e.value for e in PaymentMethod]}."

    if errors:
        return jsonify({"error": "validation_error", "fields": errors}), 400

    # --- Load group ---
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    # --- Enforce max_shares_per_meeting ceiling (Option A: per-request) ---
    if share_count > group.max_shares_per_meeting:
        return jsonify({
            "error": "validation_error",
            "message": (
                f"share_count ({share_count}) exceeds this group's "
                f"max_shares_per_meeting ({group.max_shares_per_meeting})."
            ),
        }), 400

    # --- Verify member belongs to this group and is active ---
    membership: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(user_id=member_user_id, group_id=group_id)
    ).scalar_one_or_none()

    if not membership or not membership.is_active:
        return jsonify({
            "error": "validation_error",
            "message": "The specified user is not an active member of this group.",
        }), 400

    # --- Compute total ---
    amount = Decimal(str(group.share_value)) * share_count

    recorded_by_id = UUID(get_jwt_identity())

    # --- Delegate to ledger service ---
    try:
        tx = record_transaction(
            group_id=group_id,
            transaction_type=TransactionType.SHARE_PURCHASE,
            amount=amount,
            recorded_by=recorded_by_id,
            user_id=member_user_id,
            payment_method=payment_method,
            source_wallet=body.get("source_wallet"),
            aggregator_reference=body.get("aggregator_reference") or None,
            description=body.get("description") or f"Share purchase — {share_count} share(s)",
            category="Contribution",
        )
        db.session.commit()
    except DuplicateReferenceError:
        return jsonify({
            "error": "conflict",
            "message": f"aggregator_reference '{body.get('aggregator_reference')}' already exists in the ledger.",
        }), 409
    except InsufficientBalanceError as exc:
        return jsonify({"error": "insufficient_balance", "message": str(exc)}), 422
    except ValueError as exc:
        return jsonify({"error": "validation_error", "message": str(exc)}), 400

    return jsonify({
        "transaction_id": str(tx.transaction_id),
        "user_id": str(tx.user_id),
        "transaction_type": tx.transaction_type.value,
        "share_count": share_count,
        "share_value": str(group.share_value),
        "amount": str(tx.amount),
        "payment_method": tx.payment_method.value if tx.payment_method else None,
        "aggregator_reference": tx.aggregator_reference,
        "running_balance": str(tx.running_balance),
        "created_at": tx.created_at.isoformat() if tx.created_at else None,
    }), 201


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/transactions/social-fund
# ---------------------------------------------------------------------------

@bp.post("/transactions/social-fund")
@jwt_required()
@require_role("TREASURER")
def record_social_fund_levy(group_id):
    """
    Record a social fund levy collection from a group member.

    Role: TREASURER
    Body:
        user_id          (str, required)  — member UUID paying the levy
        amount           (Decimal, opt)   — levy amount; defaults to group.social_fund_monthly_levy
        payment_method   (str, required)  — CASH | MOBILE_MONEY | BANK
        source_wallet    (str, optional)
        aggregator_reference (str, opt)
        description      (str, optional)
    """
    body = request.get_json(silent=True) or {}

    errors = {}

    # user_id
    raw_uid = body.get("user_id")
    if not raw_uid:
        errors["user_id"] = "Required."
    else:
        try:
            member_user_id = UUID(str(raw_uid))
        except ValueError:
            errors["user_id"] = "Must be a valid UUID."

    # payment_method
    raw_pm = body.get("payment_method", "").upper()
    try:
        payment_method = PaymentMethod(raw_pm)
    except ValueError:
        errors["payment_method"] = f"Must be one of: {[e.value for e in PaymentMethod]}."

    if errors:
        return jsonify({"error": "validation_error", "fields": errors}), 400

    # --- Load group ---
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    # --- Resolve amount (default to group levy; allow partial override) ---
    raw_amount = body.get("amount")
    if raw_amount is not None:
        try:
            amount = _parse_decimal(raw_amount, "amount")
        except ValueError as exc:
            return jsonify({"error": "validation_error", "message": str(exc)}), 400

        levy_ceiling = Decimal(str(group.social_fund_monthly_levy))
        if amount > levy_ceiling:
            return jsonify({
                "error": "validation_error",
                "message": (
                    f"amount ({amount}) exceeds this group's social_fund_monthly_levy "
                    f"({levy_ceiling}). Override amount must not exceed the configured levy."
                ),
            }), 400
    else:
        amount = Decimal(str(group.social_fund_monthly_levy))

    # --- Verify member belongs to this group ---
    membership: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(user_id=member_user_id, group_id=group_id)
    ).scalar_one_or_none()

    if not membership or not membership.is_active:
        return jsonify({
            "error": "validation_error",
            "message": "The specified user is not an active member of this group.",
        }), 400

    if membership.kyc_completed_at is None:
        return jsonify({
            "error": "validation_error",
            "message": "Member KYC has not been completed. Cannot record transactions.",
        }), 400

    recorded_by_id = UUID(get_jwt_identity())

    try:
        tx = record_transaction(
            group_id=group_id,
            transaction_type=TransactionType.SOCIAL_FUND,
            amount=amount,
            recorded_by=recorded_by_id,
            user_id=member_user_id,
            payment_method=payment_method,
            source_wallet=body.get("source_wallet"),
            aggregator_reference=body.get("aggregator_reference") or None,
            description=body.get("description") or "Social fund levy contribution",
            category="Social Fund",
        )
        db.session.commit()
    except DuplicateReferenceError:
        return jsonify({
            "error": "conflict",
            "message": f"aggregator_reference '{body.get('aggregator_reference')}' already exists in the ledger.",
        }), 409
    except ValueError as exc:
        return jsonify({"error": "validation_error", "message": str(exc)}), 400

    return jsonify({
        "transaction_id": str(tx.transaction_id),
        "user_id": str(tx.user_id),
        "transaction_type": tx.transaction_type.value,
        "amount": str(tx.amount),
        "payment_method": tx.payment_method.value if tx.payment_method else None,
        "aggregator_reference": tx.aggregator_reference,
        "running_balance": str(tx.running_balance),
        "created_at": tx.created_at.isoformat() if tx.created_at else None,
    }), 201


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/transactions
# ---------------------------------------------------------------------------

@bp.get("/transactions")
@jwt_required()
@require_group_access
def list_transactions(group_id):
    """
    Paginated, filterable group ledger statement.

    Role: Any active group member.
    Query params:
        page        (int, default 1)
        per_page    (int, default 20, max 100)
        type        (str) — filter by TransactionType enum value
        user_id     (str) — filter by member UUID
        date_from   (ISO date YYYY-MM-DD)
        date_to     (ISO date YYYY-MM-DD)
    """
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    # --- Pagination ---
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (ValueError, TypeError):
        page = 1

    try:
        per_page = min(_MAX_PER_PAGE, max(1, int(request.args.get("per_page", 20))))
    except (ValueError, TypeError):
        per_page = 20

    # --- Build base query ---
    q = db.select(FinancialTransaction).filter_by(group_id=group_id)

    # --- Filter: transaction type ---
    raw_type = request.args.get("type")
    if raw_type:
        try:
            tx_type = TransactionType(raw_type.upper())
            q = q.filter(FinancialTransaction.transaction_type == tx_type)
        except ValueError:
            return jsonify({
                "error": "validation_error",
                "message": f"Invalid type filter. Valid values: {[e.value for e in TransactionType]}",
            }), 400

    # --- Filter: user_id ---
    raw_uid = request.args.get("user_id")
    if raw_uid:
        try:
            uid = UUID(raw_uid)
            q = q.filter(FinancialTransaction.user_id == uid)
        except ValueError:
            return jsonify({"error": "validation_error", "message": "Invalid user_id format."}), 400

    # --- Filter: date_from ---
    raw_from = request.args.get("date_from")
    if raw_from:
        try:
            dt_from = datetime.strptime(raw_from, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            q = q.filter(FinancialTransaction.created_at >= dt_from)
        except ValueError:
            return jsonify({"error": "validation_error", "message": "date_from must be YYYY-MM-DD."}), 400

    # --- Filter: date_to ---
    raw_to = request.args.get("date_to")
    if raw_to:
        try:
            dt_to = datetime.strptime(raw_to, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, tzinfo=timezone.utc
            )
            q = q.filter(FinancialTransaction.created_at <= dt_to)
        except ValueError:
            return jsonify({"error": "validation_error", "message": "date_to must be YYYY-MM-DD."}), 400

    # --- Total count ---
    total: int = db.session.execute(
        db.select(func.count()).select_from(q.subquery())
    ).scalar_one()

    # --- Paginated results ---
    rows = db.session.execute(
        q.order_by(FinancialTransaction.created_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    ).scalars().all()

    # Bulk-fetch user names to avoid N+1
    user_ids = {tx.user_id for tx in rows if tx.user_id}
    user_names: dict[UUID, str] = {}
    if user_ids:
        users = db.session.execute(
            db.select(User).where(User.user_id.in_(user_ids))
        ).scalars().all()
        user_names = {u.user_id: u.full_name for u in users}

    return jsonify({
        "transactions": [_tx_to_dict(tx, user_names.get(tx.user_id)) for tx in rows],
        "total": total,
        "page": page,
        "pages": max(1, -(-total // per_page)),   # ceiling division
        "per_page": per_page,
    }), 200


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/members/<user_id>/savings
# ---------------------------------------------------------------------------

@bp.get("/members/<uuid:target_user_id>/savings")
@jwt_required()
def member_savings_summary(group_id, target_user_id):
    """
    Member savings summary — net shares, share value, social fund total.

    Access:
        - The member themselves (self)
        - SECRETARY, CHAIRPERSON, or TREASURER of the same group

    Returns:
        share_value:               group.share_value (TZS per share)
        gross_share_purchases:     SUM of all SHARE_PURCHASE amounts
        reversals:                 SUM of REVERSAL amounts that offset share purchases
        net_savings:               gross_share_purchases - reversals
        shares_owned:              net_savings / share_value (integer)
        social_fund_contributions: SUM of all SOCIAL_FUND amounts
        total_contributions:       net_savings + social_fund_contributions
    """
    # --- Resolve the caller ---
    caller_id = UUID(get_jwt_identity())
    caller: User | None = db.session.get(User, caller_id)
    if not caller or not caller.is_active:
        return jsonify({"error": "unauthorized", "message": "Valid JWT required."}), 401

    # --- Load group ---
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    # --- Verify target member belongs to the group ---
    target_membership: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(user_id=target_user_id, group_id=group_id)
    ).scalar_one_or_none()

    if not target_membership or not target_membership.is_active:
        return jsonify({
            "error": "not_found",
            "message": "Member not found in this group.",
        }), 404

    # --- Access control: self OR privileged role in same group ---
    is_self = (caller_id == target_user_id)
    if not is_self and not caller.is_platform_admin:
        caller_membership: GroupMember | None = db.session.execute(
            db.select(GroupMember).filter_by(user_id=caller_id, group_id=group_id)
        ).scalar_one_or_none()

        privileged_roles = {"SECRETARY", "CHAIRPERSON", "TREASURER"}
        if (
            not caller_membership
            or not caller_membership.is_active
            or caller_membership.role.value not in privileged_roles
        ):
            return jsonify({
                "error": "forbidden",
                "message": "Access restricted to self or group SECRETARY / CHAIRPERSON / TREASURER.",
            }), 403

    # --- Aggregate: gross share purchases ---
    gross_purchases: Decimal = db.session.execute(
        db.select(func.coalesce(func.sum(FinancialTransaction.amount), 0))
        .filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.user_id == target_user_id,
            FinancialTransaction.transaction_type == TransactionType.SHARE_PURCHASE,
        )
    ).scalar_one()
    gross_purchases = Decimal(str(gross_purchases))

    # --- Aggregate: reversals that offset share purchases ---
    # A REVERSAL row's reversal_of points to the original tx_id.
    # We find REVERSALs whose reversal_of is a SHARE_PURCHASE for this member.
    reversal_subq = (
        db.select(FinancialTransaction.transaction_id)
        .filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.user_id == target_user_id,
            FinancialTransaction.transaction_type == TransactionType.SHARE_PURCHASE,
        )
    ).subquery()

    reversals: Decimal = db.session.execute(
        db.select(func.coalesce(func.sum(FinancialTransaction.amount), 0))
        .filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.user_id == target_user_id,
            FinancialTransaction.transaction_type == TransactionType.REVERSAL,
            FinancialTransaction.reversal_of.in_(
                db.select(reversal_subq.c.transaction_id)
            ),
        )
    ).scalar_one()
    reversals = Decimal(str(reversals))

    # --- Aggregate: social fund contributions ---
    social_fund_total: Decimal = db.session.execute(
        db.select(func.coalesce(func.sum(FinancialTransaction.amount), 0))
        .filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.user_id == target_user_id,
            FinancialTransaction.transaction_type == TransactionType.SOCIAL_FUND,
        )
    ).scalar_one()
    social_fund_total = Decimal(str(social_fund_total))

    # --- Compute derived fields ---
    share_value = Decimal(str(group.share_value))
    net_savings = gross_purchases - reversals
    shares_owned = int(net_savings / share_value) if share_value > 0 else 0
    total_contributions = net_savings + social_fund_total

    target_user: User | None = db.session.get(User, target_user_id)

    return jsonify({
        "user_id": str(target_user_id),
        "user_name": target_user.full_name if target_user else None,
        "group_id": str(group_id),
        "share_value": str(share_value),
        "gross_share_purchases": str(gross_purchases),
        "reversals": str(reversals),
        "net_savings": str(net_savings),
        "shares_owned": shares_owned,
        "social_fund_contributions": str(social_fund_total),
        "total_contributions": str(total_contributions),
    }), 200
