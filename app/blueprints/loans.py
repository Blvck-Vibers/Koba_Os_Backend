"""
blueprints/loans.py — Loans & Repayments Engine Blueprint
----------------------------------------------------------
Routes:

  POST /api/groups/<id>/loans
      Submit a loan application. Validates 3× net-savings ceiling.
      Optional guarantor attachment (stored as PENDING; not blocking
      approval in Phase 1). Status: PENDING on creation.
      Role: any active group member (self or executive on behalf of member).

  POST /api/groups/<id>/loans/<loan_id>/approve
      Approve a PENDING loan → APPROVED.
      Role: CHAIRPERSON, TREASURER, or SECRETARY.

  POST /api/groups/<id>/loans/<loan_id>/disburse
      Disburse an APPROVED loan → ACTIVE.
      Records LOAN_DISBURSEMENT via services/ledger.py.
      Verifies group liquidity (InsufficientBalanceError → 422).
      Generates full LoanRepaymentSchedule atomically.
      Role: TREASURER or CHAIRPERSON.

  POST /api/groups/<id>/loans/<loan_id>/repayments
      Record a loan repayment → updates schedule, transitions to COMPLETED
      when outstanding_balance reaches zero. Rejects overpayments (400).
      Records LOAN_REPAYMENT via services/ledger.py.
      Role: TREASURER or SECRETARY.

  GET  /api/groups/<id>/loans
      Paginated loan portfolio. Filterable by status, member_id.
      Role: any active group member.

  GET  /api/groups/<id>/loans/<loan_id>
      Full loan detail including repayment schedule.
      Role: any active group member.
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
from app.models.group import Group, InterestType
from app.models.group_member import GroupMember
from app.models.loan import Loan, LoanPurpose, LoanStatus
from app.models.loan_guarantor import GuarantorStatus, LoanGuarantor
from app.models.loan_repayment_schedule import InstallmentStatus, LoanRepaymentSchedule
from app.models.user import User, UserRole
from app.services.ledger import (
    DuplicateReferenceError,
    InsufficientBalanceError,
    record_transaction,
)
from app.services.loan_engine import (
    LOAN_MULTIPLIER,
    LoanEligibilityError,
    LoanOverpaymentError,
    LoanStateError,
    apply_repayment,
    compute_total_repayment,
    generate_repayment_schedule,
    verify_loan_eligibility,
)
from app.utils.rbac import require_group_access, require_role

logger = logging.getLogger(__name__)

bp = Blueprint("loans", __name__, url_prefix="/api/groups/<uuid:group_id>")

_MAX_PER_PAGE = 100
_MAX_TERM_MONTHS = 60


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


def _parse_payment_method(raw: str, errors: dict, field: str = "payment_method"):
    try:
        return PaymentMethod(raw.upper())
    except ValueError:
        errors[field] = f"Must be one of: {[e.value for e in PaymentMethod]}."
        return None


def _schedule_to_dict(inst: LoanRepaymentSchedule) -> dict:
    return {
        "installment_id": str(inst.installment_id),
        "installment_number": inst.installment_number,
        "due_date": inst.due_date.isoformat(),
        "principal_due": str(inst.principal_due),
        "interest_due": str(inst.interest_due),
        "total_due": str(inst.total_due),
        "amount_paid": str(inst.amount_paid),
        "status": inst.status.value,
        "paid_at": inst.paid_at.isoformat() if inst.paid_at else None,
        "payment_method": inst.payment_method,
    }


def _loan_to_dict(loan: Loan, member_name: str | None = None, include_schedule: bool = False) -> dict:
    d = {
        "loan_id": str(loan.loan_id),
        "group_id": str(loan.group_id),
        "member_id": str(loan.member_id),
        "member_name": member_name,
        "principal_amount": str(loan.principal_amount),
        "interest_rate": str(loan.interest_rate),
        "total_repayment_due": str(loan.total_repayment_due),
        "amount_paid": str(loan.amount_paid),
        "outstanding_balance": str(loan.outstanding_balance),
        "purpose": loan.purpose.value,
        "description": loan.description,
        "term_months": loan.term_months,
        "status": loan.status.value,
        "requested_at": loan.requested_at.isoformat() if loan.requested_at else None,
        "approved_by": str(loan.approved_by) if loan.approved_by else None,
        "approved_at": loan.approved_at.isoformat() if loan.approved_at else None,
        "disbursed_by": str(loan.disbursed_by) if loan.disbursed_by else None,
        "disbursed_at": loan.disbursed_at.isoformat() if loan.disbursed_at else None,
        "due_date": loan.due_date.isoformat() if loan.due_date else None,
        "rejection_reason": loan.rejection_reason,
        "aggregator_reference": loan.aggregator_reference,
    }
    if include_schedule:
        schedule = db.session.execute(
            db.select(LoanRepaymentSchedule)
            .filter_by(loan_id=loan.loan_id)
            .order_by(LoanRepaymentSchedule.due_date.asc())
        ).scalars().all()
        d["repayment_schedule"] = [_schedule_to_dict(s) for s in schedule]
    return d


def _caller_role_in_group(caller_id: UUID, group_id: UUID) -> str | None:
    """Return the caller's role in the group, or None if not a member."""
    gm: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(user_id=caller_id, group_id=group_id, is_active=True)
    ).scalar_one_or_none()
    return gm.role.value if gm else None


