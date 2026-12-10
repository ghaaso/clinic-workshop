"""The narrow operational double-entry journal, obligations and allocations (S02; A07).

This is not a statutory accounting, tax or profit system (data model, "Monetary engine").
Typed commands of later slices (supplier invoices S06, expenses and cash S07, pay S08) generate
the entries through clinic.finance.ledger; there is no manual-journal screen. Only finance writes
these tables. Amounts are signed bigint minor units of the one configured currency (G00-08:
every stored amount carries the currency code, and a database trigger refuses any code other
than the ClinicConfig currency).

Posted rows are immutable (migration 0002): journals, lines, obligations, settlements and
allocations are never updated or deleted; a reversal or an unallocation is a new linked row.
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar

from django.db import models
from django.db.models import F, Q

from clinic.operations.models import DraftDocument

ACCOUNT_CATEGORIES = [
    ("cash", "cash or bank"),
    ("supplier_payable", "supplier payable"),
    ("supplier_advance", "supplier advance"),
    ("expense_payable", "expense payable"),
    ("payroll_payable", "payroll payable"),
    ("purchases_control", "purchases control"),
    ("operating_expense", "operating expense"),
    ("payroll_expense", "payroll expense"),
    ("sales_receipt_control", "recorded sales-receipt control"),
    ("unclassified_receipt_control", "unclassified-receipt control"),
    ("opening_control", "opening control"),
    ("correction_control", "authorized correction control"),
]
ACCOUNT_CATEGORY_NAMES = [name for name, _ in ACCOUNT_CATEGORIES]


class Account(models.Model):
    """A ledger account of one category. ``restricted`` accounts (one that pays salaries)
    expose their history only to people with the matching restricted capability."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=120)
    category = models.CharField(max_length=32, choices=ACCOUNT_CATEGORIES)
    currency_code = models.CharField(max_length=3)
    restricted = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(category__in=ACCOUNT_CATEGORY_NAMES), name="finance_account_category"
            ),
            models.CheckConstraint(condition=~Q(code=""), name="finance_account_has_code"),
        ]
        ordering: ClassVar[list[str]] = ["code"]

    def __str__(self) -> str:
        return f"{self.code} {self.name}"


