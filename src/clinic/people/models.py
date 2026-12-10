"""S08 records: staff records, pay periods, pay accruals and their components, pay payments.

Data model, "people: Employee/PayPeriod/PayAccrual"; S08 decision record (D08-xx). Every row
here is restricted: it is read only by holders of ``payroll.read`` (``people.access``), and the
journal stays the authority for amounts; these rows say what a posted journal was for.

- ``Employee`` is a minimal staff record: a staff code and label and an optional link to a
  named account. It states no role, no headcount and no contract (AGENTS.md). Until the owner
  authorizes real staff records from the console the database accepts synthetic codes and
  labels only (D08-02, D11-18; migration 0015).
- ``PayPeriod`` belongs to one employee; periods of one employee never overlap (D08-03).
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar

from django.conf import settings
from django.db import models
from django.db.models import F, Q

from clinic.operations.models import DraftDocument


class Employee(models.Model):
    """One staff record for pay. Append-only (migration 0001)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    staff_code = models.CharField(max_length=32, unique=True)
    label = models.CharField(max_length=120)
    person = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    # D08-02, D11-18: a synthetic code and label unless the owner has authorized real staff
    # records; a trigger (migration 0015) checks it, since a check constraint cannot read the
    # authorization.

    def __str__(self) -> str:
        return self.staff_code


class PayPeriod(models.Model):
    """A pay period of one employee: start and end dates, both included. Append-only."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="periods")
    start = models.DateField()
    end = models.DateField()
    created_at = models.DateTimeField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["employee", "start", "end"], name="people_period_unique"
            ),
            models.CheckConstraint(condition=Q(end__gte=F("start")), name="people_period_order"),
        ]

    def __str__(self) -> str:
        return f"{self.start:%Y-%m-%d} to {self.end:%Y-%m-%d}"


# --- pay accruals -----------------------------------------------------------------------------

# D08-05 (PROPOSED under Q-09): one accrual type until the clinic names its kinds of pay.
ACCRUAL_TYPES = [("regular", "regular pay")]
# D08-06 (PROPOSED under Q-09): manual lines that raise or lower the agreed base amount, each
# with a reason and approved with the accrual. Never derived from a stock case or a discrepancy.
COMPONENT_KINDS = [("addition", "addition"), ("reduction", "reduction")]


class PayAccrual(DraftDocument):
    """One version of a pay accrual for an employee and a pay period.

    Lifecycle (data model, "States"): DRAFT, the maker's saved work with no effect; POSTED, set
    by the approval command, which posts payroll expense against payroll payable under a
    restricted document; ABANDONED. REVERSED is calculated (the version's document was reversed),
    as are paid, partial and unpaid.

    Version 1 is the original (``corrects`` empty, with the source reference). A correction is a
    later version: ``corrects`` names the original, ``previous`` the version it replaces, and its
    approval posts only the difference (``delta_minor``) between its net and the net it replaces:
    an increase as a new obligation, a reduction as a ``pay_reduction`` settlement allocated to
    the chain's obligations (D08-09). Posted and abandoned rows never change (migration guard).
    """

    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="+")
    period = models.ForeignKey(PayPeriod, on_delete=models.PROTECT, related_name="+")
    accrual_type = models.CharField(max_length=16, choices=ACCRUAL_TYPES, default="regular")
    base_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    source_reference = models.CharField(max_length=64, blank=True)
    source_key = models.CharField(max_length=64, blank=True)
    due_date = models.DateField(null=True, blank=True)
    reason = models.CharField(max_length=300, blank=True)
    corrects = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="corrections"
    )
    previous = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    version_no = models.PositiveSmallIntegerField(default=1)
    # Set by the approval (the posted version's figures, as the journal recorded them).
    net_minor = models.BigIntegerField(null=True, blank=True)
    delta_minor = models.BigIntegerField(null=True, blank=True)
    policy_version = models.CharField(max_length=32, blank=True)
    obligation = models.OneToOneField(
        "clinic_finance.Obligation",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    reduction = models.OneToOneField(
        "clinic_finance.Settlement",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=Q(base_minor__gte=0), name="people_accrual_base"),
            models.CheckConstraint(
                condition=Q(accrual_type__in=[k for k, _ in ACCRUAL_TYPES]),
                name="people_accrual_type",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["draft", "posted", "abandoned"]),
                name="people_accrual_status",
            ),
            # The original carries the source; a correction carries a reason and its chain.
            models.CheckConstraint(
                condition=(
                    Q(corrects__isnull=True, previous__isnull=True, version_no=1)
                    & ~Q(source_key="")
                )
                | (
                    Q(corrects__isnull=False, previous__isnull=False, version_no__gte=2)
                    & ~Q(reason="")
                ),
                name="people_accrual_version_shape",
            ),
            models.CheckConstraint(
                condition=~Q(status="posted")
                | (
                    Q(net_minor__gte=0, delta_minor__isnull=False, posted_document__isnull=False)
                    & ~Q(policy_version="")
                ),
                name="people_accrual_posted_figures",
            ),
            # One source and one employee-period-type per original still standing: a draft or a
            # posting not reversed. An abandoned draft or a fully reversed original frees both
            # (D08-07, gate G08-01). Reversal is calculated, so a partial unique index cannot
            # see it: migration 0010 checks this in an insert trigger under advisory locks.
            # Two corrections approved from the same version cannot both post (D08-10).
            models.UniqueConstraint(
                fields=["corrects", "version_no"],
                condition=Q(status="posted"),
                name="people_accrual_one_posted_version",
            ),
        ]

    def __str__(self) -> str:
        return f"pay accrual v{self.version_no}"


class PayComponent(models.Model):
    """One manual line of a draft accrual: an addition or a reduction with a label and a
    reason. Lines change only while their accrual is a draft (migration guard)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    accrual = models.ForeignKey(PayAccrual, on_delete=models.PROTECT, related_name="components")
    line_no = models.PositiveSmallIntegerField()
    kind = models.CharField(max_length=10, choices=COMPONENT_KINDS)
    label = models.CharField(max_length=80)
    amount_minor = models.BigIntegerField()
    reason = models.CharField(max_length=300)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(fields=["accrual", "line_no"], name="people_component_line"),
            models.CheckConstraint(condition=Q(amount_minor__gt=0), name="people_component_amount"),
            models.CheckConstraint(
                condition=Q(kind__in=[k for k, _ in COMPONENT_KINDS]), name="people_component_kind"
            ),
            models.CheckConstraint(
                condition=~Q(reason="") & ~Q(label=""), name="people_component_reason"
            ),
        ]

    def __str__(self) -> str:
        # No amount: a string form ends up in logs and error pages (gate G08-18).
        return f"{self.kind} line {self.line_no}"

    @property
    def signed_minor(self) -> int:
        return self.amount_minor if self.kind == "addition" else -self.amount_minor