_EXECUTIVE_ROLES = {"CHAIRPERSON", "TREASURER", "SECRETARY"}


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/loans  — Submit loan application
# ---------------------------------------------------------------------------

@bp.post("/loans")
@jwt_required()
@require_group_access
def apply_for_loan(group_id):
    """
    Submit a loan application for a group member.

    Access:
        - Any active group member may apply for themselves.
        - CHAIRPERSON / TREASURER / SECRETARY may apply on behalf of any member.

    Body:
        member_id        (str, required)
        principal_amount (decimal, required)
        purpose          (str, required)    — one of LoanPurpose enum values
        term_months      (int, required)    — 1–60
        description      (str, optional)
        guarantor_ids    (list, optional)   — list of group member UUIDs
    """
    body = request.get_json(silent=True) or {}
    caller_id = UUID(get_jwt_identity())
    errors = {}

    # member_id
    raw_uid = body.get("member_id")
    if not raw_uid:
        errors["member_id"] = "Required."
    else:
        try:
            member_id = UUID(str(raw_uid))
        except ValueError:
            errors["member_id"] = "Must be a valid UUID."
            member_id = None

    # principal_amount
    raw_amt = body.get("principal_amount")
    if raw_amt is None:
        errors["principal_amount"] = "Required."
        principal = None
    else:
        try:
            principal = _parse_decimal(raw_amt, "principal_amount")
        except ValueError as exc:
            errors["principal_amount"] = str(exc)
            principal = None

    # purpose
    raw_purpose = (body.get("purpose") or body.get("loan_purpose") or "").upper()
    try:
        purpose = LoanPurpose(raw_purpose)
    except ValueError:
        errors["purpose"] = f"Must be one of: {[e.value for e in LoanPurpose]}."
        purpose = None

    # term_months
    raw_term = body.get("term_months")
    if raw_term is None:
        errors["term_months"] = "Required."
        term_months = None
    else:
        try:
            term_months = int(raw_term)
            if not (1 <= term_months <= _MAX_TERM_MONTHS):
                errors["term_months"] = f"Must be between 1 and {_MAX_TERM_MONTHS}."
                term_months = None
        except (ValueError, TypeError):
            errors["term_months"] = "Must be a positive integer."
            term_months = None

    if errors:
        return jsonify({"error": "validation_error", "fields": errors}), 400

    # --- Load group ---
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    # --- Verify the target member belongs to the group ---
    membership: GroupMember | None = db.session.execute(
        db.select(GroupMember).filter_by(user_id=member_id, group_id=group_id, is_active=True)
    ).scalar_one_or_none()
    if not membership:
        return jsonify({
            "error": "validation_error",
            "message": "The specified member is not an active member of this group.",
        }), 400

    # --- Access control: self-application OR executive on behalf ---
    caller_role = _caller_role_in_group(caller_id, group_id)
    is_self = caller_id == member_id
    is_executive = caller_role in _EXECUTIVE_ROLES

    if not is_self and not is_executive:
        return jsonify({
            "error": "forbidden",
            "message": "Members may only submit loan applications for themselves. "
                       "Executives may apply on behalf of any group member.",
        }), 403

    # --- Interest calculation type guard ---
    if group.interest_calculation_type != InterestType.SIMPLE_INTEREST:
        return jsonify({
            "error": "not_implemented",
            "message": "This group uses REDUCING_BALANCE interest which is not yet supported. "
                       "Please contact the platform administrator.",
        }), 501

    # --- Check if member already has an ACTIVE or APPROVED loan (prevent double-dipping) ---
    existing_loan: Loan | None = db.session.execute(
        db.select(Loan).filter(
            Loan.group_id == group_id,
            Loan.member_id == member_id,
            Loan.status.in_([LoanStatus.PENDING, LoanStatus.APPROVED, LoanStatus.ACTIVE, LoanStatus.OVERDUE]),
        )
    ).scalar_one_or_none()
    if existing_loan:
        return jsonify({
            "error": "conflict",
            "message": (
                f"Member already has an open loan (status: {existing_loan.status.value}). "
                "A new loan cannot be applied for until the existing one is completed or rejected."
            ),
            "existing_loan_id": str(existing_loan.loan_id),
        }), 409

    # --- Eligibility: 3× net savings ceiling ---
    try:
        max_loan, net_savings = verify_loan_eligibility(group_id, member_id, principal)
    except LoanEligibilityError as exc:
        return jsonify({"error": "loan_eligibility_error", "message": str(exc)}), 400

    # --- Compute total repayment ---
    total_repayment = compute_total_repayment(
        principal=principal,
        annual_rate_pct=Decimal(str(group.interest_rate)),
        term_months=term_months,
    )

    # --- Create Loan row ---
    now = _utcnow()
    loan = Loan(
        group_id=group_id,
        member_id=member_id,
        principal_amount=principal,
        interest_rate=Decimal(str(group.interest_rate)),
        total_repayment_due=total_repayment,
        outstanding_balance=total_repayment,
        amount_paid=Decimal("0.00"),
        purpose=purpose,
        description=body.get("description") or None,
        term_months=term_months,
        status=LoanStatus.PENDING,
        requested_at=now,
        recorded_by=caller_id,
    )
    db.session.add(loan)
    db.session.flush()  # get loan_id before adding guarantors

    # --- Optional guarantor attachment ---
    guarantor_ids = body.get("guarantor_ids") or []
    guarantor_entries = []

    for raw_gid in guarantor_ids:
        try:
            g_uid = UUID(str(raw_gid))
        except ValueError:
            continue  # silently skip malformed UUIDs

        if g_uid == member_id:
            continue  # self-guarantee rule

        # Verify guarantor is an active group member with is_guarantor = True
        g_membership: GroupMember | None = db.session.execute(
            db.select(GroupMember).filter_by(
                user_id=g_uid, group_id=group_id, is_active=True, is_guarantor=True
            )
        ).scalar_one_or_none()

        if g_membership:
            entry = LoanGuarantor(
                loan_id=loan.loan_id,
                guarantor_id=g_uid,
                status=GuarantorStatus.PENDING,
                recorded_by=caller_id,
            )
            db.session.add(entry)
            guarantor_entries.append(str(g_uid))

    db.session.commit()

    return jsonify({
        "loan_id": str(loan.loan_id),
        "member_id": str(member_id),
        "principal_amount": str(loan.principal_amount),
        "interest_rate": str(loan.interest_rate),
        "total_repayment_due": str(loan.total_repayment_due),
        "outstanding_balance": str(loan.outstanding_balance),
        "amount_paid": str(loan.amount_paid),
        "purpose": loan.purpose.value,
        "term_months": loan.term_months,
        "status": loan.status.value,
        "loan_multiplier": LOAN_MULTIPLIER,
        "net_savings": str(net_savings),
        "max_loan_ceiling": str(max_loan),
        "guarantors_attached": guarantor_entries,
        "requested_at": loan.requested_at.isoformat(),
    }), 201


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/loans/<loan_id>/approve
# ---------------------------------------------------------------------------