class Journal(models.Model):
    """One balanced entry of a posted document for one purpose (debits equal credits at
    commit; at least two lines; one currency). ``revision`` numbers later entries of the same
    purpose; a reversal journal points at the journal it mirrors."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    purpose = models.CharField(max_length=32)
    revision = models.PositiveIntegerField(default=1)
    currency_code = models.CharField(max_length=3)
    posting_date = models.DateField()
    reversal_of = models.OneToOneField(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="reversed_by"
    )
    posted_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["document", "purpose", "revision"], name="finance_journal_source_unique"
            ),
            models.CheckConstraint(condition=Q(revision__gte=1), name="finance_journal_revision"),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["posting_date"], name="finance_journal_date"),
        ]

    def __str__(self) -> str:
        return f"{self.purpose} r{self.revision}"


class JournalLine(models.Model):
    """Exactly one positive side: a debit or a credit, in minor units."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    journal = models.ForeignKey(Journal, on_delete=models.PROTECT, related_name="lines")
    line_no = models.PositiveIntegerField()
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    debit_minor = models.BigIntegerField(default=0)
    credit_minor = models.BigIntegerField(default=0)
    currency_code = models.CharField(max_length=3)
    obligation = models.ForeignKey(
        "Obligation", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    counterparty_kind = models.CharField(max_length=16, blank=True)
    counterparty_id = models.UUIDField(null=True, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(fields=["journal", "line_no"], name="finance_line_unique"),
            models.CheckConstraint(
                condition=(Q(debit_minor__gt=0) & Q(credit_minor=0))
                | (Q(debit_minor=0) & Q(credit_minor__gt=0)),
                name="finance_line_one_side",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["account", "journal"], name="finance_line_account"),
        ]
        ordering: ClassVar[list[str]] = ["journal", "line_no"]

    def __str__(self) -> str:
        return f"{self.debit_minor}/{self.credit_minor}"


COUNTERPARTY_KINDS = [("supplier", "supplier"), ("payee", "payee"), ("employee", "employee")]
OBLIGATION_KINDS = [
    ("supplier_invoice", "supplier invoice"),
    ("expense", "expense"),
    ("pay_accrual", "pay accrual"),
    ("opening", "opening obligation"),
    # S06 (D06-11): a supplier's refund, settled at once from the advance or credit it repays.
    ("supplier_refund", "supplier refund"),
]
SETTLEMENT_KINDS = [
    ("payment", "payment"),
    ("supplier_credit", "supplier credit"),
    ("advance_application", "advance application"),
    ("opening", "opening settlement"),
    ("pay_reduction", "pay reduction"),  # S08 D08-09: a correction that lowers an accrual
]


class Obligation(models.Model):
    """An amount owed to one counterparty, recognized by a posted document (the base row that
    S06-S08's typed invoices, expenses and pay accruals point at). It is void once its
    document is reversed; reversal is refused while allocations remain."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    kind = models.CharField(max_length=24, choices=OBLIGATION_KINDS)
    counterparty_kind = models.CharField(max_length=16, choices=COUNTERPARTY_KINDS)
    counterparty_id = models.UUIDField()
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    due_date = models.DateField(null=True, blank=True)
    restricted = models.BooleanField(default=False)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0), name="finance_obligation_positive"
            ),
            models.CheckConstraint(
                condition=Q(kind__in=[k for k, _ in OBLIGATION_KINDS]),
                name="finance_obligation_kind",
            ),
            models.CheckConstraint(
                condition=Q(counterparty_kind__in=[k for k, _ in COUNTERPARTY_KINDS]),
                name="finance_obligation_counterparty_kind",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(
                fields=["counterparty_kind", "counterparty_id", "due_date"],
                name="finance_obligation_due",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind} {self.amount_minor}"


class Settlement(models.Model):
    """Money or credit that can be allocated to obligations of the same counterparty (a
    payment, a supplier credit, an advance application). Allocations plus the unallocated
    remainder equal its amount; allocations never exceed it."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    kind = models.CharField(max_length=24, choices=SETTLEMENT_KINDS)
    counterparty_kind = models.CharField(max_length=16, choices=COUNTERPARTY_KINDS)
    counterparty_id = models.UUIDField()
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    restricted = models.BooleanField(default=False)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0), name="finance_settlement_positive"
            ),
            models.CheckConstraint(
                condition=Q(kind__in=[k for k, _ in SETTLEMENT_KINDS]),
                name="finance_settlement_kind",
            ),
            models.CheckConstraint(
                condition=Q(counterparty_kind__in=[k for k, _ in COUNTERPARTY_KINDS]),
                name="finance_settlement_counterparty_kind",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind} {self.amount_minor}"


class Allocation(models.Model):
    """Part of a settlement applied to one obligation (positive), or a released earlier
    allocation (negative, linked by ``reversal_of``). Per obligation and per settlement the
    sum stays between zero and the amount (checked at commit, under the rows' locks)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    settlement = models.ForeignKey(Settlement, on_delete=models.PROTECT, related_name="+")
    obligation = models.ForeignKey(Obligation, on_delete=models.PROTECT, related_name="+")
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    reversal_of = models.OneToOneField(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="reversed_by"
    )

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=(Q(amount_minor__gt=0) & Q(reversal_of__isnull=True))
                | (Q(amount_minor__lt=0) & Q(reversal_of__isnull=False)),
                name="finance_allocation_sign",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.amount_minor} to {self.obligation_id}"


# --- S07: cash accounts, expenses, receipts, transfers and cash closes -----------------------
#
# Typed records of S07's posted documents (S07 decision record, D07-01 onwards). Each points at
# the PostedDocument that booked it (one to one) and at the obligations and settlements the
# finance ledger wrote for it; the journal stays the authority for amounts, these rows say what
# the money was for. All are append-only (migration 0005): a mistake is reversed through the
# generic reversal or corrected by a new document, never edited.

CASH_KINDS = [("till", "physical till"), ("bank", "bank account")]
PAYMENT_PURPOSES = [("expense", "expense"), ("supplier", "supplier"), ("pay", "pay")]
RECEIPT_CLASSES = [
    ("sales", "recorded sales receipt"),
    ("unclassified", "unclassified receipt"),
]
REFERENCE_SOURCES = [
    ("", "no reference"),
    ("bill_book", "handwritten bill book"),
    ("external_system", "external patient-entry system"),
    ("slip", "cash slip or other document"),
]


class CashAccount(models.Model):
    """An account money is physically held in: a till (cash drawer) or a bank account.

    It wraps one ledger ``Account`` of category ``cash``; the posted journal is its balance.
    Its recorded balance never goes below zero (D07-04; checked by the commands and by a
    deferred database check). ``pays_salaries`` marks a shared account whose history would
    reveal pay amounts: its balance, history and closes need ``cash.full`` (contracts,
    "Capability model").
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    account = models.OneToOneField(Account, on_delete=models.PROTECT, related_name="cash_account")
    kind = models.CharField(max_length=8, choices=CASH_KINDS)
    pays_salaries = models.BooleanField(default=False)
    created_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(kind__in=[k for k, _ in CASH_KINDS]), name="finance_cash_kind"
            ),
        ]

    def __str__(self) -> str:
        return f"cash account {self.account_id}"