# --- pay payments -----------------------------------------------------------------------------


class PayPayment(models.Model):
    """Money paid to one employee under a restricted pay-payment document, through S07's
    ``cash.pay_out`` (its ``Payment`` row, settlement and allocations). Append-only."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.OneToOneField(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="+")
    payment = models.OneToOneField(
        "clinic_finance.Payment", on_delete=models.PROTECT, related_name="+"
    )
    amount_minor = models.BigIntegerField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=Q(amount_minor__gt=0), name="people_payment_amount"),
        ]

    def __str__(self) -> str:
        return f"pay payment {self.amount_minor}"


class PayPaymentLine(models.Model):
    """The part of a pay payment allocated to one accrual (its original version; the ledger
    spreads it over the chain's obligations). Append-only; the lines add up to the payment."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    pay_payment = models.ForeignKey(PayPayment, on_delete=models.PROTECT, related_name="lines")
    accrual = models.ForeignKey(PayAccrual, on_delete=models.PROTECT, related_name="+")
    amount_minor = models.BigIntegerField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["pay_payment", "accrual"], name="people_payment_line_once"
            ),
            models.CheckConstraint(condition=Q(amount_minor__gt=0), name="people_payment_line"),
        ]

    def __str__(self) -> str:
        return f"{self.amount_minor} to {self.accrual_id}"


class PayOpeningLine(models.Model):
    """The part of a pay payment allocated to one opening obligation of its employee (S10's
    opening unpaid pay; wave board G10-20, D08-25). Append-only; with the accrual lines it adds
    up to the payment. The opening already holds the pay as payable, so paying it settles the
    payable and never books payroll expense (T11)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    pay_payment = models.ForeignKey(
        PayPayment, on_delete=models.PROTECT, related_name="opening_lines"
    )
    obligation = models.ForeignKey(
        "clinic_finance.Obligation", on_delete=models.PROTECT, related_name="+"
    )
    amount_minor = models.BigIntegerField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["pay_payment", "obligation"], name="people_opening_line_once"
            ),
            models.CheckConstraint(condition=Q(amount_minor__gt=0), name="people_opening_line"),
        ]

    def __str__(self) -> str:
        return f"{self.amount_minor} to opening {self.obligation_id}"
