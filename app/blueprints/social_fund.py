"""
blueprints/social_fund.py — Social Fund Engine Blueprint
----------------------------------------------------------
Provides routes for welfare fund levy contributions, claim requests,
executive review, claim disbursement, and reserve pool analytics.

Routes:
  POST /api/groups/<group_id>/social-fund/contributions
      Record single or batch social fund member levy contributions.
      Guarded by @require_role('TREASURER', 'SECRETARY').

  POST /api/groups/<group_id>/social-fund/claims
      Submit a welfare support claim for an active member.
      Validates incident ceiling, tenure requirements, and duplicate active claims.
      Guarded by @require_group_access.

  POST /api/groups/<group_id>/social-fund/claims/<claim_id>/approve
      Approve a claim (PENDING → APPROVED).
      Guarded by @require_role('CHAIRPERSON', 'SECRETARY').

  POST /api/groups/<group_id>/social-fund/claims/<claim_id>/reject
      Reject a claim (PENDING → REJECTED) with required rejection reason.
      Guarded by @require_role('CHAIRPERSON', 'SECRETARY', 'TREASURER').

  POST /api/groups/<group_id>/social-fund/claims/<claim_id>/disburse
      Disburse an approved claim (APPROVED → DISBURSED).
      Validates both group cash liquidity and dedicated Social Fund reserve balance.
      Records EXPENSE outflow linked via social_fund_case_id.
      Guarded by @require_role('TREASURER', 'CHAIRPERSON').

  GET  /api/groups/<group_id>/social-fund
      Summary metrics (reserve balance, gross contributions, gross payouts)
      and paginated claim portfolio.
      Guarded by @require_group_access.

  GET  /api/groups/<group_id>/social-fund/claims/<claim_id>
      Full detail of a single claim record including payment transaction info.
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
from app.models.group import Group
from app.models.group_member import GroupMember
from app.models.social_fund import (
    SocialFundCase,
    SocialFundCaseType,
    SocialFundStatus,
)
from app.models.user import User
from app.services.ledger import (
    DuplicateReferenceError,
    InsufficientBalanceError,
    record_transaction,
)
from app.services.social_fund_engine import (
    SocialFundEligibilityError,
    SocialFundLiquidityError,
    SocialFundStateError,
    compute_social_fund_reserve,
    verify_claim_eligibility,
)
from app.utils.rbac import require_group_access, require_role

logger = logging.getLogger(__name__)

bp = Blueprint("social_fund", __name__, url_prefix="/api/groups/<uuid:group_id>/social-fund")

_MAX_PER_PAGE = 100
_EXECUTIVE_ROLES = {"CHAIRPERSON", "TREASURER", "SECRETARY"}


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


def _caller_role(caller_id: UUID, group_id: UUID) -> str | None:
    gm: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(user_id=caller_id, group_id=group_id, is_active=True)
    ).scalar_one_or_none()
    return gm.role.value if gm else None


def _claim_to_dict(
    case: SocialFundCase,
    member_name: str | None = None,
    approved_by_name: str | None = None,
    disbursed_by_name: str | None = None,
    payment_tx: FinancialTransaction | None = None,
) -> dict:
    d = {
        "case_id": str(case.case_id),
        "group_id": str(case.group_id),
        "member_id": str(case.member_id),
        "member_name": member_name,
        "case_type": case.case_type.value,
        "description": case.description,
        "supporting_document_url": case.supporting_document_url,
        "amount_requested": str(case.amount_requested),
        "amount_disbursed": str(case.amount_disbursed) if case.amount_disbursed is not None else None,
        "status": case.status.value,
        "submitted_at": case.submitted_at.isoformat() if case.submitted_at else None,
        "approved_by": str(case.approved_by) if case.approved_by else None,
        "approved_by_name": approved_by_name,
        "decided_at": case.decided_at.isoformat() if case.decided_at else None,
        "disbursed_by": str(case.disbursed_by) if case.disbursed_by else None,
        "disbursed_by_name": disbursed_by_name,
        "disbursed_at": case.disbursed_at.isoformat() if case.disbursed_at else None,
        "rejection_reason": case.rejection_reason,
        "aggregator_reference": case.aggregator_reference,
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
# POST /api/groups/<group_id>/social-fund/contributions — Record Contributions
# ---------------------------------------------------------------------------

@bp.post("/contributions")
@jwt_required()
@require_role("TREASURER", "SECRETARY")
def record_contributions(group_id):
    """
    Record single or batch social fund levy contributions for members.

    Role: TREASURER or SECRETARY.
    Body (Single):
        member_id             (str, required)
        amount                (decimal, optional — defaults to group levy)
        payment_method        (str, required)
        source_wallet         (str, optional)
        aggregator_reference  (str, optional)

    Body (Batch):
        payment_method        (str, required)
        contributions         (list, required):
            member_id         (str, required)
            amount            (decimal, optional)
            source_wallet     (str, optional)
            aggregator_reference (str, optional)
    """
    body = request.get_json(silent=True) or {}
    caller_id = UUID(get_jwt_identity())
    errors = {}

    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    default_levy = Decimal(str(group.social_fund_monthly_levy))

    # Determine single vs batch
    is_batch = "contributions" in body and isinstance(body.get("contributions"), list)
    items_to_process = []

    if is_batch:
        raw_pm = body.get("payment_method", "")
        batch_pm = _parse_payment_method(raw_pm, errors)
        if errors:
            return jsonify({"error": "validation_error", "fields": errors}), 400

        for idx, item in enumerate(body.get("contributions", [])):
            raw_uid = item.get("member_id")
            try:
                uid = UUID(str(raw_uid))
            except (ValueError, TypeError):
                return jsonify({"error": "validation_error", "message": f"Invalid member_id at index {idx}."}), 400

            amt = default_levy
            if item.get("amount") is not None:
                try:
                    amt = _parse_decimal(item.get("amount"), "amount")
                except ValueError as exc:
                    return jsonify({"error": "validation_error", "message": f"Index {idx}: {exc}"}), 400

            items_to_process.append({
                "member_id": uid,
                "amount": amt,
                "payment_method": batch_pm,
                "source_wallet": item.get("source_wallet") or body.get("source_wallet"),
                "aggregator_reference": item.get("aggregator_reference"),
            })
    else:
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

        raw_pm = body.get("payment_method", "")
        pm = _parse_payment_method(raw_pm, errors)

        amt = default_levy
        if body.get("amount") is not None:
            try:
                amt = _parse_decimal(body.get("amount"), "amount")
            except ValueError as exc:
                errors["amount"] = str(exc)

        if errors:
            return jsonify({"error": "validation_error", "fields": errors}), 400

        items_to_process.append({
            "member_id": member_id,
            "amount": amt,
            "payment_method": pm,
            "source_wallet": body.get("source_wallet"),
            "aggregator_reference": body.get("aggregator_reference"),
        })

    # Validate active memberships
    member_ids = [item["member_id"] for item in items_to_process]
    memberships = db.session.execute(
        db.select(GroupMember).filter(
            GroupMember.group_id == group_id,
            GroupMember.user_id.in_(member_ids),
            GroupMember.is_active.is_(True),
        )
    ).scalars().all()
    valid_uids = {m.user_id for m in memberships}

    for item in items_to_process:
        if item["member_id"] not in valid_uids:
            return jsonify({
                "error": "validation_error",
                "message": f"Member {item['member_id']} is not an active member of this group.",
            }), 400

    # Record transactions
    recorded_txs = []
    for item in items_to_process:
        try:
            tx = record_transaction(
                group_id=group_id,
                transaction_type=TransactionType.SOCIAL_FUND,
                amount=item["amount"],
                recorded_by=caller_id,
                user_id=item["member_id"],
                payment_method=item["payment_method"],
                source_wallet=item["source_wallet"],
                aggregator_reference=item["aggregator_reference"],
                description=f"Social fund contribution — {str(item['member_id'])[:8]}",
                category="Social Fund Contribution",
            )
            recorded_txs.append(tx)
        except DuplicateReferenceError:
            db.session.rollback()
            return jsonify({
                "error": "conflict",
                "message": f"aggregator_reference '{item['aggregator_reference']}' already exists.",
            }), 409

    db.session.commit()

    reserve_balance, total_contribs, total_disbs = compute_social_fund_reserve(group_id)

    return jsonify({
        "recorded_count": len(recorded_txs),
        "total_amount_recorded": str(sum(item["amount"] for item in items_to_process)),
        "social_fund_reserve_balance": str(reserve_balance),
        "transactions": [
            {
                "transaction_id": str(tx.transaction_id),
                "member_id": str(tx.user_id),
                "amount": str(tx.amount),
                "running_balance": str(tx.running_balance),
            }
            for tx in recorded_txs
        ],
    }), 201


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/social-fund/claims — Submit Claim
# ---------------------------------------------------------------------------

@bp.post("/claims")
@jwt_required()
@require_group_access
def submit_claim(group_id):
    """
    Submit a social fund welfare payout claim.

    Access:
        - Active member may submit for themselves.
        - Executives (CHAIRPERSON, TREASURER, SECRETARY) may submit on behalf of any member.

    Body:
        member_id               (str, required)
        case_type               (str, required)  — MEDICAL_EMERGENCY | FUNERAL_SUPPORT | EDUCATION | NATURAL_DISASTER | MATERNITY | OTHER
        amount_requested        (decimal, required)
        description             (str, required)
        supporting_document_url (str, optional)
        tenure_waived           (bool, optional — executive action only)
    """
    body = request.get_json(silent=True) or {}
    caller_id = UUID(get_jwt_identity())
    errors = {}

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

    # case_type
    raw_type = body.get("case_type", "").upper()
    try:
        case_type = SocialFundCaseType(raw_type)
    except ValueError:
        errors["case_type"] = f"Must be one of: {[e.value for e in SocialFundCaseType]}."
        case_type = None

    # amount_requested
    raw_amt = body.get("amount_requested")
    if raw_amt is None:
        errors["amount_requested"] = "Required."
        amount_requested = None
    else:
        try:
            amount_requested = _parse_decimal(raw_amt, "amount_requested")
        except ValueError as exc:
            errors["amount_requested"] = str(exc)
            amount_requested = None

    # description
    description = (body.get("description") or "").strip()
    if not description:
        errors["description"] = "Required."

    if errors:
        return jsonify({"error": "validation_error", "fields": errors}), 400

    # Membership check
    membership: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(user_id=member_id, group_id=group_id, is_active=True)
    ).scalar_one_or_none()
    if not membership:
        return jsonify({
            "error": "validation_error",
            "message": "The specified user is not an active member of this group.",
        }), 400

    caller_role_str = _caller_role(caller_id, group_id)
    is_self = caller_id == member_id
    is_executive = caller_role_str in _EXECUTIVE_ROLES

    if not is_self and not is_executive:
        return jsonify({
            "error": "forbidden",
            "message": "Members may only submit claims for themselves. Executives may submit on behalf of any member.",
        }), 403

    tenure_waived = bool(body.get("tenure_waived", False))
    if tenure_waived and not is_executive:
        tenure_waived = False  # non-executives cannot waive tenure requirements

    # Policy ceiling and tenure check
    try:
        verify_claim_eligibility(
            group=group,
            member=membership,
            amount_requested=amount_requested,
            tenure_waived=tenure_waived,
        )
    except SocialFundEligibilityError as exc:
        return jsonify({"error": "eligibility_error", "message": str(exc)}), 400

    # Duplicate active claim check for same member + case_type
    existing_case: SocialFundCase | None = db.session.execute(
        db.select(SocialFundCase).filter(
            SocialFundCase.group_id == group_id,
            SocialFundCase.member_id == member_id,
            SocialFundCase.case_type == case_type,
            SocialFundCase.status.in_([SocialFundStatus.PENDING, SocialFundStatus.APPROVED]),
        )
    ).scalar_one_or_none()
    if existing_case:
        return jsonify({
            "error": "conflict",
            "message": (
                f"An active {case_type.value} claim already exists for this member "
                f"(status: {existing_case.status.value})."
            ),
            "existing_case_id": str(existing_case.case_id),
        }), 409

    now = _utcnow()
    case = SocialFundCase(
        group_id=group_id,
        member_id=member_id,
        case_type=case_type,
        amount_requested=amount_requested,
        description=description,
        supporting_document_url=body.get("supporting_document_url") or None,
        status=SocialFundStatus.PENDING,
        submitted_at=now,
        recorded_by=caller_id,
    )
    db.session.add(case)
    db.session.commit()

    user = db.session.get(User, member_id)
    member_name = user.full_name if user else None

    return jsonify(_claim_to_dict(case, member_name=member_name)), 201


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/social-fund/claims/<claim_id>/approve — Approve
# ---------------------------------------------------------------------------

@bp.post("/claims/<uuid:claim_id>/approve")
@jwt_required()
@require_role("CHAIRPERSON", "SECRETARY")
def approve_claim(group_id, claim_id):
    """
    Approve a pending welfare claim (PENDING → APPROVED).

    Role: CHAIRPERSON or SECRETARY.
    Body:
        amount_approved  (decimal, optional — defaults to amount_requested)
    """
    case: SocialFundCase | None = db.session.execute(
        db.select(SocialFundCase).filter_by(case_id=claim_id, group_id=group_id)
    ).scalar_one_or_none()

    if case is None:
        return jsonify({"error": "not_found", "message": "Claim not found."}), 404

    if case.status != SocialFundStatus.PENDING:
        return jsonify({
            "error": "conflict",
            "message": f"Only PENDING claims can be approved. Current status is {case.status.value}.",
        }), 409

    body = request.get_json(silent=True) or {}
    approved_amount = case.amount_requested

    if body.get("amount_approved") is not None:
        try:
            custom_amt = _parse_decimal(body.get("amount_approved"), "amount_approved")
            if custom_amt > case.amount_requested:
                return jsonify({
                    "error": "validation_error",
                    "fields": {"amount_approved": f"Cannot approve more than requested amount ({case.amount_requested})."},
                }), 400
            approved_amount = custom_amt
        except ValueError as exc:
            return jsonify({"error": "validation_error", "fields": {"amount_approved": str(exc)}}), 400

    caller_id = UUID(get_jwt_identity())
    now = _utcnow()

    case.status = SocialFundStatus.APPROVED
    case.amount_disbursed = approved_amount
    case.approved_by = caller_id
    case.decided_at = now
    case.recorded_by = caller_id

    db.session.commit()

    user = db.session.get(User, case.member_id)
    member_name = user.full_name if user else None
    approver = db.session.get(User, caller_id)
    approver_name = approver.full_name if approver else None

    return jsonify(_claim_to_dict(case, member_name=member_name, approved_by_name=approver_name)), 200


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/social-fund/claims/<claim_id>/reject — Reject
# ---------------------------------------------------------------------------

@bp.post("/claims/<uuid:claim_id>/reject")
@jwt_required()
@require_role("CHAIRPERSON", "SECRETARY", "TREASURER")
def reject_claim(group_id, claim_id):
    """
    Reject a pending welfare claim (PENDING → REJECTED).

    Role: CHAIRPERSON, SECRETARY, or TREASURER.
    Body:
        rejection_reason  (str, required)
    """
    case: SocialFundCase | None = db.session.execute(
        db.select(SocialFundCase).filter_by(case_id=claim_id, group_id=group_id)
    ).scalar_one_or_none()

    if case is None:
        return jsonify({"error": "not_found", "message": "Claim not found."}), 404

    if case.status != SocialFundStatus.PENDING:
        return jsonify({
            "error": "conflict",
            "message": f"Only PENDING claims can be rejected. Current status is {case.status.value}.",
        }), 409

    body = request.get_json(silent=True) or {}
    reason = (body.get("rejection_reason") or "").strip()
    if not reason:
        return jsonify({
            "error": "validation_error",
            "fields": {"rejection_reason": "Rejection reason is required."},
        }), 400

    caller_id = UUID(get_jwt_identity())
    now = _utcnow()

    case.status = SocialFundStatus.REJECTED
    case.rejection_reason = reason
    case.approved_by = caller_id
    case.decided_at = now
    case.recorded_by = caller_id

    db.session.commit()

    user = db.session.get(User, case.member_id)
    member_name = user.full_name if user else None

    return jsonify(_claim_to_dict(case, member_name=member_name)), 200


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/social-fund/claims/<claim_id>/disburse — Disburse
# ---------------------------------------------------------------------------

@bp.post("/claims/<uuid:claim_id>/disburse")
@jwt_required()
@require_role("TREASURER", "CHAIRPERSON")
def disburse_claim(group_id, claim_id):
    """
    Disburse an approved welfare claim (APPROVED → DISBURSED).

    Validates both general group cash liquidity and dedicated Social Fund pool balance.
    Records an EXPENSE outflow transaction linked via social_fund_case_id.

    Role: TREASURER or CHAIRPERSON.
    Body:
        payment_method        (str, required)  — CASH | MOBILE_MONEY | BANK
        source_wallet         (str, optional)
        aggregator_reference  (str, optional)
    """
    case: SocialFundCase | None = db.session.execute(
        db.select(SocialFundCase).filter_by(case_id=claim_id, group_id=group_id)
    ).scalar_one_or_none()

    if case is None:
        return jsonify({"error": "not_found", "message": "Claim not found."}), 404

    if case.status != SocialFundStatus.APPROVED:
        return jsonify({
            "error": "conflict",
            "message": f"Only APPROVED claims can be disbursed. Current status is {case.status.value}.",
        }), 409

    body = request.get_json(silent=True) or {}
    errors = {}
    raw_pm = body.get("payment_method", "")
    pm = _parse_payment_method(raw_pm, errors)

    if errors:
        return jsonify({"error": "validation_error", "fields": errors}), 400

    caller_id = UUID(get_jwt_identity())
    payout_amount = case.amount_disbursed or case.amount_requested

    # 1. Social Fund Reserve Pool Balance Liquidity Check
    reserve_balance, _, _ = compute_social_fund_reserve(group_id)
    if reserve_balance < payout_amount:
        return jsonify({
            "error": "insufficient_social_fund_reserve",
            "message": (
                f"Insufficient Social Fund pool reserve. "
                f"Available pool reserve: {reserve_balance} TZS, Requested payout: {payout_amount} TZS."
            ),
        }), 422

    # 2. Record ledger EXPENSE transaction (deducts from group balance under row-lock)
    try:
        ledger_tx = record_transaction(
            group_id=group_id,
            transaction_type=TransactionType.EXPENSE,
            amount=payout_amount,
            recorded_by=caller_id,
            user_id=case.member_id,
            social_fund_case_id=case.case_id,
            payment_method=pm,
            source_wallet=body.get("source_wallet") or None,
            aggregator_reference=body.get("aggregator_reference") or None,
            description=f"Social Fund Disbursement — {case.case_type.value} ({str(case.case_id)[:8]})",
            category="Social Fund Disbursement",
        )
    except InsufficientBalanceError as exc:
        return jsonify({"error": "insufficient_group_balance", "message": str(exc)}), 422
    except DuplicateReferenceError:
        return jsonify({
            "error": "conflict",
            "message": f"aggregator_reference '{body.get('aggregator_reference')}' already exists.",
        }), 409

    now = _utcnow()
    case.status = SocialFundStatus.DISBURSED
    case.disbursed_by = caller_id
    case.disbursed_at = now
    case.aggregator_reference = body.get("aggregator_reference") or None
    case.recorded_by = caller_id

    db.session.commit()

    user = db.session.get(User, case.member_id)
    member_name = user.full_name if user else None
    disburser = db.session.get(User, caller_id)
    disburser_name = disburser.full_name if disburser else None

    return jsonify(_claim_to_dict(
        case,
        member_name=member_name,
        disbursed_by_name=disburser_name,
        payment_tx=ledger_tx,
    )), 200


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/social-fund — Summary & Portfolio
# ---------------------------------------------------------------------------

@bp.get("")
@bp.get("/summary")
@jwt_required()
@require_group_access
def get_social_fund_summary(group_id):
    """
    Social Fund overview returning reserve metrics and paginated claims.

    Role: any active group member.
    Query params:
        page        (int, default 1)
        per_page    (int, default 20, max 100)
        status      (str) — PENDING | APPROVED | DISBURSED | REJECTED
        member_id   (str) — filter by member UUID
        case_type   (str) — filter by SocialFundCaseType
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

    q = db.select(SocialFundCase).filter_by(group_id=group_id)

    # status filter
    raw_status = request.args.get("status")
    if raw_status:
        try:
            status_enum = SocialFundStatus(raw_status.upper())
            q = q.filter(SocialFundCase.status == status_enum)
        except ValueError:
            return jsonify({
                "error": "validation_error",
                "message": f"Invalid status. Valid values: {[s.value for s in SocialFundStatus]}",
            }), 400

    # case_type filter
    raw_type = request.args.get("case_type")
    if raw_type:
        try:
            type_enum = SocialFundCaseType(raw_type.upper())
            q = q.filter(SocialFundCase.case_type == type_enum)
        except ValueError:
            return jsonify({
                "error": "validation_error",
                "message": f"Invalid case_type. Valid values: {[t.value for t in SocialFundCaseType]}",
            }), 400

    # member_id filter
    raw_uid = request.args.get("member_id")
    if raw_uid:
        try:
            uid = UUID(raw_uid)
            q = q.filter(SocialFundCase.member_id == uid)
        except ValueError:
            return jsonify({"error": "validation_error", "message": "Invalid member_id format."}), 400

    total: int = db.session.execute(
        db.select(func.count()).select_from(q.subquery())
    ).scalar_one()

    rows: list[SocialFundCase] = db.session.execute(
        q.order_by(SocialFundCase.submitted_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    ).scalars().all()

    # Bulk load user names
    user_ids = {r.member_id for r in rows} | {r.approved_by for r in rows if r.approved_by} | {r.disbursed_by for r in rows if r.disbursed_by}
    user_names: dict[UUID, str] = {}
    if user_ids:
        users = db.session.execute(
            db.select(User).where(User.user_id.in_(user_ids))
        ).scalars().all()
        user_names = {u.user_id: u.full_name for u in users}

    reserve_balance, total_contribs, total_disbs = compute_social_fund_reserve(group_id)

    return jsonify({
        "summary": {
            "reserve_balance": str(reserve_balance),
            "total_contributions": str(total_contribs),
            "total_disbursements": str(total_disbs),
            "monthly_levy": str(group.social_fund_monthly_levy),
            "max_per_incident": str(group.social_fund_max_per_incident),
            "eligibility_months": group.social_fund_eligibility_months,
        },
        "claims": [
            _claim_to_dict(
                r,
                member_name=user_names.get(r.member_id),
                approved_by_name=user_names.get(r.approved_by),
                disbursed_by_name=user_names.get(r.disbursed_by),
            )
            for r in rows
        ],
        "total": total,
        "page": page,
        "pages": max(1, -(-total // per_page)),
        "per_page": per_page,
    }), 200


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/social-fund/claims/<claim_id> — Claim Detail
# ---------------------------------------------------------------------------

@bp.get("/claims/<uuid:claim_id>")
@jwt_required()
@require_group_access
def get_claim_detail(group_id, claim_id):
    """
    Retrieve full details of a specific welfare claim.

    Role: any active group member.
    """
    case: SocialFundCase | None = db.session.execute(
        db.select(SocialFundCase).filter_by(case_id=claim_id, group_id=group_id)
    ).scalar_one_or_none()

    if case is None:
        return jsonify({"error": "not_found", "message": "Claim not found."}), 404

    user = db.session.get(User, case.member_id)
    member_name = user.full_name if user else None

    approver = db.session.get(User, case.approved_by) if case.approved_by else None
    approver_name = approver.full_name if approver else None

    disburser = db.session.get(User, case.disbursed_by) if case.disbursed_by else None
    disburser_name = disburser.full_name if disburser else None

    payment_tx = None
    if case.status == SocialFundStatus.DISBURSED:
        payment_tx = db.session.execute(
            db.select(FinancialTransaction).filter_by(
                group_id=group_id,
                social_fund_case_id=case.case_id,
                transaction_type=TransactionType.EXPENSE,
            )
        ).scalar_one_or_none()

    return jsonify(_claim_to_dict(
        case,
        member_name=member_name,
        approved_by_name=approver_name,
        disbursed_by_name=disburser_name,
        payment_tx=payment_tx,
    )), 200