class Payee(models.Model):
    """Someone an expense is owed to (counterparty kind ``payee``). Separate from suppliers, so
    a supplier payment can never be allocated to an expense (D07-06)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120)
    name_key = models.CharField(max_length=120, unique=True)
    created_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=~Q(name_key=""), name="finance_payee_has_name"),
        ]
        ordering: ClassVar[list[str]] = ["name_key"]

    def __str__(self) -> str:
        return self.name


class ExpenseCategory(models.Model):
    """A permitted expense category and the operating-expense account it is recognized in."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=120)
    expense_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=~Q(code=""), name="finance_category_has_code"),
        ]
        ordering: ClassVar[list[str]] = ["name"]

    def __str__(self) -> str:
        return self.name


class Expense(models.Model):
    """An expense recognized once: operating expense against expense payable, with the
    obligation its payments are allocated to. A payment is a separate ``Payment``."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.OneToOneField(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    category = models.ForeignKey(ExpenseCategory, on_delete=models.PROTECT, related_name="+")
    payee = models.ForeignKey(Payee, on_delete=models.PROTECT, related_name="+")
    obligation = models.OneToOneField(Obligation, on_delete=models.PROTECT, related_name="+")
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    documented_date = models.DateField()
    due_date = models.DateField(null=True, blank=True)
    reference = models.CharField(max_length=64, blank=True)
    reference_key = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0), name="finance_expense_positive"
            ),
        ]

    def __str__(self) -> str:
        return f"expense {self.amount_minor}"


class Payment(models.Model):
    """Money paid out of one cash account to a counterparty, as a settlement allocated to their
    obligations. S07 posts ``expense`` payments; S06 and S08 post ``supplier`` and ``pay``
    payments through the same service (D07-12)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.OneToOneField(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    purpose = models.CharField(max_length=16, choices=PAYMENT_PURPOSES)
    cash_account = models.ForeignKey(CashAccount, on_delete=models.PROTECT, related_name="+")
    settlement = models.OneToOneField(Settlement, on_delete=models.PROTECT, related_name="+")
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    paid_date = models.DateField()
    reference = models.CharField(max_length=64, blank=True)
    restricted = models.BooleanField(default=False)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0), name="finance_payment_positive"
            ),
            models.CheckConstraint(
                condition=Q(purpose__in=[k for k, _ in PAYMENT_PURPOSES]),
                name="finance_payment_purpose",
            ),
        ]

    def __str__(self) -> str:
        return f"payment {self.amount_minor}"