@bp.post("/loans/<uuid:loan_id>/approve")
@jwt_required()
@require_role("CHAIRPERSON", "TREASURER", "SECRETARY")
def approve_loan(group_id, loan_id):
    """
    Approve a PENDING loan application → APPROVED.

    Role: CHAIRPERSON, TREASURER, or SECRETARY.
    No body required.
    """
    loan: Loan | None = db.session.execute(
        db.select(Loan).filter_by(loan_id=loan_id, group_id=group_id)
    ).scalar_one_or_none()

    if loan is None:
        return jsonify({"error": "not_found", "message": "Loan not found."}), 404

    if loan.status != LoanStatus.PENDING:
        return jsonify({
            "error": "conflict",
            "message": (
                f"Only a PENDING loan can be approved. "
                f"This loan's current status is {loan.status.value}."
            ),
        }), 409

    caller_id = UUID(get_jwt_identity())
    now = _utcnow()

    loan.status = LoanStatus.APPROVED
    loan.approved_by = caller_id
    loan.approved_at = now
    loan.recorded_by = caller_id

    db.session.commit()

    return jsonify({
        "loan_id": str(loan.loan_id),
        "status": loan.status.value,
        "approved_by": str(loan.approved_by),
        "approved_at": loan.approved_at.isoformat(),
        "principal_amount": str(loan.principal_amount),
        "total_repayment_due": str(loan.total_repayment_due),
        "term_months": loan.term_months,
    }), 200


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/loans/<loan_id>/disburse
# ---------------------------------------------------------------------------

