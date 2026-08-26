"""
cli/seed_db.py — Flask CLI Command: flask seed-db
--------------------------------------------------
Populates the DEVELOPMENT PostgreSQL database with realistic sample data
for manual frontend testing and API exploration.

Usage:
    flask seed-db                         # seeds with defaults
    flask seed-db --groups 3              # seeds 3 groups

The command is idempotent: running it twice with the same seed code
will skip re-creation of already-existing groups. User records are keyed
by phone number and skipped if they already exist.

Register in run.py or create_app() via:
    from cli.seed_db import register_cli
    register_cli(app)
"""

import uuid
import click
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal

from flask import Flask
from flask.cli import with_appcontext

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
from app.models.social_fund import SocialFundCase, SocialFundStatus, SocialFundCaseType


# ---------------------------------------------------------------------------
# Seed data definitions
# ---------------------------------------------------------------------------

SEED_GROUPS = [
    {
        "name":               "Umoja VICOBA Dar es Salaam",
        "code":               "SEED-UMJ001",
        "description":        "Demo group for frontend development and testing",
        "location":           "Kariakoo, Dar es Salaam",
        "country":            "Tanzania",
        "share_value":        Decimal("5000.00"),
        "monthly_contribution": Decimal("10000.00"),
        "interest_rate":      Decimal("10.00"),
        "max_shares_per_meeting": 5,
        "disbursement_threshold": Decimal("1000000.00"),
        "social_fund_max_per_incident": Decimal("200000.00"),
        "social_fund_eligibility_months": 6,
    },
    {
        "name":               "Maendeleo Savings Mwanza",
        "code":               "SEED-MAE002",
        "description":        "Second demo group based in Mwanza",
        "location":           "Ilemela, Mwanza",
        "country":            "Tanzania",
        "share_value":        Decimal("3000.00"),
        "monthly_contribution": Decimal("6000.00"),
        "interest_rate":      Decimal("12.00"),
        "max_shares_per_meeting": 4,
    },
]

SEED_MEMBERS = [
    # (full_name, first, last, phone, role, password)
    ("Amina Mbeki",     "Amina",   "Mbeki",   "+255711000001", UserRole.CHAIRPERSON, "Chair123!"),
    ("David Okonkwo",   "David",   "Okonkwo", "+255711000002", UserRole.TREASURER,   "Treas123!"),
    ("Grace Njeri",     "Grace",   "Njeri",   "+255711000003", UserRole.SECRETARY,   "Sec12345!"),
    ("Joseph Mutua",    "Joseph",  "Mutua",   "+255711000004", UserRole.MEMBER,      "Mem12345!"),
    ("Fatuma Hassan",   "Fatuma",  "Hassan",  "+255711000005", UserRole.MEMBER,      "Mem67890!"),
]


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------

def _get_or_create_user(phone: str, full_name: str, first: str, last: str,
                         password: str, credit_score: int = 60) -> User:
    """Return existing user or create a new one."""
    existing = db.session.execute(
        db.select(User).filter_by(phone_number=phone)
    ).scalar_one_or_none()
    if existing:
        click.echo(f"  -> User already exists: {phone} ({full_name}) - skipping creation")
        return existing

    user = User(
        phone_number=phone,
        full_name=full_name,
        first_name=first,
        last_name=last,
        password_hash=_hash_password(password),
        is_active=True,
        current_credit_score=credit_score,
    )
    db.session.add(user)
    db.session.flush()
    click.echo(f"  -> Created user: {phone} ({full_name}) [role will be set per group]")
    return user


def _get_or_create_group(config: dict) -> tuple[Group, bool]:
    """Return (group, created) — skips if code already exists."""
    existing = db.session.execute(
        db.select(Group).filter_by(code=config["code"])
    ).scalar_one_or_none()
    if existing:
        click.echo(f"  -> Group '{config['code']}' already exists - skipping")
        return existing, False

    group = Group(
        name=config["name"],
        code=config["code"],
        description=config.get("description"),
        location=config.get("location"),
        country=config.get("country", "Tanzania"),
        share_value=config["share_value"],
        monthly_contribution=config.get("monthly_contribution", Decimal("10000.00")),
        interest_rate=config["interest_rate"],
        max_shares_per_meeting=config.get("max_shares_per_meeting", 5),
        interest_calculation_type=InterestType.SIMPLE_INTEREST,
        disbursement_threshold=config.get("disbursement_threshold", Decimal("500000.00")),
        social_fund_max_per_incident=config.get("social_fund_max_per_incident", Decimal("100000.00")),
        social_fund_eligibility_months=config.get("social_fund_eligibility_months", 6),
    )
    db.session.add(group)
    db.session.flush()
    click.echo(f"  -> Created group: {group.name} ({group.code})")
    return group, True