class CashReceipt(models.Model):
    """Actual cash received into one account, linked to an external reference when there is
    one. ``classification`` is the class at posting; a later ``ReceiptClassification`` moves an
    unclassified receipt to a recorded sales receipt (D07-08). A bill reference is a link, not
    proof of cash, and no receivable is created."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.OneToOneField(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    cash_account = models.ForeignKey(CashAccount, on_delete=models.PROTECT, related_name="+")
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    received_date = models.DateField()
    classification = models.CharField(max_length=16, choices=RECEIPT_CLASSES)
    reference_source = models.CharField(max_length=16, choices=REFERENCE_SOURCES, blank=True)
    reference = models.CharField(max_length=64, blank=True)
    reference_key = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0), name="finance_receipt_positive"
            ),
            models.CheckConstraint(
                condition=Q(classification__in=[k for k, _ in RECEIPT_CLASSES]),
                name="finance_receipt_class",
            ),
            models.CheckConstraint(
                condition=Q(reference_source__in=[k for k, _ in REFERENCE_SOURCES]),
                name="finance_receipt_source",
            ),
            # A recorded sales receipt always names its sales reference.
            models.CheckConstraint(
                condition=~Q(classification="sales") | ~Q(reference_key=""),
                name="finance_receipt_sales_has_reference",
            ),
            models.CheckConstraint(
                condition=Q(reference_key="", reference_source="")
                | (~Q(reference_key="") & ~Q(reference_source="")),
                name="finance_receipt_reference_has_source",
            ),
        ]

    def __str__(self) -> str:
        return f"receipt {self.amount_minor}"


class ReceiptClassification(models.Model):
    """Moves one unclassified receipt to a recorded sales receipt with its sales reference
    (journal: unclassified-receipt control to sales-receipt control; no cash effect)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.OneToOneField(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    receipt = models.ForeignKey(CashReceipt, on_delete=models.PROTECT, related_name="+")
    from_class = models.CharField(max_length=16, choices=RECEIPT_CLASSES)
    to_class = models.CharField(max_length=16, choices=RECEIPT_CLASSES)
    reference_source = models.CharField(max_length=16, choices=REFERENCE_SOURCES)
    reference = models.CharField(max_length=64)
    reference_key = models.CharField(max_length=64)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(from_class="unclassified", to_class="sales")
                & ~Q(reference_key="")
                & ~Q(reference_source=""),
                name="finance_classification_to_sales",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.from_class} to {self.to_class}"


class CashTransfer(models.Model):
    """Money moved between two cash accounts: one balanced journal, neither income nor
    expense, so consolidated cash is unchanged."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.OneToOneField(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    source = models.ForeignKey(CashAccount, on_delete=models.PROTECT, related_name="+")
    target = models.ForeignKey(CashAccount, on_delete=models.PROTECT, related_name="+")
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    transfer_date = models.DateField()
    reference = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0), name="finance_transfer_positive"
            ),
            models.CheckConstraint(
                condition=~Q(source=F("target")), name="finance_transfer_two_accounts"
            ),
        ]

    def __str__(self) -> str:
        return f"transfer {self.amount_minor}"


class CashClose(models.Model):
    """Expected against counted cash for one account at a cutoff date.

    ``expected_minor`` is the posted journal's balance of the account through the cutoff, read
    under the account's lock; ``counted_minor`` is what was counted, entered independently and
    never derived from the journal. The variance is shown, never posted: a close changes no
    cash and no stock (D07-14). One close per account and cutoff date.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.OneToOneField(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    cash_account = models.ForeignKey(CashAccount, on_delete=models.PROTECT, related_name="+")
    cutoff_date = models.DateField()
    expected_minor = models.BigIntegerField()
    counted_minor = models.BigIntegerField()
    variance_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    evidence = models.CharField(max_length=120)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["cash_account", "cutoff_date"], name="finance_close_one_per_cutoff"
            ),
            models.CheckConstraint(
                condition=Q(counted_minor__gte=0), name="finance_close_counted_nonnegative"
            ),
            models.CheckConstraint(
                condition=Q(variance_minor=F("counted_minor") - F("expected_minor")),
                name="finance_close_variance",
            ),
            models.CheckConstraint(condition=~Q(evidence=""), name="finance_close_evidence"),
        ]

    def __str__(self) -> str:
        return f"close {self.cutoff_date}"


class CashCloseReview(models.Model):
    """A second person's review of a cash close (maker and reviewer stay separate)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.OneToOneField(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    close = models.OneToOneField(CashClose, on_delete=models.PROTECT, related_name="review")
    note = models.CharField(max_length=300, blank=True)

    def __str__(self) -> str:
        return f"review of {self.close_id}"


class CashCorrection(models.Model):
    """An authorized correction of an account's recorded cash towards a reviewed close's count,
    with its reason and source. Positive raises recorded cash (cash against the correction
    control), negative lowers it. Never more than the close's variance, never automatic."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.OneToOneField(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    close = models.ForeignKey(CashClose, on_delete=models.PROTECT, related_name="+")
    cash_account = models.ForeignKey(CashAccount, on_delete=models.PROTECT, related_name="+")
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    reason = models.CharField(max_length=300)
    source = models.CharField(max_length=120)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=~Q(amount_minor=0), name="finance_correction_nonzero"),
            models.CheckConstraint(condition=~Q(reason=""), name="finance_correction_reason"),
            models.CheckConstraint(condition=~Q(source=""), name="finance_correction_source"),
        ]

    def __str__(self) -> str:
        return f"correction {self.amount_minor}"


