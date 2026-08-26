"""
blueprints/share_out.py — End-of-Cycle Share-Out Engine Blueprint
-------------------------------------------------------------------
Provides routes for previewing dividend entitlements, executing cycle payouts,
and viewing past share-out statements.

Routes:
  GET  /api/groups/<group_id>/share-out/preview
      Calculate and preview end-of-cycle dividend distribution, value per share,
      and per-member payout breakdown with loan/fine liability netting.
      Guarded by @require_role('CHAIRPERSON', 'TREASURER', 'SECRETARY').

  POST /api/groups/<group_id>/share-out/execute
      Execute the share-out payout distribution and liability offsets.
      Records EXPENSE outflow entries in the ledger.
      Guarded by @require_role('CHAIRPERSON', 'TREASURER').

  GET  /api/groups/<group_id>/share-out/history
      Query historical share-out distribution statements and transaction records.
      Guarded by @require_group_access.
"""

import logging
from decimal import Decimal
from uuid import UUID

from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required
from sqlalchemy import func

from app.extensions import db, limiter
from app.models.financial_transaction import (
    FinancialTransaction,
    PaymentMethod,
    TransactionType,
)
from app.models.group import Group
from app.models.user import User
from app.services.ledger import (
    DuplicateReferenceError,
    InsufficientBalanceError,
)
from app.services.share_out_engine import (
    ShareOutError,
    execute_share_out,
    preview_share_out,
)
from app.utils.rbac import require_group_access, require_role

logger = logging.getLogger(__name__)

bp = Blueprint("share_out", __name__, url_prefix="/api/groups/<uuid:group_id>/share-out")

_MAX_PER_PAGE = 100


def _parse_payment_method(raw: str, errors: dict, field: str = "payment_method") -> PaymentMethod | None:
    try:
        return PaymentMethod(raw.upper())
    except (ValueError, AttributeError):
        errors[field] = f"Must be one of: {[e.value for e in PaymentMethod]}."
        return None


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/share-out/preview — Preview Share-Out
# ---------------------------------------------------------------------------

@bp.get("/preview")
@bp.get("/simulation")
@jwt_required()
@require_role("CHAIRPERSON", "TREASURER", "SECRETARY")
def get_share_out_preview(group_id):
    """
    Preview the end-of-cycle financial position and member payout breakdown.

    Role: CHAIRPERSON, TREASURER, or SECRETARY.
    """
    try:
        data = preview_share_out(group_id)
        return jsonify(data), 200
    except ShareOutError as exc:
        return jsonify({"error": "share_out_error", "message": str(exc)}), 400


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/share-out/execute — Execute Share-Out
# ---------------------------------------------------------------------------

@bp.post("/execute")
@limiter.limit("5 per minute")
@jwt_required()
@require_role("CHAIRPERSON", "TREASURER")
def run_share_out_execution(group_id):
    """
    Execute the end-of-cycle share-out distribution.

    Role: CHAIRPERSON or TREASURER.
    Body:
        payment_method        (str, optional — defaults to CASH)
        settle_liabilities    (bool, optional — defaults to True)
        source_wallet         (str, optional)
        aggregator_reference  (str, optional)
        notes                 (str, optional)
    """
    body = request.get_json(silent=True) or {}
    caller_id = UUID(get_jwt_identity())
    errors = {}

    raw_pm = body.get("payment_method", "CASH")
    pm = _parse_payment_method(raw_pm, errors)

    settle_liabilities = bool(body.get("settle_liabilities", True))

    if errors:
        return jsonify({"error": "validation_error", "fields": errors}), 400

    try:
        result = execute_share_out(
            group_id=group_id,
            executor_id=caller_id,
            payment_method=pm,
            settle_liabilities=settle_liabilities,
            source_wallet=body.get("source_wallet"),
            aggregator_reference=body.get("aggregator_reference"),
            notes=body.get("notes"),
        )
        return jsonify(result), 200
    except ShareOutError as exc:
        return jsonify({"error": "share_out_error", "message": str(exc)}), 400
    except InsufficientBalanceError as exc:
        return jsonify({"error": "insufficient_liquidity", "message": str(exc)}), 422
    except DuplicateReferenceError:
        return jsonify({
            "error": "conflict",
            "message": f"aggregator_reference '{body.get('aggregator_reference')}' already exists.",
        }), 409


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/share-out/history — Share-Out History
# ---------------------------------------------------------------------------

@bp.get("/history")
@jwt_required()
@require_group_access
def get_share_out_history(group_id):
    """
    Retrieve historical share-out distribution statements for the group.

    Role: any active group member.
    Query params:
        page        (int, default 1)
        per_page    (int, default 20, max 100)
    """
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    try:
        page = max(1, int(request.args.get("page", 1)))
    except (ValueError, TypeError):
        page = 1

    try:
        per_page = min(_MAX_PER_PAGE, max(1, int(request.args.get("per_page", 20))))
    except (ValueError, TypeError):
        per_page = 20

    q = db.select(FinancialTransaction).filter(
        FinancialTransaction.group_id == group_id,
        FinancialTransaction.category == "Share-Out Distribution",
        FinancialTransaction.transaction_type == TransactionType.EXPENSE,
    )

    total: int = db.session.execute(
        db.select(func.count()).select_from(q.subquery())
    ).scalar_one()

    rows: list[FinancialTransaction] = db.session.execute(
        q.order_by(FinancialTransaction.created_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    ).scalars().all()

    # Load member names
    user_ids = {r.user_id for r in rows if r.user_id}
    user_map = {}
    if user_ids:
        users = db.session.execute(
            db.select(User).where(User.user_id.in_(user_ids))
        ).scalars().all()
        user_map = {u.user_id: u.full_name for u in users}

    total_distributed: Decimal = db.session.execute(
        db.select(func.coalesce(func.sum(FinancialTransaction.amount), 0)).filter(
            FinancialTransaction.group_id == group_id,
            FinancialTransaction.category == "Share-Out Distribution",
            FinancialTransaction.transaction_type == TransactionType.EXPENSE,
        )
    ).scalar_one()

    return jsonify({
        "summary": {
            "total_share_out_distributed": str(total_distributed),
            "total_payout_transactions": total,
        },
        "transactions": [
            {
                "transaction_id": str(r.transaction_id),
                "member_id": str(r.user_id) if r.user_id else None,
                "member_name": user_map.get(r.user_id),
                "amount": str(r.amount),
                "payment_method": r.payment_method.value if r.payment_method else None,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "description": r.description,
            }
            for r in rows
        ],
        "total": total,
        "page": page,
        "pages": max(1, -(-total // per_page)),
        "per_page": per_page,
    }), 200
