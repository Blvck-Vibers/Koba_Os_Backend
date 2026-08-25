"""
__init__.py — app/models package
---------------------------------
Imports all SQLAlchemy model classes so that:
  1. Flask-Migrate (Alembic) discovers every table for autogeneration
  2. Any blueprint can do `from app.models import Loan, Meeting, ...`
     without circular import issues

Import order follows the dependency chain:
  base → group, user → group_member → loan → loan_guarantor,
  loan_repayment_schedule → meeting → meeting_attendee →
  financial_transaction → fine → social_fund →
  disbursement_authorization → credit_score_log → notification
"""

from app.models.base import (          # noqa: F401
    AuditMixin,
    NoMutationMixin,
    TimestampMixin,
)

from app.models.group import (         # noqa: F401
    Group,
    InterestType,
)

from app.models.user import (          # noqa: F401
    User,
    UserRole,
)

from app.models.group_member import (  # noqa: F401
    GroupMember,
)

from app.models.loan import (          # noqa: F401
    Loan,
    LoanStatus,
    LoanPurpose,
)

from app.models.loan_guarantor import (  # noqa: F401
    LoanGuarantor,
    GuarantorStatus,
)

from app.models.loan_repayment_schedule import (  # noqa: F401
    LoanRepaymentSchedule,
    InstallmentStatus,
)

from app.models.meeting import (       # noqa: F401
    Meeting,
    MeetingStatus,
    MeetingType,
)

from app.models.meeting_attendee import (  # noqa: F401
    MeetingAttendee,
    AttendanceStatus,
)

from app.models.financial_transaction import (  # noqa: F401
    FinancialTransaction,
    TransactionType,
    PaymentMethod,
)

from app.models.fine import (          # noqa: F401
    Fine,
    FineType,
    FineStatus,
)

from app.models.social_fund import (   # noqa: F401
    SocialFundCase,
    SocialFundCaseType,
    SocialFundStatus,
)

from app.models.disbursement_authorization import (  # noqa: F401
    DisbursementAuthorization,
    AuthorizationStatus,
    AuthorizationTrigger,
)

from app.models.credit_score_log import (  # noqa: F401
    CreditScoreLog,
)

from app.models.notification import (  # noqa: F401
    Notification,
    NotificationType,
)

__all__ = [
    # Mixins
    "AuditMixin", "NoMutationMixin", "TimestampMixin",
    # Core entities
    "Group", "InterestType",
    "User", "UserRole",
    "GroupMember",
    # Loan lifecycle
    "Loan", "LoanStatus", "LoanPurpose",
    "LoanGuarantor", "GuarantorStatus",
    "LoanRepaymentSchedule", "InstallmentStatus",
    # Meetings
    "Meeting", "MeetingStatus", "MeetingType",
    "MeetingAttendee", "AttendanceStatus",
    # Finance
    "FinancialTransaction", "TransactionType", "PaymentMethod",
    "Fine", "FineType", "FineStatus",
    "SocialFundCase", "SocialFundCaseType", "SocialFundStatus",
    # Authorization
    "DisbursementAuthorization", "AuthorizationStatus", "AuthorizationTrigger",
    # Analytics & notifications
    "CreditScoreLog",
    "Notification", "NotificationType",
]