# --- S06: supplier invoices, matches and cost revisions ---------------------------------------
#
# Typed records of S06's supplier documents (S06 decision record, D06-xx). A supplier invoice is
# a draft (``DraftDocument``) that its maker builds in two steps and that is posted once through
# the kernel; its lines are matched to accepted quantity on posted receipt lines with zero
# tolerance: the lines add up to the invoice total exactly, and a line without a receipt or a
# quantity beyond what is still unbilled is a variance that a second person reviews at posting.
# ``InvoiceMatch`` and ``CostRevision`` are written at posting and never change (migration
# 0009). A cost here is an analytical estimate in minor units per base unit, not money.

INVOICE_LINE_KINDS = [
    ("receipt", "matched to a receipt line"),
    ("charge", "charge without a receipt line"),
]


class SupplierInvoice(DraftDocument):
    """A supplier's invoice as entered from the paper: draft until posted, then frozen.

    Posting recognizes one ``supplier_invoice`` obligation of ``stated_total_minor`` (purchases
    control against supplier payable). ``reviewed_by`` is the second person who accepted the
    variance (charge lines, quantity beyond the unbilled accepted quantity); it stays empty for
    an invoice that matches exactly."""

    supplier = models.ForeignKey(
        "clinic_purchasing.Supplier", on_delete=models.PROTECT, related_name="+"
    )
    reference = models.CharField(max_length=64)
    reference_key = models.CharField(max_length=64)
    invoice_date = models.DateField()
    due_date = models.DateField(null=True, blank=True)
    stated_total_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    mismatch_reason = models.CharField(max_length=300, blank=True)
    obligation = models.OneToOneField(
        Obligation, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    reviewed_by = models.ForeignKey(
        "clinic_identity.User", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(stated_total_minor__gt=0), name="finance_invoice_total_positive"
            ),
            models.CheckConstraint(
                condition=~Q(reference_key=""), name="finance_invoice_has_reference"
            ),
            models.CheckConstraint(
                condition=Q(status__in=["draft", "posted", "abandoned"]),
                name="finance_invoice_status",
            ),
            models.CheckConstraint(
                condition=(
                    Q(status="posted")
                    & Q(posted_document__isnull=False)
                    & Q(obligation__isnull=False)
                )
                | (~Q(status="posted") & Q(posted_document__isnull=True)),
                name="finance_invoice_posted_link",
            ),
            # The variance reviewer is never the person who entered the invoice.
            models.CheckConstraint(
                condition=Q(reviewed_by__isnull=True) | ~Q(reviewed_by=F("created_by")),
                name="finance_invoice_reviewer_not_maker",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["supplier", "reference_key"], name="finance_invoice_reference"),
            models.Index(fields=["supplier", "status"], name="finance_invoice_supplier"),
        ]

    def __str__(self) -> str:
        return f"invoice {self.reference}"


class SupplierInvoiceLine(models.Model):
    """One amount line of an invoice draft: matched to a posted receipt line (base quantity and
    amount) or a charge without a receipt (description and amount, a variance)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invoice = models.ForeignKey(SupplierInvoice, on_delete=models.PROTECT, related_name="lines")
    line_no = models.PositiveIntegerField()
    kind = models.CharField(max_length=8, choices=INVOICE_LINE_KINDS)
    receipt_line = models.ForeignKey(
        "clinic_purchasing.DeliveryCheckLine",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    quantity = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    amount_minor = models.BigIntegerField()
    description = models.CharField(max_length=120, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(fields=["invoice", "line_no"], name="finance_invoice_line_no"),
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0), name="finance_invoice_line_positive"
            ),
            models.CheckConstraint(
                condition=(Q(kind="receipt") & Q(receipt_line__isnull=False) & Q(quantity__gt=0))
                | (
                    Q(kind="charge")
                    & Q(receipt_line__isnull=True)
                    & Q(quantity__isnull=True)
                    & ~Q(description="")
                ),
                name="finance_invoice_line_kind",
            ),
        ]
        ordering: ClassVar[list[str]] = ["invoice", "line_no"]

    def __str__(self) -> str:
        return f"line {self.line_no}"


class InvoiceMatch(models.Model):
    """A posted invoice line matched to a receipt line: the quantity billed, what was still
    unbilled before it, and the part beyond that (``over_quantity``, a reviewed variance)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    invoice_line = models.OneToOneField(
        SupplierInvoiceLine, on_delete=models.PROTECT, related_name="match"
    )
    receipt_line = models.ForeignKey(
        "clinic_purchasing.DeliveryCheckLine", on_delete=models.PROTECT, related_name="+"
    )
    layer = models.ForeignKey(
        "clinic_inventory.StockLayer",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    quantity = models.DecimalField(max_digits=20, decimal_places=6)
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    unbilled_before = models.DecimalField(max_digits=20, decimal_places=6)
    over_quantity = models.DecimalField(max_digits=20, decimal_places=6)
    # The receipt line's cost the price was compared with (none on a first invoice of a receipt
    # without a cost), and the amount less the quantity at that cost: non-zero is a reviewed
    # variance (root gate G06-04).
    reference_unit_cost = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    price_difference_minor = models.BigIntegerField(default=0)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=Q(quantity__gt=0), name="finance_match_quantity"),
            models.CheckConstraint(condition=Q(amount_minor__gt=0), name="finance_match_amount"),
            models.CheckConstraint(
                condition=Q(over_quantity__gte=0) & Q(over_quantity__lte=F("quantity")),
                name="finance_match_over_range",
            ),
        ]

    def __str__(self) -> str:
        return f"match {self.quantity}"


