"""
blueprints/fines.py — Fines & Penalties Engine Blueprint
---------------------------------------------------------
Provides routes for assessing, paying, waiving, and querying member fines.

Routes:
  POST /api/groups/<group_id>/fines
      Issue a fine (manual or meeting/loan linked).
      Default amounts applied by fine_type if amount omitted.
      Guarded by @require_role('CHAIRPERSON', 'SECRETARY', 'TREASURER').

  POST /api/groups/<group_id>/fines/<fine_id>/pay
      Process fine payment (PENDING → PAID).
      Records a FINE_PAYMENT transaction via services/ledger.py.
      Guarded by @require_role('TREASURER', 'SECRETARY').

  POST /api/groups/<group_id>/fines/<fine_id>/waive
      Waive an outstanding fine (PENDING → WAIVED).
      Requires waiver reason. Rejects paid fines (409 Conflict).
      Guarded by @require_role('CHAIRPERSON').

  GET  /api/groups/<group_id>/fines
      Paginated fine listing filterable by member_id, meeting_id, status, fine_type.
      Guarded by @require_group_access.

  GET  /api/groups/<group_id>/fines/<fine_id>
      Full detail of a single fine record.
      Guarded by @require_group_access.
"""

import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from uuid import UUID

from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required
from sqlalchemy import func

from app.extensions import db
from app.models.financial_transaction import (
    FinancialTransaction,
    PaymentMethod,
    TransactionType,
)
from app.models.fine import Fine, FineStatus, FineType
from app.models.group import Group
from app.models.group_member import GroupMember
from app.models.loan import Loan
from app.models.meeting import Meeting
from app.models.user import User
from app.services.ledger import (
    DuplicateReferenceError,
    record_transaction,
)
from app.utils.rbac import require_group_access, require_role

logger = logging.getLogger(__name__)

bp = Blueprint("fines", __name__, url_prefix="/api/groups/<uuid:group_id>")

# Default fine amounts for Phase 1 (used when amount is not explicitly provided)
DEFAULT_FINE_AMOUNTS: dict[FineType, Decimal] = {
    FineType.LATE_ARRIVAL:   Decimal("2000.00"),
    FineType.ABSENCE:        Decimal("5000.00"),
    FineType.LATE_REPAYMENT: Decimal("5000.00"),
}

_MAX_PER_PAGE = 100


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_decimal(value, field: str) -> Decimal:
    try:
        d = Decimal(str(value))
        if d <= 0:
            raise ValueError
        return d
    except (InvalidOperation, ValueError):
        raise ValueError(f"'{field}' must be a positive number.")


def _parse_payment_method(raw: str, errors: dict, field: str = "payment_method") -> PaymentMethod | None:
    try:
        return PaymentMethod(raw.upper())
    except (ValueError, AttributeError):
        errors[field] = f"Must be one of: {[e.value for e in PaymentMethod]}."
        return None


def _fine_to_dict(
    fine: Fine,
    member_name: str | None = None,
    waived_by_name: str | None = None,
    payment_tx: FinancialTransaction | None = None,
) -> dict:
    d = {
        "fine_id": str(fine.fine_id),
        "group_id": str(fine.group_id),
        "member_id": str(fine.member_id),
        "member_name": member_name,
        "meeting_id": str(fine.meeting_id) if fine.meeting_id else None,
        "loan_id": str(fine.loan_id) if fine.loan_id else None,
        "fine_type": fine.fine_type.value,
        "amount": str(fine.amount),
        "reason": fine.reason,
        "status": fine.status.value,
        "paid_at": fine.paid_at.isoformat() if fine.paid_at else None,
        "waived_by": str(fine.waived_by) if fine.waived_by else None,
        "waived_by_name": waived_by_name,
        "waived_at": fine.waived_at.isoformat() if fine.waived_at else None,
        "created_at": fine.created_at.isoformat() if fine.created_at else None,
    }
    if payment_tx:
        d["payment_transaction"] = {
            "transaction_id": str(payment_tx.transaction_id),
            "amount": str(payment_tx.amount),
            "payment_method": payment_tx.payment_method.value if payment_tx.payment_method else None,
            "created_at": payment_tx.created_at.isoformat() if payment_tx.created_at else None,
        }
    return d


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/fines — Issue Fine
# ---------------------------------------------------------------------------