@bp.post("/loans/<uuid:loan_id>/disburse")
@jwt_required()
@require_role("TREASURER", "CHAIRPERSON")
def disburse_loan(group_id, loan_id):
    """
    Disburse an APPROVED loan → ACTIVE.

    Records a LOAN_DISBURSEMENT transaction (group balance decreases).
    Generates the full LoanRepaymentSchedule atomically.

    Role: TREASURER or CHAIRPERSON.
    Body:
        payment_method        (str, required)
        source_wallet         (str, optional)
        aggregator_reference  (str, optional)
    """
    body = request.get_json(silent=True) or {}
    errors = {}

    raw_pm = body.get("payment_method", "").upper()
    pm = _parse_payment_method(raw_pm, errors)

    if errors:
        return jsonify({"error": "validation_error", "fields": errors}), 400

    loan: Loan | None = db.session.execute(
        db.select(Loan).filter_by(loan_id=loan_id, group_id=group_id)
    ).scalar_one_or_none()

    if loan is None:
        return jsonify({"error": "not_found", "message": "Loan not found."}), 404

    if loan.status != LoanStatus.APPROVED:
        return jsonify({
            "error": "conflict",
            "message": (
                f"Only an APPROVED loan can be disbursed. "
                f"Current status: {loan.status.value}."
            ),
        }), 409

    caller_id = UUID(get_jwt_identity())
    now = _utcnow()

    # --- Record LOAN_DISBURSEMENT transaction (deducts from group balance) ---
    try:
        ledger_tx = record_transaction(
            group_id=group_id,
            transaction_type=TransactionType.LOAN_DISBURSEMENT,
            amount=Decimal(str(loan.principal_amount)),
            recorded_by=caller_id,
            user_id=loan.member_id,
            loan_id=loan.loan_id,
            payment_method=pm,
            source_wallet=body.get("source_wallet") or None,
            aggregator_reference=body.get("aggregator_reference") or None,
            description=f"Loan disbursement — {str(loan.loan_id)[:8]}",
            category="Loan Disbursement",
        )
    except InsufficientBalanceError as exc:
        return jsonify({"error": "insufficient_balance", "message": str(exc)}), 422
    except DuplicateReferenceError:
        return jsonify({
            "error": "conflict",
            "message": f"aggregator_reference '{body.get('aggregator_reference')}' already exists in the ledger.",
        }), 409

    # --- Transition Loan to ACTIVE ---
    from app.services.loan_engine import _add_months
    loan.status = LoanStatus.ACTIVE
    loan.disbursed_by = caller_id
    loan.disbursed_at = now
    loan.due_date = _add_months(now.date(), loan.term_months)
    loan.recorded_by = caller_id

    # --- Generate repayment schedule atomically ---
    schedule_rows = generate_repayment_schedule(loan=loan, disbursed_at=now, recorded_by=caller_id)
    db.session.add_all(schedule_rows)

    db.session.commit()

    return jsonify({
        "loan_id": str(loan.loan_id),
        "status": loan.status.value,
        "principal_amount": str(loan.principal_amount),
        "total_repayment_due": str(loan.total_repayment_due),
        "outstanding_balance": str(loan.outstanding_balance),
        "disbursed_by": str(loan.disbursed_by),
        "disbursed_at": loan.disbursed_at.isoformat(),
        "due_date": loan.due_date.isoformat(),
        "installments_generated": len(schedule_rows),
        "ledger_transaction_id": str(ledger_tx.transaction_id),
        "repayment_schedule": [_schedule_to_dict(s) for s in schedule_rows],
    }), 201


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/loans/<loan_id>/repayments
# ---------------------------------------------------------------------------