class CostRevision(models.Model):
    """A receipt layer's estimated unit cost changed by a posted invoice (data model, "Known
    cost revisions"): the previous estimate (``None``: unknown), the new one (the layer's live
    matched amount over its live matched quantity, rounded half up once to six decimals), the
    layer's remaining and consumed quantity when it was revised and, where the previous cost was
    known, the explicit cost deltas for both. Analytical only: no journal, no cash, no change to
    any movement or layer."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    layer = models.ForeignKey(
        "clinic_inventory.StockLayer", on_delete=models.PROTECT, related_name="+"
    )
    previous_unit_cost_minor = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    unit_cost_minor = models.DecimalField(max_digits=20, decimal_places=6)
    matched_quantity = models.DecimalField(max_digits=20, decimal_places=6)
    matched_amount_minor = models.BigIntegerField()
    remaining_at = models.DecimalField(max_digits=20, decimal_places=6)
    consumed_at = models.DecimalField(max_digits=20, decimal_places=6)
    remaining_delta_minor = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    consumed_delta_minor = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    reason = models.CharField(max_length=120)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(fields=["document", "layer"], name="finance_revision_once"),
            models.CheckConstraint(
                condition=Q(unit_cost_minor__gte=0), name="finance_revision_cost_nonnegative"
            ),
            models.CheckConstraint(
                condition=Q(matched_quantity__gt=0), name="finance_revision_matched"
            ),
            # Deltas exist exactly when the previous cost was known.
            models.CheckConstraint(
                condition=(
                    Q(previous_unit_cost_minor__isnull=True)
                    & Q(remaining_delta_minor__isnull=True)
                    & Q(consumed_delta_minor__isnull=True)
                )
                | (
                    Q(previous_unit_cost_minor__isnull=False)
                    & Q(remaining_delta_minor__isnull=False)
                    & Q(consumed_delta_minor__isnull=False)
                ),
                name="finance_revision_deltas",
            ),
            models.CheckConstraint(condition=~Q(reason=""), name="finance_revision_reason"),
        ]

    def __str__(self) -> str:
        return f"cost {self.previous_unit_cost_minor} to {self.unit_cost_minor}"


# --- S06: supplier credits and opening balances -----------------------------------------------

CREDIT_BASES = [
    ("return", "goods returned to the supplier"),
    ("price", "price or billing adjustment"),
    ("other", "other stated reason"),
]


class SupplierCredit(models.Model):
    """A supplier's credit note recognized against the supplier's payable (S06, D06-07): one
    ``supplier_credit`` settlement that is applied to the supplier's invoices and openings now
    or later. It has no stock effect; goods sent back are a separate return document, and a
    credit for them is linked to that return, never inferred from it. Append-only."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.OneToOneField(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    supplier = models.ForeignKey(
        "clinic_purchasing.Supplier", on_delete=models.PROTECT, related_name="+"
    )
    settlement = models.OneToOneField(Settlement, on_delete=models.PROTECT, related_name="+")
    basis = models.CharField(max_length=8, choices=CREDIT_BASES)
    reference = models.CharField(max_length=64)
    reference_key = models.CharField(max_length=64)
    credit_date = models.DateField()
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    evidence = models.CharField(max_length=300)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=Q(amount_minor__gt=0), name="finance_credit_positive"),
            models.CheckConstraint(
                condition=Q(basis__in=[k for k, _ in CREDIT_BASES]), name="finance_credit_basis"
            ),
            models.CheckConstraint(
                condition=~Q(reference_key="") & ~Q(evidence=""),
                name="finance_credit_reference_and_evidence",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["supplier", "reference_key"], name="finance_credit_reference"),
        ]

    def __str__(self) -> str:
        return f"credit {self.reference}"