@bp.post("/fines")
@jwt_required()
@require_role("CHAIRPERSON", "SECRETARY", "TREASURER")
def issue_fine(group_id):
    """
    Issue a fine to an active group member.

    Body:
        member_id    (str, required)  — member UUID
        fine_type    (str, required)  — LATE_ARRIVAL | ABSENCE | LATE_REPAYMENT | CUSTOM
        amount       (decimal, optional) — if omitted, uses default rate for fine_type
        reason       (str, optional)  — required if fine_type is CUSTOM
        meeting_id   (str, optional)  — linked meeting UUID
        loan_id      (str, optional)  — linked loan UUID
    """
    body = request.get_json(silent=True) or {}
    caller_id = UUID(get_jwt_identity())
    errors = {}

    # Validate group
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    # member_id
    raw_uid = body.get("member_id")
    if not raw_uid:
        errors["member_id"] = "Required."
        member_id = None
    else:
        try:
            member_id = UUID(str(raw_uid))
        except (ValueError, TypeError):
            errors["member_id"] = "Must be a valid UUID."
            member_id = None

    # fine_type
    raw_type = body.get("fine_type", "").upper()
    try:
        fine_type = FineType(raw_type)
    except ValueError:
        errors["fine_type"] = f"Must be one of: {[e.value for e in FineType]}."
        fine_type = None

    # amount
    raw_amt = body.get("amount")
    amount = None
    if raw_amt is not None:
        try:
            amount = _parse_decimal(raw_amt, "amount")
        except ValueError as exc:
            errors["amount"] = str(exc)
    elif fine_type:
        if fine_type == FineType.CUSTOM:
            errors["amount"] = "Explicit amount is required for CUSTOM fine type."
        else:
            amount = DEFAULT_FINE_AMOUNTS.get(fine_type)

    # reason
    reason = body.get("reason", "").strip() or None
    if fine_type == FineType.CUSTOM and not reason:
        errors["reason"] = "Reason is required for CUSTOM fine type."

    # meeting_id
    raw_mid = body.get("meeting_id")
    meeting_id = None
    if raw_mid:
        try:
            meeting_id = UUID(str(raw_mid))
        except (ValueError, TypeError):
            errors["meeting_id"] = "Must be a valid UUID."

    # loan_id
    raw_lid = body.get("loan_id")
    loan_id = None
    if raw_lid:
        try:
            loan_id = UUID(str(raw_lid))
        except (ValueError, TypeError):
            errors["loan_id"] = "Must be a valid UUID."

    if errors:
        return jsonify({"error": "validation_error", "fields": errors}), 400

    # Verify target member is active in this group
    membership: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(user_id=member_id, group_id=group_id, is_active=True)
    ).scalar_one_or_none()
    if not membership:
        return jsonify({
            "error": "validation_error",
            "message": "The specified user is not an active member of this group.",
        }), 400

    # Verify meeting belongs to group if supplied
    if meeting_id:
        meeting: Meeting | None = db.session.execute(
            db.select(Meeting).filter_by(meeting_id=meeting_id, group_id=group_id)
        ).scalar_one_or_none()
        if not meeting:
            return jsonify({
                "error": "validation_error",
                "message": "Meeting not found in this group.",
            }), 404

        # Duplicate check: don't allow duplicate active fines for same meeting + member + type
        existing_fine: Fine | None = db.session.execute(
            db.select(Fine).filter(
                Fine.group_id == group_id,
                Fine.member_id == member_id,
                Fine.meeting_id == meeting_id,
                Fine.fine_type == fine_type,
                Fine.status.in_([FineStatus.PENDING, FineStatus.PAID]),
            )
        ).scalar_one_or_none()
        if existing_fine:
            return jsonify({
                "error": "conflict",
                "message": f"A {fine_type.value} fine has already been assessed for this member in this meeting.",
                "existing_fine_id": str(existing_fine.fine_id),
            }), 409

    # Verify loan belongs to group if supplied
    if loan_id:
        loan: Loan | None = db.session.execute(
            db.select(Loan).filter_by(loan_id=loan_id, group_id=group_id)
        ).scalar_one_or_none()
        if not loan:
            return jsonify({
                "error": "validation_error",
                "message": "Loan not found in this group.",
            }), 404

    # Create Fine row
    fine = Fine(
        group_id=group_id,
        member_id=member_id,
        meeting_id=meeting_id,
        loan_id=loan_id,
        fine_type=fine_type,
        amount=amount,
        reason=reason,
        status=FineStatus.PENDING,
        recorded_by=caller_id,
    )
    db.session.add(fine)
    db.session.commit()

    logger.info("FINE: Issued fine %s to member %s for amount %s", fine.fine_id, member_id, amount)

    # Fetch member name
    user = db.session.get(User, member_id)
    member_name = user.full_name if user else None

    return jsonify(_fine_to_dict(fine, member_name=member_name)), 201


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/fines/<fine_id>/pay — Pay Fine
# ---------------------------------------------------------------------------

