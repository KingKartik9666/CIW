"""Campus Finance tables (docs/03 §3.2, row `finance`).

Every table inherits core's BaseModel (TR-DAT-01) and gets row-level security in its migration
(TR-DAT-07). Foreign keys stay inside finance and use PROTECT (decision note 004); IDs of
admissions records and of users are plain UUID columns. Money is integer paise (TR-DAT-02).
Nothing is deleted (REQ-FIN-14): every lifecycle ends by status.
"""

from enum import StrEnum

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import F, Q

from campus.core.models import BaseModel
from campus.finance.domain import (
    FeeStructureStatus,
    InstalmentStatus,
    LineStatus,
    PaymentStatus,
    RefundStatus,
)


def _values(statuses: type[StrEnum]) -> list[str]:
    """The allowed values of a status column (the domain's enum is the one list)."""
    return [status.value for status in statuses]


def _choices(statuses: type[StrEnum]) -> list[tuple[str, str]]:
    return [(value, value) for value in _values(statuses)]


class FeeStructure(BaseModel):
    """REQ-FIN-01, D-22: fee heads, the scholarship rule and the instalment shares and dates of
    one programme and intake, approved by the registrar through core approvals."""

    programme_id = models.UUIDField()  # admissions programme (plain ID, note 004)
    intake_id = models.UUIDField()  # admissions intake
    name = models.CharField(max_length=120)
    source = models.CharField(max_length=200)  # REQ-ADM-09: where the rule comes from
    status = models.CharField(
        max_length=16,
        choices=_choices(FeeStructureStatus),
        default=FeeStructureStatus.PROPOSED.value,
    )
    approved_by = models.UUIDField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    # The scholarship rule (D-22, REQ-FIN-02): a whole percent of one fee head. Empty code: none.
    scholarship_code = models.CharField(max_length=32, blank=True)
    scholarship_head_code = models.CharField(max_length=32, blank=True)
    scholarship_percent = models.PositiveSmallIntegerField(default=0)
    # docs/02 §5.1: one share per instalment; instalment 1 is due on the reply date, the others
    # on these dates (one fewer than the shares).
    instalment_shares = ArrayField(models.PositiveSmallIntegerField())
    later_due_dates = ArrayField(models.DateField())

    class Meta:
        db_table = "fee_structure"
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=_values(FeeStructureStatus)), name="fee_structure_status"
            ),
            models.CheckConstraint(
                condition=Q(scholarship_percent__lte=100), name="fee_structure_percent_max_100"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.status})"


class FeeHead(BaseModel):
    fee_structure = models.ForeignKey(FeeStructure, on_delete=models.PROTECT, related_name="heads")
    code = models.CharField(max_length=32)  # for example "tuition"
    amount_paise = models.BigIntegerField()
    refundable = models.BooleanField(default=False)  # REQ-FIN-03: the library deposit

    class Meta:
        db_table = "fee_head"
        constraints = [
            models.UniqueConstraint(fields=["fee_structure", "code"], name="fee_head_unique_code"),
            models.CheckConstraint(condition=Q(amount_paise__gte=0), name="fee_head_amount_gte_0"),
        ]

    def __str__(self) -> str:
        return self.code


class FeePlan(BaseModel):
    """REQ-FIN-02: one plan per application, created with the offer (D-05).

    The names and numbers below arrive from admissions through `create_fee_plan` and
    `attach_student` (decision note 001, calls 1 and 4); finance never reads admissions.
    """

    fee_structure = models.ForeignKey(FeeStructure, on_delete=models.PROTECT, related_name="+")
    application_id = models.UUIDField()
    application_no = models.CharField(max_length=32)  # REQ-FIN-06 reference
    applicant_user_id = models.UUIDField()  # REQ-FIN-17 own view (the same account, D-20)
    student_id = models.UUIDField(null=True, blank=True)  # filled at enrolment (call 4)
    student_no = models.CharField(max_length=32, blank=True)  # REQ-FIN-06 reference
    payer_names = ArrayField(models.CharField(max_length=120))  # [applicant, guardians...]
    scholarship_code = models.CharField(max_length=32, blank=True)
    total_paise = models.BigIntegerField()
    scholarship_paise = models.BigIntegerField()
    payable_paise = models.BigIntegerField()
    deposit_paise = models.BigIntegerField()  # REQ-FIN-03: refundable part of the payable

    class Meta:
        db_table = "fee_plan"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "application_id"], name="fee_plan_one_per_application"
            ),
        ]
        indexes = [models.Index(fields=["organization", "student_id"], name="fee_plan_student")]

    def __str__(self) -> str:
        return f"Fee plan {self.id}"