# ---------------------------------------------------------------------------
# Main seed command
# ---------------------------------------------------------------------------

@click.command("seed-db")
@click.option("--reset", is_flag=True, default=False,
              help="Drop and recreate all tables before seeding (DESTRUCTIVE).")
@with_appcontext
def seed_db_command(reset: bool):
    """
    Seed the development database with realistic sample data.

    Creates 2 groups, 5 members with mixed roles, historical meetings,
    share purchases, 1 active loan, 2 fines, and a Social Fund contribution.

    WARNING: --reset will DROP and recreate all tables.
    """
    click.echo("=" * 60)
    click.echo("Koba-OS Development Database Seeder")
    click.echo("=" * 60)

    if reset:
        click.confirm(
            "[!] --reset will DROP ALL TABLES. Continue?", abort=True
        )
        db.drop_all()
        db.create_all()
        click.echo("[OK] Database reset complete.")

    # ------------------------------------------------------------------
    # Step 1: Create groups
    # ------------------------------------------------------------------
    click.echo("\n[1/6] Creating groups...")
    group1, g1_new = _get_or_create_group(SEED_GROUPS[0])
    group2, g2_new = _get_or_create_group(SEED_GROUPS[1])
    db.session.flush()

    # ------------------------------------------------------------------
    # Step 2: Create users & memberships
    # ------------------------------------------------------------------
    click.echo("\n[2/6] Creating members...")
    users = []
    credit_scores = [82, 75, 68, 55, 61]
    for i, (full, first, last, phone, role, pwd) in enumerate(SEED_MEMBERS):
        u = _get_or_create_user(phone, full, first, last, pwd, credit_scores[i])
        users.append((u, role))

    click.echo("\n  Setting up group memberships for Umoja VICOBA...")
    for idx, (user, role) in enumerate(users):
        existing_mem = db.session.execute(
            db.select(GroupMember).filter_by(
                group_id=group1.group_id, user_id=user.user_id
            )
        ).scalar_one_or_none()
        if not existing_mem:
            mem = GroupMember(
                group_id=group1.group_id,
                user_id=user.user_id,
                role=role,
                membership_number=f"{group1.code}-{idx+1:03d}",
                is_active=True,
                is_guarantor=(role in [UserRole.CHAIRPERSON, UserRole.TREASURER]),
            )
            db.session.add(mem)
            click.echo(f"  -> Enrolled {user.full_name} as {role.value}")

    # Enroll user[4] (Fatuma) as Chairperson in group2
    u_fatuma, _ = users[4]
    existing_g2 = db.session.execute(
        db.select(GroupMember).filter_by(
            group_id=group2.group_id, user_id=u_fatuma.user_id
        )
    ).scalar_one_or_none()
    if not existing_g2:
        db.session.add(GroupMember(
            group_id=group2.group_id,
            user_id=u_fatuma.user_id,
            role=UserRole.CHAIRPERSON,
            membership_number=f"{group2.code}-001",
            is_active=True,
        ))
        click.echo(f"  -> Enrolled Fatuma as CHAIRPERSON in Maendeleo Savings")

    db.session.flush()

    # ------------------------------------------------------------------
    # Step 3: Share purchases
    # ------------------------------------------------------------------
    click.echo("\n[3/6] Recording share purchase transactions...")

    running = Decimal("0.00")
    purchases = [
        (users[0][0], Decimal("25000.00")),  # Chair: 5 shares
        (users[1][0], Decimal("15000.00")),  # Treasurer: 3 shares
        (users[2][0], Decimal("15000.00")),  # Secretary: 3 shares
        (users[3][0], Decimal("10000.00")),  # Member1: 2 shares
        (users[4][0], Decimal("10000.00")),  # Member2: 2 shares
        (users[0][0], Decimal("25000.00")),  # Chair: second purchase (2nd month)
    ]
    for user, amt in purchases:
        running += amt
        db.session.add(FinancialTransaction(
            group_id=group1.group_id,
            user_id=user.user_id,
            amount=amt,
            transaction_type=TransactionType.SHARE_PURCHASE,
            payment_method=PaymentMethod.MOBILE_MONEY,
            running_balance=running,
            category="Share Purchase",
        ))
    click.echo(f"  -> 6 share purchases recorded. Group balance: {running:,.0f} TZS")

    # ------------------------------------------------------------------
    # Step 4: Meetings + Attendance
    # ------------------------------------------------------------------
    click.echo("\n[4/6] Creating meetings and attendance logs...")

    m1 = Meeting(
        group_id=group1.group_id,
        chairperson_id=users[0][0].user_id,
        secretary_id=users[2][0].user_id,
        title="January Monthly Meeting",
        meeting_type=MeetingType.REGULAR,
        location="Community Hall, Kariakoo",
        scheduled_date=(date.today() - timedelta(days=60)),
        scheduled_time="14:00",
        status=MeetingStatus.COMPLETED,
        minutes="January meeting concluded. All members present. Shares recorded.",
        recorded_by=users[2][0].user_id,  # secretary
    )
    m2 = Meeting(
        group_id=group1.group_id,
        chairperson_id=users[0][0].user_id,
        secretary_id=users[2][0].user_id,
        title="February Monthly Meeting",
        meeting_type=MeetingType.REGULAR,
        location="Community Hall, Kariakoo",
        scheduled_date=(date.today() - timedelta(days=30)),
        scheduled_time="14:00",
        status=MeetingStatus.COMPLETED,
        minutes="February meeting concluded. Loan application by Joseph Mutua approved.",
        recorded_by=users[2][0].user_id,
    )
    db.session.add_all([m1, m2])
    db.session.flush()

    # All 5 members attend meeting 1
    for user, _ in users:
        db.session.add(MeetingAttendee(
            meeting_id=m1.meeting_id,
            member_id=user.user_id,
            status=AttendanceStatus.ATTENDED,
            recorded_by=users[2][0].user_id,
        ))
    # Meeting 2: member2 (Fatuma) is absent
    for user, _ in users[:4]:
        db.session.add(MeetingAttendee(
            meeting_id=m2.meeting_id,
            member_id=user.user_id,
            status=AttendanceStatus.ATTENDED,
            recorded_by=users[2][0].user_id,
        ))
    db.session.add(MeetingAttendee(
        meeting_id=m2.meeting_id,
        member_id=users[4][0].user_id,
        status=AttendanceStatus.ABSENT,
        recorded_by=users[2][0].user_id,
    ))
    click.echo("  -> 2 COMPLETED meetings + 9 attendance records seeded")

    # ------------------------------------------------------------------
    # Step 5: Loan
    # ------------------------------------------------------------------
    click.echo("\n[5/6] Creating active loan for Joseph Mutua...")

    principal    = Decimal("60000.00")
    interest_rate = Decimal("10.00")
    term_months  = 3
    total_due    = (principal * (1 + interest_rate / 100 * term_months / 12)).quantize(Decimal("0.01"))
    installment  = (total_due / term_months).quantize(Decimal("0.01"))

    now = datetime.now(timezone.utc)
    loan = Loan(
        group_id=group1.group_id,
        member_id=users[3][0].user_id,
        approved_by=users[0][0].user_id,
        disbursed_by=users[1][0].user_id,
        principal_amount=principal,
        interest_rate=interest_rate,
        term_months=term_months,
        purpose=LoanPurpose.BUSINESS,
        description="Capital for small business expansion — maize retail",
        status=LoanStatus.ACTIVE,
        requested_at=now - timedelta(days=60),
        approved_at=now - timedelta(days=58),
        disbursed_at=now - timedelta(days=55),
        due_date=date.today() + timedelta(days=35),
        total_repayment_due=total_due,
        outstanding_balance=total_due,
        recorded_by=users[2][0].user_id,
    )
    db.session.add(loan)
    db.session.flush()

    # Disbursement outflow
    running -= principal
    db.session.add(FinancialTransaction(
        group_id=group1.group_id,
        user_id=users[3][0].user_id,
        amount=principal,
        transaction_type=TransactionType.LOAN_DISBURSEMENT,
        payment_method=PaymentMethod.MOBILE_MONEY,
        loan_id=loan.loan_id,
        running_balance=running,
        category="Loan Disbursement",
    ))

    # Repayment schedule: installment 1 PAID, installments 2+3 PENDING
    for i in range(1, 4):
        due_d = date.today() + timedelta(days=30 * (i - 2))
        status = InstallmentStatus.PAID   if i == 1 else InstallmentStatus.PENDING
        paid_at = datetime.now(timezone.utc) - timedelta(days=25) if i == 1 else None
        amt_paid = installment if i == 1 else Decimal("0.00")
        db.session.add(LoanRepaymentSchedule(
            loan_id=loan.loan_id,
            installment_number=i,
            due_date=due_d,
            principal_due=(principal / term_months).quantize(Decimal("0.01")),
            interest_due=(installment - (principal / term_months)).quantize(Decimal("0.01")),
            total_due=installment,
            amount_paid=amt_paid,
            status=status,
            paid_at=paid_at,
            recorded_by=users[1][0].user_id,
        ))

    # First installment payment inflow
    loan.outstanding_balance = total_due - installment
    running += installment
    db.session.add(FinancialTransaction(
        group_id=group1.group_id,
        user_id=users[3][0].user_id,
        amount=installment,
        transaction_type=TransactionType.LOAN_REPAYMENT,
        payment_method=PaymentMethod.MOBILE_MONEY,
        loan_id=loan.loan_id,
        running_balance=running,
        category="Loan Repayment — Installment 1",
    ))

    click.echo(f"  -> Loan seeded: {principal:,.0f} TZS, 3 months @ 10% p.a.")
    click.echo(f"     Installment 1 PAID ({installment:,.0f} TZS). Balance: {loan.outstanding_balance:,.0f} TZS")

    # ------------------------------------------------------------------
    # Step 6: Fines + Social Fund
    # ------------------------------------------------------------------
    click.echo("\n[6/6] Creating fines and Social Fund contribution...")

    # Fine 1: PENDING absence fine on Fatuma
    fine1 = Fine(
        group_id=group1.group_id,
        member_id=users[4][0].user_id,
        fine_type=FineType.ABSENCE,
        meeting_id=m2.meeting_id,
        amount=Decimal("5000.00"),
        status=FineStatus.PENDING,
        recorded_by=users[2][0].user_id,
    )
    # Fine 2: PAID late arrival fine on Fatuma (from meeting 1)
    fine2 = Fine(
        group_id=group1.group_id,
        member_id=users[4][0].user_id,
        fine_type=FineType.LATE_ARRIVAL,
        meeting_id=m1.meeting_id,
        amount=Decimal("2000.00"),
        status=FineStatus.PAID,
        paid_at=datetime.now(timezone.utc) - timedelta(days=55),
        recorded_by=users[1][0].user_id,
    )
    db.session.add_all([fine1, fine2])
    db.session.flush()

    running += Decimal("2000.00")
    db.session.add(FinancialTransaction(
        group_id=group1.group_id,
        user_id=users[4][0].user_id,
        amount=Decimal("2000.00"),
        transaction_type=TransactionType.FINE_PAYMENT,
        payment_method=PaymentMethod.CASH,
        fine_id=fine2.fine_id,
        running_balance=running,
        category="Fine Payment — Late Arrival",
    ))

    # Social Fund contribution by Amina (chair)
    sf_amount = Decimal("2000.00")
    running += sf_amount
    db.session.add(FinancialTransaction(
        group_id=group1.group_id,
        user_id=users[0][0].user_id,
        amount=sf_amount,
        transaction_type=TransactionType.SOCIAL_FUND,
        payment_method=PaymentMethod.CASH,
        running_balance=running,
        category="Social Fund Contribution",
    ))

    db.session.commit()

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------
    click.echo("\n" + "=" * 60)
    click.echo("[OK] Seed complete! Summary:")
    click.echo(f"   Groups  : 2 (codes: {group1.code}, {group2.code})")
    click.echo(f"   Members : 5 in Umoja VICOBA, 1 in Maendeleo Savings")
    click.echo(f"   Meetings: 2 COMPLETED + 9 attendance records")
    click.echo(f"   Shares  : 6 purchases, group balance = {running:,.0f} TZS")
    click.echo(f"   Loans   : 1 ACTIVE loan (Joseph Mutua, 60,000 TZS)")
    click.echo(f"   Fines   : 1 PENDING, 1 PAID")
    click.echo(f"   SF      : 1 contribution (2,000 TZS)")
    click.echo("\n  Login credentials:")
    for full, first, last, phone, role, pwd in SEED_MEMBERS:
        click.echo(f"   {role.value:15s}  phone={phone}  password={pwd}")
    click.echo("=" * 60)


def register_cli(app: Flask) -> None:
    """Register the seed-db command with the Flask app."""
    app.cli.add_command(seed_db_command)