OPENING_KINDS = [
    ("payable", "opening payable"),
    ("advance", "opening advance"),
    ("credit", "opening credit"),
]
OPENING_BASES = [("aggregate", "aggregate balance"), ("detailed", "one open item")]


class SupplierOpening(DraftDocument):
    """A supplier balance carried in at a cutoff (S06, D06-08; data model "Opening entries").

    PROPOSED evidence: its amount is what the cited statement or record says, entered by one
    person and posted by another. A payable opening is an ``opening`` obligation (opening
    control debited, supplier payable credited, no purchases again); an advance or credit
    opening is an ``opening`` settlement (supplier advance or payable debited, opening control
    credited). A supplier's openings of one kind are one aggregate balance or detailed open
    items, never both, and all share one cutoff.
    """

    supplier = models.ForeignKey(
        "clinic_purchasing.Supplier", on_delete=models.PROTECT, related_name="+"
    )
    kind = models.CharField(max_length=8, choices=OPENING_KINDS)
    basis = models.CharField(max_length=10, choices=OPENING_BASES)
    cutoff_date = models.DateField()
    reference = models.CharField(max_length=64, blank=True)
    reference_key = models.CharField(max_length=64, blank=True)
    item_date = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    evidence = models.CharField(max_length=300)
    reviewed_by = models.ForeignKey(
        "clinic_identity.User", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    obligation = models.OneToOneField(
        Obligation, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    settlement = models.OneToOneField(
        Settlement, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0), name="finance_opening_positive"
            ),
            models.CheckConstraint(
                condition=Q(kind__in=[k for k, _ in OPENING_KINDS]), name="finance_opening_kind"
            ),
            models.CheckConstraint(
                condition=Q(basis__in=[k for k, _ in OPENING_BASES]),
                name="finance_opening_basis",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["draft", "posted", "abandoned"]),
                name="finance_opening_status",
            ),
            models.CheckConstraint(condition=~Q(evidence=""), name="finance_opening_evidence"),
            models.CheckConstraint(
                condition=Q(basis="aggregate") | ~Q(reference_key=""),
                name="finance_opening_item_reference",
            ),
            models.CheckConstraint(
                condition=Q(kind="payable") | Q(due_date__isnull=True),
                name="finance_opening_due_payable",
            ),
            models.CheckConstraint(
                condition=(
                    Q(status="posted")
                    & Q(posted_document__isnull=False)
                    & Q(reviewed_by__isnull=False)
                    & (
                        (
                            Q(kind="payable")
                            & Q(obligation__isnull=False)
                            & Q(settlement__isnull=True)
                        )
                        | (
                            ~Q(kind="payable")
                            & Q(obligation__isnull=True)
                            & Q(settlement__isnull=False)
                        )
                    )
                )
                | (
                    ~Q(status="posted")
                    & Q(posted_document__isnull=True)
                    & Q(obligation__isnull=True)
                    & Q(settlement__isnull=True)
                ),
                name="finance_opening_posted_link",
            ),
            models.CheckConstraint(
                condition=Q(reviewed_by__isnull=True) | ~Q(reviewed_by=F("created_by")),
                name="finance_opening_reviewer_not_maker",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["supplier", "kind", "status"], name="finance_opening_supplier"),
        ]

    def __str__(self) -> str:
        return f"opening {self.kind} {self.amount_minor}"


# --- S06: applications of unapplied credits and advances, and supplier refunds ----------------

APPLICATION_KINDS = [("advance", "advance"), ("credit", "credit")]