class Instalment(BaseModel):
    fee_plan = models.ForeignKey(FeePlan, on_delete=models.PROTECT, related_name="instalments")
    number = models.PositiveSmallIntegerField()
    amount_paise = models.BigIntegerField()
    due_date = models.DateField()  # in the organisation's time zone (TR-DAT-03)
    status = models.CharField(
        max_length=16, choices=_choices(InstalmentStatus), default=InstalmentStatus.OPEN.value
    )

    class Meta:
        db_table = "instalment"
        constraints = [
            models.UniqueConstraint(fields=["fee_plan", "number"], name="instalment_unique_number"),
            models.CheckConstraint(
                condition=Q(amount_paise__gte=0), name="instalment_amount_gte_0"
            ),
            models.CheckConstraint(
                condition=Q(status__in=_values(InstalmentStatus)), name="instalment_status"
            ),
        ]
        indexes = [  # docs/03 §3.2
            models.Index(fields=["status", "due_date", "amount_paise"], name="instalment_open_due")
        ]

    def __str__(self) -> str:
        return f"Instalment {self.number}"


class BankAccount(BaseModel):
    """The institution's account that statements come from. No bank login or password is ever
    stored (TR-INT-01)."""

    name = models.CharField(max_length=120)

    class Meta:
        db_table = "bank_account"
        constraints = [
            models.UniqueConstraint(fields=["organization", "name"], name="bank_account_name"),
        ]

    def __str__(self) -> str:
        return self.name


class StatementImport(BaseModel):
    """One accepted statement file (REQ-FIN-04, REQ-FIN-05). A refused file leaves no row."""

    bank_account = models.ForeignKey(BankAccount, on_delete=models.PROTECT, related_name="+")
    opening_balance_paise = models.BigIntegerField()
    closing_balance_paise = models.BigIntegerField()
    line_count = models.PositiveIntegerField()
    duplicate_count = models.PositiveIntegerField()

    class Meta:
        db_table = "statement_import"

    def __str__(self) -> str:
        return f"Statement import {self.id}"


class StatementLine(BaseModel):
    """Every line of every import, `new` or `duplicate` (REQ-FIN-05, D-16)."""

    statement_import = models.ForeignKey(
        StatementImport, on_delete=models.PROTECT, related_name="lines"
    )
    bank_account = models.ForeignKey(BankAccount, on_delete=models.PROTECT, related_name="+")
    line_number = models.PositiveIntegerField()  # file line number (G0 addendum 2)
    value_date = models.DateField()
    narration = models.CharField(max_length=200)  # REQ-FIN-04
    bank_reference = models.CharField(max_length=64)
    credit_paise = models.BigIntegerField(null=True, blank=True)
    debit_paise = models.BigIntegerField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=_choices(LineStatus))

    class Meta:
        db_table = "statement_line"
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=_values(LineStatus)), name="statement_line_status"
            ),
            # G0 addendum 2: exactly one amount, a credit or a debit.
            models.CheckConstraint(
                condition=Q(credit_paise__isnull=True, debit_paise__isnull=False)
                | Q(credit_paise__isnull=False, debit_paise__isnull=True),
                name="statement_line_one_amount",
            ),
            # REQ-FIN-05: a bank reference is new only once per bank account.
            models.UniqueConstraint(
                fields=["bank_account", "bank_reference"],
                condition=Q(status=LineStatus.NEW.value),
                name="statement_line_reference_new_once",
            ),
        ]

    def __str__(self) -> str:
        return f"Line {self.line_number} ({self.status})"


class Payment(BaseModel):
    """A new credit line (REQ-FIN-05), in exactly one status of REQ-FIN-10."""

    bank_account = models.ForeignKey(BankAccount, on_delete=models.PROTECT, related_name="+")
    statement_line = models.OneToOneField(
        StatementLine, on_delete=models.PROTECT, related_name="payment"
    )
    bank_reference = models.CharField(max_length=64)
    value_date = models.DateField()
    amount_paise = models.BigIntegerField()
    narration = models.CharField(max_length=200)
    payer_name = models.CharField(max_length=200)  # decision note 006
    status = models.CharField(
        max_length=24, choices=_choices(PaymentStatus), default=PaymentStatus.IMPORTED.value
    )
    note = models.TextField(blank=True)  # REQ-FIN-09: the note of the latest decision

    class Meta:
        db_table = "payment"
        constraints = [
            models.UniqueConstraint(
                fields=["bank_account", "bank_reference"], name="payment_unique_reference"
            ),
            models.CheckConstraint(condition=Q(amount_paise__gt=0), name="payment_amount_gt_0"),
            models.CheckConstraint(
                condition=Q(status__in=_values(PaymentStatus)), name="payment_status"
            ),
        ]
        indexes = [  # docs/03 §3.2
            models.Index(fields=["organization", "status", "value_date"], name="payment_status_day")
        ]

    def __str__(self) -> str:
        return f"Payment {self.id} ({self.status})"