@bp.post("/fines/<uuid:fine_id>/pay")
@jwt_required()
@require_role("TREASURER", "SECRETARY", "CHAIRPERSON")
def pay_fine(group_id, fine_id):
    """
    Process full payment for an outstanding fine.

    Records a FINE_PAYMENT ledger inflow and transitions fine status PENDING → PAID.

    Body:
        payment_method        (str, required)  — CASH | MOBILE_MONEY | BANK
        amount                (decimal, optional) — if provided, must match fine.amount
        source_wallet         (str, optional)
        aggregator_reference  (str, optional)
    """
    body = request.get_json(silent=True) or {}
    caller_id = UUID(get_jwt_identity())
    errors = {}

    raw_pm = body.get("payment_method", "")
    pm = _parse_payment_method(raw_pm, errors)

    fine: Fine | None = db.session.execute(
        db.select(Fine).filter_by(fine_id=fine_id, group_id=group_id)
    ).scalar_one_or_none()

    if fine is None:
        return jsonify({"error": "not_found", "message": "Fine not found."}), 404

    if fine.status != FineStatus.PENDING:
        return jsonify({
            "error": "conflict",
            "message": f"Only PENDING fines can be paid. This fine's status is {fine.status.value}.",
        }), 409

    # Optional amount check
    raw_amt = body.get("amount")
    if raw_amt is not None:
        try:
            pay_amt = _parse_decimal(raw_amt, "amount")
            if pay_amt != Decimal(str(fine.amount)):
                errors["amount"] = f"Payment amount ({pay_amt}) must equal the fine amount ({fine.amount})."
        except ValueError as exc:
            errors["amount"] = str(exc)

    if errors:
        return jsonify({"error": "validation_error", "fields": errors}), 400

    now = _utcnow()

    # Record FINE_PAYMENT transaction via services/ledger.py (inflow)
    try:
        ledger_tx = record_transaction(
            group_id=group_id,
            transaction_type=TransactionType.FINE_PAYMENT,
            amount=Decimal(str(fine.amount)),
            recorded_by=caller_id,
            user_id=fine.member_id,
            fine_id=fine.fine_id,
            payment_method=pm,
            source_wallet=body.get("source_wallet") or None,
            aggregator_reference=body.get("aggregator_reference") or None,
            description=f"Fine payment — {fine.fine_type.value} ({str(fine.fine_id)[:8]})",
            category="Fine Payment",
        )
    except DuplicateReferenceError:
        return jsonify({
            "error": "conflict",
            "message": f"aggregator_reference '{body.get('aggregator_reference')}' already exists.",
        }), 409

    # Transition Fine status to PAID
    fine.status = FineStatus.PAID
    fine.paid_at = now
    fine.recorded_by = caller_id

    db.session.commit()

    user = db.session.get(User, fine.member_id)
    member_name = user.full_name if user else None

    return jsonify(_fine_to_dict(fine, member_name=member_name, payment_tx=ledger_tx)), 200


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/fines/<fine_id>/waive — Waive Fine
# ---------------------------------------------------------------------------

@bp.post("/fines/<uuid:fine_id>/waive")
@jwt_required()
@require_role("CHAIRPERSON")
def waive_fine(group_id, fine_id):
    """
    Waive an outstanding fine with an official reason.

    Transitions fine status PENDING → WAIVED.
    Role: CHAIRPERSON exclusively.

    Body:
        reason  (str, required)  — explanation of why fine is waived
    """
    body = request.get_json(silent=True) or {}
    caller_id = UUID(get_jwt_identity())

    waive_reason = (body.get("reason") or body.get("waiver_reason") or "").strip()
    if not waive_reason:
        return jsonify({
            "error": "validation_error",
            "fields": {"reason": "Reason for waiving the fine is required."},
        }), 400

    fine: Fine | None = db.session.execute(
        db.select(Fine).filter_by(fine_id=fine_id, group_id=group_id)
    ).scalar_one_or_none()

    if fine is None:
        return jsonify({"error": "not_found", "message": "Fine not found."}), 404

    if fine.status == FineStatus.PAID:
        return jsonify({
            "error": "conflict",
            "message": "Cannot waive an already PAID fine. Funds have already posted to the ledger.",
        }), 409

    if fine.status == FineStatus.WAIVED:
        return jsonify({
            "error": "conflict",
            "message": "Fine is already waived.",
        }), 409

    if fine.status != FineStatus.PENDING:
        return jsonify({
            "error": "conflict",
            "message": f"Only PENDING fines can be waived. Status is {fine.status.value}.",
        }), 409

    now = _utcnow()
    fine.status = FineStatus.WAIVED
    fine.waived_by = caller_id
    fine.waived_at = now
    # Append or update reason
    if fine.reason:
        fine.reason = f"{fine.reason} | Waived: {waive_reason}"
    else:
        fine.reason = f"Waived: {waive_reason}"
    fine.recorded_by = caller_id

    db.session.commit()

    user = db.session.get(User, fine.member_id)
    member_name = user.full_name if user else None
    chair = db.session.get(User, caller_id)
    chair_name = chair.full_name if chair else None

    return jsonify(_fine_to_dict(fine, member_name=member_name, waived_by_name=chair_name)), 200


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/fines — List Fines
# ---------------------------------------------------------------------------

