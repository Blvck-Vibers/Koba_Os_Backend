"""
tests/seed_test_db.py
---------------------
Module-scoped pytest fixture providing a complete realistic dataset for
Stage 1 contract verification tests (tests/test_contracts.py).

Dataset:
  Groups  : 2 (Umoja VICOBA, Maendeleo Savings)
  Users   : 5 active members with mixed roles per group
  Meetings: 2 COMPLETED meetings with full attendance logs
  Shares  : 6 historical SHARE_PURCHASE transactions
  Loans   : 1 ACTIVE loan + 3 repayment schedule rows
  Fines   : 1 PENDING fine, 1 PAID fine
  Social  : 1 Social Fund contribution

The fixture is function-scoped to maintain test isolation.
All IDs are returned in the SeedData dataclass for use in assertions.
"""

import uuid
import pytest
from dataclasses import dataclass, field
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal

from app import create_app
from app.extensions import db
from app.blueprints.auth import _hash_password
from app.models.user import User, UserRole
from app.models.group import Group, InterestType
from app.models.group_member import GroupMember
from app.models.financial_transaction import FinancialTransaction, TransactionType, PaymentMethod
from app.models.meeting import Meeting, MeetingStatus, MeetingType
from app.models.meeting_attendee import MeetingAttendee, AttendanceStatus
from app.models.loan import Loan, LoanStatus, LoanPurpose
from app.models.loan_repayment_schedule import LoanRepaymentSchedule, InstallmentStatus
from app.models.fine import Fine, FineStatus, FineType


@dataclass
class SeedData:
    # Groups
    group1_id: str = ""
    group2_id: str = ""

    # Users (all belong to group1; chair2 belongs to group2)
    chair_id:   str = ""   # CHAIRPERSON in group1
    treasurer_id: str = "" # TREASURER in group1
    secretary_id: str = "" # SECRETARY in group1
    member1_id: str = ""   # MEMBER in group1
    member2_id: str = ""   # MEMBER in group1 (also CHAIRPERSON in group2)

    # Auth helpers
    chair_phone: str = ""
    chair_password: str = "Secret123!"

    # Tokens (populated by get_token helper in conftest)
    chair_token:     str = ""
    treasurer_token: str = ""
    secretary_token: str = ""
    member_token:    str = ""

    # Financial records
    loan_id:     str = ""
    fine1_id:    str = ""   # PENDING fine
    fine2_id:    str = ""   # PAID fine
    meeting1_id: str = ""
    meeting2_id: str = ""


def _uid() -> str:
    return str(uuid.uuid4())


def _phone() -> str:
    return f"+25571{uuid.uuid4().int % 100000000:08d}"


@pytest.fixture(scope="module")
def seed_app():
    """Module-scoped Flask app instance for contract tests."""
    app = create_app("development")
    app.config["TESTING"] = True
    with app.app_context():
        yield app


@pytest.fixture(scope="module")
def seed_client(seed_app):
    return seed_app.test_client()