class MatchSuggestion(BaseModel):
    """REQ-FIN-07: the score of one payment against one open instalment, with its parts,
    reasons and formula version (docs/03 §4.2). Rank 1 is the best."""

    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="suggestions")
    instalment = models.ForeignKey(Instalment, on_delete=models.PROTECT, related_name="+")
    fee_plan = models.ForeignKey(FeePlan, on_delete=models.PROTECT, related_name="+")
    rank = models.PositiveIntegerField()
    total = models.PositiveSmallIntegerField()
    amount_points = models.PositiveSmallIntegerField()
    reference_points = models.PositiveSmallIntegerField()
    name_points = models.PositiveSmallIntegerField()
    date_points = models.PositiveSmallIntegerField()
    name_similarity = models.FloatField()
    reasons = ArrayField(models.CharField(max_length=120))
    formula_version = models.CharField(max_length=16)

    class Meta:
        db_table = "match_suggestion"
        constraints = [
            models.UniqueConstraint(
                fields=["payment", "instalment"], name="match_suggestion_once_per_instalment"
            ),
        ]

    def __str__(self) -> str:
        return f"Suggestion {self.rank} ({self.total})"


class ReceiptCounter(BaseModel):
    """REQ-FIN-13, TR-DAT-04: the last receipt number given in a year, locked when a receipt is
    issued so numbers stay unique within the year."""

    year = models.PositiveSmallIntegerField()
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "receipt_counter"
        constraints = [
            models.UniqueConstraint(fields=["organization", "year"], name="receipt_counter_year"),
        ]

    def __str__(self) -> str:
        return f"{self.year}: {self.last_number}"


class Receipt(BaseModel):
    """REQ-FIN-13: issued by a completed allocation; shown as RCT-<year>-<number>."""

    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="receipts")
    year = models.PositiveSmallIntegerField()
    number = models.PositiveIntegerField()

    class Meta:
        db_table = "receipt"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "year", "number"], name="receipt_unique_number"
            ),
        ]

    def __str__(self) -> str:
        return f"RCT-{self.year}-{self.number:04d}"


class PaymentAllocation(BaseModel):
    """REQ-FIN-11: part of a payment given to one instalment, or kept as credit on the plan's
    student when there is no instalment (REQ-FIN-12, L51). A deferred database check
    (migration 0001) keeps the sum per payment within the payment amount.

    Nothing is deleted (REQ-FIN-14): a reversal is a second row with the negative amount and
    no receipt, and the reversed row's `reversed_by` points to it (docs/03 §3.2, L50)."""

    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="allocations")
    fee_plan = models.ForeignKey(FeePlan, on_delete=models.PROTECT, related_name="allocations")
    instalment = models.ForeignKey(
        Instalment, on_delete=models.PROTECT, null=True, blank=True, related_name="allocations"
    )
    receipt = models.ForeignKey(
        Receipt, on_delete=models.PROTECT, null=True, blank=True, related_name="allocations"
    )
    reversed_by = models.OneToOneField(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="reverses"
    )
    amount_paise = models.BigIntegerField()
    note = models.TextField(blank=True)  # REQ-FIN-09
    formula_version = models.CharField(max_length=16)  # docs/03 §4.2

    class Meta:
        db_table = "payment_allocation"
        constraints = [
            # A row gives money (above 0, with its receipt) or reverses a row (below 0, with no
            # receipt, and never reversed itself).
            models.CheckConstraint(
                condition=Q(amount_paise__gt=0, receipt__isnull=False)
                | Q(amount_paise__lt=0, receipt__isnull=True, reversed_by__isnull=True),
                name="payment_allocation_sign",
            ),
        ]

    def __str__(self) -> str:
        return f"Allocation {self.id}"


class Refund(BaseModel):
    """REQ-FIN-15, D-17: a refund request and its approval by the finance head (P0 part)."""

    fee_plan = models.ForeignKey(FeePlan, on_delete=models.PROTECT, related_name="refunds")
    amount_paise = models.BigIntegerField()
    reason = models.TextField(blank=True)
    status = models.CharField(
        max_length=16, choices=_choices(RefundStatus), default=RefundStatus.REQUESTED.value
    )
    approved_by = models.UUIDField(null=True, blank=True)

    class Meta:
        db_table = "refund"
        constraints = [
            models.CheckConstraint(condition=Q(amount_paise__gt=0), name="refund_amount_gt_0"),
            models.CheckConstraint(
                condition=Q(status__in=_values(RefundStatus)), name="refund_status"
            ),
            # REQ-FIN-15, docs/03 §3.2: the creator of a refund never approves it.
            models.CheckConstraint(
                condition=Q(approved_by__isnull=True) | ~Q(approved_by=F("created_by")),
                name="refund_approver_not_creator",
            ),
        ]

    def __str__(self) -> str:
        return f"Refund {self.id} ({self.status})"