@bp.get("/fines")
@jwt_required()
@require_group_access
def list_fines(group_id):
    """
    Paginated list of group fines with filtering options.

    Role: any active group member.
    Query params:
        page        (int, default 1)
        per_page    (int, default 20, max 100)
        status      (str)  — PENDING | PAID | WAIVED | REVERSED
        member_id   (str)  — target member UUID
        meeting_id  (str)  — linked meeting UUID
        fine_type   (str)  — LATE_ARRIVAL | ABSENCE | LATE_REPAYMENT | CUSTOM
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

    q = db.select(Fine).filter_by(group_id=group_id)

    # status filter
    raw_status = request.args.get("status")
    if raw_status:
        try:
            status_enum = FineStatus(raw_status.upper())
            q = q.filter(Fine.status == status_enum)
        except ValueError:
            return jsonify({
                "error": "validation_error",
                "message": f"Invalid status. Valid values: {[s.value for s in FineStatus]}",
            }), 400

    # fine_type filter
    raw_type = request.args.get("fine_type")
    if raw_type:
        try:
            type_enum = FineType(raw_type.upper())
            q = q.filter(Fine.fine_type == type_enum)
        except ValueError:
            return jsonify({
                "error": "validation_error",
                "message": f"Invalid fine_type. Valid values: {[t.value for t in FineType]}",
            }), 400

    # member_id filter
    raw_uid = request.args.get("member_id")
    if raw_uid:
        try:
            uid = UUID(raw_uid)
            q = q.filter(Fine.member_id == uid)
        except ValueError:
            return jsonify({"error": "validation_error", "message": "Invalid member_id format."}), 400

    # meeting_id filter
    raw_mid = request.args.get("meeting_id")
    if raw_mid:
        try:
            mid = UUID(raw_mid)
            q = q.filter(Fine.meeting_id == mid)
        except ValueError:
            return jsonify({"error": "validation_error", "message": "Invalid meeting_id format."}), 400

    total: int = db.session.execute(
        db.select(func.count()).select_from(q.subquery())
    ).scalar_one()

    rows: list[Fine] = db.session.execute(
        q.order_by(Fine.created_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    ).scalars().all()

    # Bulk-load user names
    user_ids = {r.member_id for r in rows} | {r.waived_by for r in rows if r.waived_by}
    user_names: dict[UUID, str] = {}
    if user_ids:
        users = db.session.execute(
            db.select(User).where(User.user_id.in_(user_ids))
        ).scalars().all()
        user_names = {u.user_id: u.full_name for u in users}

    # Summary metrics
    pending_total = db.session.execute(
        db.select(func.coalesce(func.sum(Fine.amount), 0)).filter_by(group_id=group_id, status=FineStatus.PENDING)
    ).scalar_one()
    paid_total = db.session.execute(
        db.select(func.coalesce(func.sum(Fine.amount), 0)).filter_by(group_id=group_id, status=FineStatus.PAID)
    ).scalar_one()

    return jsonify({
        "fines": [_fine_to_dict(r, member_name=user_names.get(r.member_id), waived_by_name=user_names.get(r.waived_by)) for r in rows],
        "summary": {
            "pending_amount_total": str(pending_total),
            "paid_amount_total": str(paid_total),
        },
        "total": total,
        "page": page,
        "pages": max(1, -(-total // per_page)),
        "per_page": per_page,
    }), 200


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/fines/<fine_id> — Fine Detail
# ---------------------------------------------------------------------------

@bp.get("/fines/<uuid:fine_id>")
@jwt_required()
@require_group_access
def get_fine_detail(group_id, fine_id):
    """
    Retrieve full details of a specific fine.

    Role: any active group member.
    """
    fine: Fine | None = db.session.execute(
        db.select(Fine).filter_by(fine_id=fine_id, group_id=group_id)
    ).scalar_one_or_none()

    if fine is None:
        return jsonify({"error": "not_found", "message": "Fine not found."}), 404

    user = db.session.get(User, fine.member_id)
    member_name = user.full_name if user else None

    waived_by_user = db.session.get(User, fine.waived_by) if fine.waived_by else None
    waived_by_name = waived_by_user.full_name if waived_by_user else None

    payment_tx = None
    if fine.status == FineStatus.PAID:
        payment_tx = db.session.execute(
            db.select(FinancialTransaction).filter_by(
                group_id=group_id,
                fine_id=fine.fine_id,
                transaction_type=TransactionType.FINE_PAYMENT,
            )
        ).scalar_one_or_none()

    return jsonify(_fine_to_dict(fine, member_name=member_name, waived_by_name=waived_by_name, payment_tx=payment_tx)), 200