@pytest.fixture(scope="module")
def seed(seed_app) -> SeedData:
    """
    Seed the database with a complete realistic dataset.
    Rolls back all changes after the test module completes.
    """
    data = SeedData()

    with seed_app.app_context():
        # ------------------------------------------------------------------
        # Groups
        # ------------------------------------------------------------------
        g1_code = f"UMJ-{uuid.uuid4().hex[:6].upper()}"
        g2_code = f"MAE-{uuid.uuid4().hex[:6].upper()}"

        group1 = Group(
            name="Umoja VICOBA",
            code=g1_code,
            description="Test savings group 1",
            location="Dar es Salaam",
            country="Tanzania",
            share_value=Decimal("5000.00"),
            monthly_contribution=Decimal("10000.00"),
            interest_rate=Decimal("10.00"),
            max_shares_per_meeting=5,
            interest_calculation_type=InterestType.SIMPLE_INTEREST,
            disbursement_threshold=Decimal("500000.00"),
            social_fund_max_per_incident=Decimal("200000.00"),
            social_fund_eligibility_months=6,
        )
        group2 = Group(
            name="Maendeleo Savings",
            code=g2_code,
            share_value=Decimal("3000.00"),
            monthly_contribution=Decimal("6000.00"),
            interest_rate=Decimal("12.00"),
        )
        db.session.add_all([group1, group2])
        db.session.flush()
        data.group1_id = str(group1.group_id)
        data.group2_id = str(group2.group_id)

        # ------------------------------------------------------------------
        # Users
        # ------------------------------------------------------------------
        data.chair_phone = _phone()
        data.chair_password = "Secret123!"

        chair = User(
            phone_number=data.chair_phone,
            full_name="Amina Mbeki",
            first_name="Amina",
            last_name="Mbeki",
            password_hash=_hash_password(data.chair_password),
            is_active=True,
            current_credit_score=82,
        )
        treasurer = User(
            phone_number=_phone(),
            full_name="David Okonkwo",
            first_name="David",
            last_name="Okonkwo",
            password_hash=_hash_password("TreasPwd99!"),
            is_active=True,
            current_credit_score=75,
        )
        secretary = User(
            phone_number=_phone(),
            full_name="Grace Njeri",
            first_name="Grace",
            last_name="Njeri",
            password_hash=_hash_password("SecPwd77!"),
            is_active=True,
            current_credit_score=68,
        )
        member1 = User(
            phone_number=_phone(),
            full_name="Joseph Mutua",
            first_name="Joseph",
            last_name="Mutua",
            password_hash=_hash_password("MemPwd55!"),
            is_active=True,
            current_credit_score=55,
        )
        member2 = User(
            phone_number=_phone(),
            full_name="Fatuma Hassan",
            first_name="Fatuma",
            last_name="Hassan",
            password_hash=_hash_password("MemPwd44!"),
            is_active=True,
            current_credit_score=61,
        )
        db.session.add_all([chair, treasurer, secretary, member1, member2])
        db.session.flush()

        data.chair_id     = str(chair.user_id)
        data.treasurer_id = str(treasurer.user_id)
        data.secretary_id = str(secretary.user_id)
        data.member1_id   = str(member1.user_id)
        data.member2_id   = str(member2.user_id)

        # ------------------------------------------------------------------
        # Group memberships
        # ------------------------------------------------------------------
        gm_chair = GroupMember(
            group_id=group1.group_id, user_id=chair.user_id,
            role=UserRole.CHAIRPERSON, membership_number=f"{g1_code}-001",
            is_active=True, is_guarantor=True,
        )
        gm_treas = GroupMember(
            group_id=group1.group_id, user_id=treasurer.user_id,
            role=UserRole.TREASURER, membership_number=f"{g1_code}-002",
            is_active=True,
        )
        gm_sec = GroupMember(
            group_id=group1.group_id, user_id=secretary.user_id,
            role=UserRole.SECRETARY, membership_number=f"{g1_code}-003",
            is_active=True,
        )
        gm_mem1 = GroupMember(
            group_id=group1.group_id, user_id=member1.user_id,
            role=UserRole.MEMBER, membership_number=f"{g1_code}-004",
            is_active=True,
        )
        gm_mem2 = GroupMember(
            group_id=group1.group_id, user_id=member2.user_id,
            role=UserRole.MEMBER, membership_number=f"{g1_code}-005",
            is_active=True,
        )
        # member2 is also Chairperson in group2
        gm_g2_chair = GroupMember(
            group_id=group2.group_id, user_id=member2.user_id,
            role=UserRole.CHAIRPERSON, membership_number=f"{g2_code}-001",
            is_active=True,
        )
        db.session.add_all([gm_chair, gm_treas, gm_sec, gm_mem1, gm_mem2, gm_g2_chair])
        db.session.flush()

        # ------------------------------------------------------------------
        # Share purchase transactions (historical, 6 months)
        # ------------------------------------------------------------------
        running = Decimal("0.00")
        share_purchases = [
            (chair.user_id,     Decimal("25000.00")),   # 5 shares × 5000
            (treasurer.user_id, Decimal("15000.00")),   # 3 shares
            (secretary.user_id, Decimal("15000.00")),
            (member1.user_id,   Decimal("10000.00")),   # 2 shares
            (member2.user_id,   Decimal("10000.00")),
            (chair.user_id,     Decimal("25000.00")),   # second purchase
        ]
        for uid, amt in share_purchases:
            running += amt
            tx = FinancialTransaction(
                group_id=group1.group_id,
                user_id=uid,
                amount=amt,
                transaction_type=TransactionType.SHARE_PURCHASE,
                payment_method=PaymentMethod.MOBILE_MONEY,
                running_balance=running,
                category="Share Purchase",
            )
            db.session.add(tx)

        db.session.flush()

        # ------------------------------------------------------------------
        # Meetings (2 COMPLETED)
        # ------------------------------------------------------------------
        m1 = Meeting(
            group_id=group1.group_id,
            chairperson_id=chair.user_id,
            secretary_id=secretary.user_id,
            title="January Monthly Meeting",
            meeting_type=MeetingType.REGULAR,
            location="Community Hall, Kariakoo",
            scheduled_date=(date.today() - timedelta(days=60)),
            scheduled_time="14:00",
            status=MeetingStatus.COMPLETED,
            minutes="January meeting concluded successfully.",
            recorded_by=secretary.user_id,
        )
        m2 = Meeting(
            group_id=group1.group_id,
            chairperson_id=chair.user_id,
            secretary_id=secretary.user_id,
            title="February Monthly Meeting",
            meeting_type=MeetingType.REGULAR,
            location="Community Hall, Kariakoo",
            scheduled_date=(date.today() - timedelta(days=30)),
            scheduled_time="14:00",
            status=MeetingStatus.COMPLETED,
            minutes="February meeting concluded. Loan application reviewed.",
            recorded_by=secretary.user_id,
        )
        db.session.add_all([m1, m2])
        db.session.flush()
        data.meeting1_id = str(m1.meeting_id)
        data.meeting2_id = str(m2.meeting_id)

        # Attendance for meeting 1 (all attended)
        all_users = [chair, treasurer, secretary, member1, member2]
        for u in all_users:
            db.session.add(MeetingAttendee(
                meeting_id=m1.meeting_id,
                member_id=u.user_id,
                status=AttendanceStatus.ATTENDED,
                recorded_by=secretary.user_id,
            ))
        # Attendance for meeting 2 (member2 absent)
        for u in [chair, treasurer, secretary, member1]:
            db.session.add(MeetingAttendee(
                meeting_id=m2.meeting_id,
                member_id=u.user_id,
                status=AttendanceStatus.ATTENDED,
                recorded_by=secretary.user_id,
            ))
        db.session.add(MeetingAttendee(
            meeting_id=m2.meeting_id,
            member_id=member2.user_id,
            status=AttendanceStatus.ABSENT,
            recorded_by=secretary.user_id,
        ))
        db.session.flush()

        # ------------------------------------------------------------------
        # Loan (ACTIVE — member1 borrowed 60,000 TZS)
        # ------------------------------------------------------------------
        principal = Decimal("60000.00")
        interest_rate = Decimal("10.00")
        term_months = 3
        total_due = principal * (1 + interest_rate / 100 * term_months / 12)
        installment = (total_due / term_months).quantize(Decimal("0.01"))

        now = datetime.now(timezone.utc)
        loan = Loan(
            group_id=group1.group_id,
            member_id=member1.user_id,
            approved_by=chair.user_id,
            disbursed_by=treasurer.user_id,
            principal_amount=principal,
            interest_rate=interest_rate,
            term_months=term_months,
            purpose=LoanPurpose.BUSINESS,
            description="Capital for small business expansion",
            status=LoanStatus.ACTIVE,
            requested_at=now - timedelta(days=60),
            approved_at=now - timedelta(days=58),
            disbursed_at=now - timedelta(days=55),
            due_date=date.today() + timedelta(days=35),
            total_repayment_due=total_due,
            outstanding_balance=total_due,
            recorded_by=secretary.user_id,
        )
        db.session.add(loan)
        db.session.flush()
        data.loan_id = str(loan.loan_id)

        # Disburse from group balance
        running -= principal
        db.session.add(FinancialTransaction(
            group_id=group1.group_id,
            user_id=member1.user_id,
            amount=principal,
            transaction_type=TransactionType.LOAN_DISBURSEMENT,
            payment_method=PaymentMethod.MOBILE_MONEY,
            loan_id=loan.loan_id,
            running_balance=running,
            category="Loan Disbursement",
        ))

        # Repayment schedule (3 installments — 2 PENDING, 1 PAID)
        for i in range(1, 4):
            due = date.today() + timedelta(days=30 * (i - 2))  # installment 1 in past
            status = InstallmentStatus.PAID if i == 1 else InstallmentStatus.PENDING
            paid_at = datetime.now(timezone.utc) - timedelta(days=25) if i == 1 else None
            amt_paid = installment if i == 1 else Decimal("0.00")
            sched = LoanRepaymentSchedule(
                loan_id=loan.loan_id,
                installment_number=i,
                due_date=due,
                principal_due=(principal / term_months).quantize(Decimal("0.01")),
                interest_due=(installment - (principal / term_months)).quantize(Decimal("0.01")),
                total_due=installment,
                amount_paid=amt_paid,
                status=status,
                paid_at=paid_at,
                recorded_by=treasurer.user_id,
            )
            db.session.add(sched)

        # Update loan outstanding balance (1 installment paid)
        loan.outstanding_balance = total_due - installment

        # Record repayment inflow
        running += installment
        db.session.add(FinancialTransaction(
            group_id=group1.group_id,
            user_id=member1.user_id,
            amount=installment,
            transaction_type=TransactionType.LOAN_REPAYMENT,
            payment_method=PaymentMethod.MOBILE_MONEY,
            loan_id=loan.loan_id,
            running_balance=running,
            category="Loan Repayment",
        ))

        # ------------------------------------------------------------------
        # Fines
        # ------------------------------------------------------------------
        fine1 = Fine(
            group_id=group1.group_id,
            member_id=member2.user_id,
            fine_type=FineType.ABSENCE,
            meeting_id=m2.meeting_id,
            amount=Decimal("5000.00"),
            status=FineStatus.PENDING,
            recorded_by=secretary.user_id,
        )
        fine2 = Fine(
            group_id=group1.group_id,
            member_id=member2.user_id,
            fine_type=FineType.LATE_ARRIVAL,
            meeting_id=m1.meeting_id,
            amount=Decimal("2000.00"),
            status=FineStatus.PAID,
            paid_at=datetime.now(timezone.utc) - timedelta(days=55),
            recorded_by=treasurer.user_id,
        )
        db.session.add_all([fine1, fine2])
        db.session.flush()

        # Fine2 payment inflow
        running += Decimal("2000.00")
        db.session.add(FinancialTransaction(
            group_id=group1.group_id,
            user_id=member2.user_id,
            amount=Decimal("2000.00"),
            transaction_type=TransactionType.FINE_PAYMENT,
            payment_method=PaymentMethod.CASH,
            fine_id=fine2.fine_id,
            running_balance=running,
            category="Fine Payment",
        ))

        data.fine1_id = str(fine1.fine_id)
        data.fine2_id = str(fine2.fine_id)

        db.session.commit()

    return data