@bp.post("/loans/<uuid:loan_id>/repayments")
@bp.post("/loans/<uuid:loan_id>/repay")
@jwt_required()
@require_role("TREASURER", "SECRETARY", "CHAIRPERSON")
def record_repayment(group_id, loan_id):
    """
    Record a loan repayment.

    Applies the payment to installments in chronological order (oldest-first).
    Rejects overpayments (amount > outstanding_balance → 400).
    Transitions loan to COMPLETED when outstanding_balance = 0.

    Role: TREASURER or SECRETARY.
    Body:
        amount                (decimal, required)
        payment_method        (str, required)
        source_wallet         (str, optional)
        aggregator_reference  (str, optional)
    """
    body = request.get_json(silent=True) or {}
    errors = {}

    # amount
    raw_amt = body.get("amount")
    if raw_amt is None:
        errors["amount"] = "Required."
        payment_amount = None
    else:
        try:
            payment_amount = _parse_decimal(raw_amt, "amount")
        except ValueError as exc:
            errors["amount"] = str(exc)
            payment_amount = None

    # payment_method
    raw_pm = body.get("payment_method", "").upper()
    pm = _parse_payment_method(raw_pm, errors)

    if errors:
        return jsonify({"error": "validation_error", "fields": errors}), 400

    caller_id = UUID(get_jwt_identity())

    # Verify loan belongs to this group before entering the engine
    loan_check: Loan | None = db.session.execute(
        db.select(Loan).filter_by(loan_id=loan_id, group_id=group_id)
    ).scalar_one_or_none()

    if loan_check is None:
        return jsonify({"error": "not_found", "message": "Loan not found."}), 404

    # --- Apply repayment (engine handles SELECT FOR UPDATE on Loan row) ---
    try:
        loan, updated_installments = apply_repayment(
            loan_id=loan_id,
            payment_amount=payment_amount,
            recorded_by=caller_id,
            payment_method=pm.value,
            aggregator_reference=body.get("aggregator_reference") or None,
        )
    except LoanStateError as exc:
        return jsonify({"error": "conflict", "message": str(exc)}), 409
    except LoanOverpaymentError as exc:
        return jsonify({"error": "overpayment", "message": str(exc)}), 400

    # --- Record LOAN_REPAYMENT transaction (increases group balance) ---
    try:
        ledger_tx = record_transaction(
            group_id=group_id,
            transaction_type=TransactionType.LOAN_REPAYMENT,
            amount=payment_amount,
            recorded_by=caller_id,
            user_id=loan.member_id,
            loan_id=loan.loan_id,
            payment_method=pm,
            source_wallet=body.get("source_wallet") or None,
            aggregator_reference=body.get("aggregator_reference") or None,
            description=f"Loan repayment — {str(loan.loan_id)[:8]}",
            category="Loan Repayment",
        )
    except DuplicateReferenceError:
        db.session.rollback()
        return jsonify({
            "error": "conflict",
            "message": f"aggregator_reference '{body.get('aggregator_reference')}' already exists.",
        }), 409

    db.session.commit()

    return jsonify({
        "loan_id": str(loan.loan_id),
        "payment_amount": str(payment_amount),
        "amount_paid": str(loan.amount_paid),
        "outstanding_balance": str(loan.outstanding_balance),
        "status": loan.status.value,
        "transaction_id": str(ledger_tx.transaction_id),
        "installments_updated": [_schedule_to_dict(s) for s in updated_installments],
    }), 201


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/loans  — Portfolio
# ---------------------------------------------------------------------------