class SettlementApplication(models.Model):
    """An unapplied supplier advance or credit applied later to the supplier's invoices or
    payable openings (S06, D06-10). The allocations under its document say which ones; an
    advance application also moves the amount from supplier advance to supplier payable.
    Append-only."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.OneToOneField(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    supplier = models.ForeignKey(
        "clinic_purchasing.Supplier", on_delete=models.PROTECT, related_name="+"
    )
    settlement = models.ForeignKey(Settlement, on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=8, choices=APPLICATION_KINDS)
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0), name="finance_application_positive"
            ),
            models.CheckConstraint(
                condition=Q(kind__in=[k for k, _ in APPLICATION_KINDS]),
                name="finance_application_kind",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind} applied {self.amount_minor}"


class SupplierRefund(models.Model):
    """Money a supplier paid back into a cash account against an unapplied advance or credit
    (S06, D06-11): actual cash in, never inferred from a return or a credit. Its document
    recognizes a ``supplier_refund`` obligation settled at once from the source settlement, so
    the unapplied amount falls by exactly the refund. Append-only."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.OneToOneField(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    supplier = models.ForeignKey(
        "clinic_purchasing.Supplier", on_delete=models.PROTECT, related_name="+"
    )
    settlement = models.ForeignKey(Settlement, on_delete=models.PROTECT, related_name="+")
    obligation = models.OneToOneField(Obligation, on_delete=models.PROTECT, related_name="+")
    cash_account = models.ForeignKey(CashAccount, on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=8, choices=APPLICATION_KINDS)
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    received_date = models.DateField()
    reference = models.CharField(max_length=64, blank=True)
    evidence = models.CharField(max_length=300)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=Q(amount_minor__gt=0), name="finance_refund_positive"),
            models.CheckConstraint(
                condition=Q(kind__in=[k for k, _ in APPLICATION_KINDS]),
                name="finance_refund_kind",
            ),
            models.CheckConstraint(condition=~Q(evidence=""), name="finance_refund_evidence"),
        ]

    def __str__(self) -> str:
        return f"refund {self.amount_minor}"


# --- S06: what a supplier gave for returned goods ---------------------------------------------

SETTLEMENT_LINK_KINDS = [
    ("credit", "credit recognized"),
    ("refund", "refund received"),
    ("replacement", "replacement received"),
]


class ReturnSettlementLink(models.Model):
    """Part of a return line that the supplier settled (S06, D06-14): by a recognized credit,
    a refund received, or replacement goods received on a later posted receipt. A link is a
    record only: the credit, refund or receipt posted its own money or stock, so linking never
    adds stock, cash or a payable. Linked quantities never exceed the line's quantity; the rest
    is "settlement pending". A credit or refund link also says how much of that credit or
    refund it counts (``amount_minor``), and those amounts never exceed what the supplier
    credited or paid back (review R3); whether that value covers the goods is the clinic's
    judgment (Q-07). Append-only."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    return_line = models.ForeignKey(
        "clinic_purchasing.SupplierReturnLine", on_delete=models.PROTECT, related_name="+"
    )
    kind = models.CharField(max_length=12, choices=SETTLEMENT_LINK_KINDS)
    quantity = models.DecimalField(max_digits=20, decimal_places=6)
    credit = models.ForeignKey(
        SupplierCredit, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    refund = models.ForeignKey(
        SupplierRefund, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    replacement_line = models.ForeignKey(
        "clinic_purchasing.DeliveryCheckLine",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    note = models.CharField(max_length=300, blank=True)
    amount_minor = models.BigIntegerField(null=True, blank=True)
    currency_code = models.CharField(max_length=3, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(quantity__gt=0), name="finance_return_link_positive"
            ),
            models.CheckConstraint(
                condition=(
                    Q(kind__in=["credit", "refund"])
                    & Q(amount_minor__isnull=False)
                    & Q(amount_minor__gt=0)
                    & ~Q(currency_code="")
                )
                | (Q(kind="replacement") & Q(amount_minor__isnull=True) & Q(currency_code="")),
                name="finance_return_link_value",
            ),
            models.CheckConstraint(
                condition=(
                    Q(kind="credit")
                    & Q(credit__isnull=False)
                    & Q(refund__isnull=True)
                    & Q(replacement_line__isnull=True)
                )
                | (
                    Q(kind="refund")
                    & Q(credit__isnull=True)
                    & Q(refund__isnull=False)
                    & Q(replacement_line__isnull=True)
                )
                | (
                    Q(kind="replacement")
                    & Q(credit__isnull=True)
                    & Q(refund__isnull=True)
                    & Q(replacement_line__isnull=False)
                ),
                name="finance_return_link_target",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind} {self.quantity}"