@bp.get("/loans")
@jwt_required()
@require_group_access
def get_loan_portfolio(group_id):
    """
    Paginated loan portfolio for the group.

    Role: any active group member.
    Query params:
        page        (int, default 1)
        per_page    (int, default 20, max 100)
        status      (str)  — filter by LoanStatus enum value
        member_id   (str)  — filter by member UUID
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

    q = db.select(Loan).filter_by(group_id=group_id)

    raw_status = request.args.get("status")
    if raw_status:
        try:
            status_filter = LoanStatus(raw_status.upper())
            q = q.filter(Loan.status == status_filter)
        except ValueError:
            return jsonify({
                "error": "validation_error",
                "message": f"Invalid status. Valid values: {[s.value for s in LoanStatus]}",
            }), 400

    raw_uid = request.args.get("member_id")
    if raw_uid:
        try:
            uid = UUID(raw_uid)
            q = q.filter(Loan.member_id == uid)
        except ValueError:
            return jsonify({"error": "validation_error", "message": "Invalid member_id format."}), 400

    total: int = db.session.execute(
        db.select(func.count()).select_from(q.subquery())
    ).scalar_one()

    rows: list[Loan] = db.session.execute(
        q.order_by(Loan.requested_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    ).scalars().all()

    # Bulk-load member names
    member_ids = {r.member_id for r in rows}
    user_names: dict[UUID, str] = {}
    if member_ids:
        users = db.session.execute(
            db.select(User).where(User.user_id.in_(member_ids))
        ).scalars().all()
        user_names = {u.user_id: u.full_name for u in users}

    return jsonify({
        "loans": [_loan_to_dict(r, user_names.get(r.member_id)) for r in rows],
        "total": total,
        "page": page,
        "pages": max(1, -(-total // per_page)),
        "per_page": per_page,
    }), 200


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/loans/rules
# ---------------------------------------------------------------------------

@bp.get("/loans/rules")
@jwt_required()
@require_group_access
def get_loan_rules(group_id):
    """
    Returns group borrowing rules, maximum loan multiplier, and interest configuration.
    """
    group: Group | None = db.session.get(Group, group_id)
    if not group or not group.is_active:
        return jsonify({"error": "not_found", "message": "Group not found."}), 404

    latest_tx = db.session.execute(
        db.select(FinancialTransaction)
        .filter_by(group_id=group_id)
        .order_by(FinancialTransaction.created_at.desc(), FinancialTransaction.transaction_id.desc())
        .limit(1)
    ).scalar_one_or_none()
    cash_balance = latest_tx.running_balance if latest_tx else Decimal("0.00")

    interest_type_val = (
        group.interest_calculation_type.value
        if hasattr(group.interest_calculation_type, "value")
        else str(group.interest_calculation_type or "SIMPLE_INTEREST")
    )

    return jsonify({
        "group_id": str(group_id),
        "loan_multiplier": 3.0,
        "interest_rate": float(group.interest_rate),
        "interest_type": interest_type_val,
        "max_term_months": 12,
        "share_value": float(group.share_value),
        "cash_available": float(cash_balance),
    }), 200


# ---------------------------------------------------------------------------
# GET /api/groups/<group_id>/loans/<loan_id>  — Detail & Schedule
# ---------------------------------------------------------------------------

@bp.get("/loans/<uuid:loan_id>")
@bp.get("/loans/<uuid:loan_id>/schedule")
@jwt_required()
@require_group_access
def get_loan_detail(group_id, loan_id):
    """
    Full loan detail including repayment schedule.

    Role: any active group member.
    """
    loan: Loan | None = db.session.execute(
        db.select(Loan).filter_by(loan_id=loan_id, group_id=group_id)
    ).scalar_one_or_none()

    if loan is None:
        return jsonify({"error": "not_found", "message": "Loan not found."}), 404

    member: User | None = db.session.get(User, loan.member_id)
    member_name = member.full_name if member else None

    # Load guarantors
    guarantors = db.session.execute(
        db.select(LoanGuarantor).filter_by(loan_id=loan_id)
    ).scalars().all()
    g_user_ids = {g.guarantor_id for g in guarantors}
    g_users: dict[UUID, str] = {}
    if g_user_ids:
        g_user_rows = db.session.execute(
            db.select(User).where(User.user_id.in_(g_user_ids))
        ).scalars().all()
        g_users = {u.user_id: u.full_name for u in g_user_rows}

    loan_dict = _loan_to_dict(loan, member_name, include_schedule=True)
    loan_dict["guarantors"] = [
        {
            "guarantor_id": str(g.guarantor_id),
            "guarantor_name": g_users.get(g.guarantor_id),
            "status": g.status.value,
            "responded_at": g.responded_at.isoformat() if g.responded_at else None,
        }
        for g in guarantors
    ]

    return jsonify(loan_dict), 200


# ---------------------------------------------------------------------------
# POST /api/groups/<group_id>/loans/<loan_id>/guarantee
# ---------------------------------------------------------------------------

@bp.post("/loans/<uuid:loan_id>/guarantee")
@jwt_required()
@require_group_access
def guarantee_loan(group_id, loan_id):
    """
    Submit or update guarantor pledge / decision.
    """
    caller_id = UUID(get_jwt_identity())
    body = request.get_json(silent=True) or {}
    decision = str(body.get("decision", "ACCEPTED")).upper()

    guarantor_entry: LoanGuarantor | None = db.session.execute(
        db.select(LoanGuarantor).filter_by(loan_id=loan_id, guarantor_id=caller_id)
    ).scalar_one_or_none()

    if not guarantor_entry:
        guarantor_entry = LoanGuarantor(
            loan_id=loan_id,
            guarantor_id=caller_id,
            status=GuarantorStatus.ACCEPTED if decision == "ACCEPTED" else GuarantorStatus.DECLINED,
            responded_at=_utcnow(),
        )
        db.session.add(guarantor_entry)
    else:
        guarantor_entry.status = (
            GuarantorStatus.ACCEPTED if decision == "ACCEPTED" else GuarantorStatus.DECLINED
        )
        guarantor_entry.responded_at = _utcnow()

    db.session.commit()

    return jsonify({
        "loan_id": str(loan_id),
        "guarantor_id": str(caller_id),
        "status": guarantor_entry.status.value,
        "responded_at": guarantor_entry.responded_at.isoformat() if guarantor_entry.responded_at else None,
    }), 200
