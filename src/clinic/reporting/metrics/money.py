"""Money metrics (report.finance; payroll needs payroll.read): supplier position, cash in and
out, cash variance, operating expense by permitted category, open money items and pay.

Every figure is the signed sum of posted journal lines through the cutoff, so a reversal counts
as its own opposite line. Lines of documents the viewer may not see (a salary account's postings,
cash accounts the viewer may not see) are never listed and never added into anything shown, and
no total is built that would let them be recovered by difference: a cash account, supplier or
expense category that has ever had such a line has the figures they would change withheld, at
every date and in every window (D09-15, D09-23); every amount of a close of such a cash account,
the variance included, is withheld too (D09-25). Expense is shown by category without any figure
for pay, and pay is a separate metric that needs its own capability. A withheld figure says
"withheld", never zero and never "unknown".
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date
from typing import Any

from django.db.models import OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce

from clinic.finance.cash import recording_order
from clinic.finance.models import (
    Account,
    CashAccount,
    CashClose,
    CashCloseReview,
    CashCorrection,
    CashTransfer,
    Expense,
    ExpenseCategory,
    JournalLine,
)
from clinic.finance.reports import (
    WITHHELD_NOTE,
    close_total,
    closes_awaiting_review,
    closes_to_correct,
    hidden_line_filter,
    latest_closes,
    open_expenses,
    reviewed_withheld_closes,
    sees_all_cash,
    touched,
    unclassified_receipts,
    visible_cash_accounts,
    withholding,
)
from clinic.identity.permissions import Authority
from clinic.operations.models import PostedDocument
from clinic.people import accruals
from clinic.purchasing.models import Supplier
from clinic.reporting import envelope as env
from clinic.reporting.base import (
    document_links,
    fill_page,
    lines_link,
    local_day_end,
    metric_link,
    skeleton,
)
from clinic.reporting.envelope import (
    NOTHING,
    WITHHELD,
    Column,
    Figure,
    Param,
    Params,
    Report,
    Row,
    is_number,
)
from clinic.reporting.registry import Metric, register

LEFT_OUT = "Some restricted items you may not see are left out of these figures."


def _total(values: Any) -> Any:
    """The sum of a column, or WITHHELD when any part of it is withheld."""
    values = list(values)
    if any(value is WITHHELD for value in values):
        return WITHHELD
    return sum(value for value in values if is_number(value))


def _withheld(report: Report, count: int, *, listed: bool = False) -> None:
    """Record what is withheld for this viewer: ``count`` figures or rows, or (``listed``) lines
    left out of a list. Coverage is then incomplete; the note is the same wherever it applies."""
    if count:
        report.withheld_count += count
    if count or listed:
        report.partial = True
        report.withheld_note = WITHHELD_NOTE
        if listed and "Lines of documents you may not see" not in report.omitted:
            report.omitted.append("Lines of documents you may not see")


# --- supplier payable, advances, net ----------------------------------------------------------

SUPPLIER = Param("supplier", "Supplier", env.parse_uuid, None, "Limit to one supplier.")
SUPPLIER_SIDES = ("supplier_payable", "supplier_advance")


def _supplier_lines_ever() -> Any:
    return JournalLine.objects.filter(
        account__category__in=SUPPLIER_SIDES,
        account__restricted=False,
        counterparty_kind="supplier",
    )


def _supplier_lines(as_of: date) -> Any:
    return _supplier_lines_ever().filter(journal__posting_date__lte=as_of)


def _supplier_marks(hidden: Any) -> dict[str, set[Any]]:
    """Suppliers whose payable or advance figure has ever included a line the viewer may not see
    (a payment from a salary-paying account, for example): that figure is withheld."""
    if hidden is None:
        return {side: set() for side in SUPPLIER_SIDES}
    return {
        side: set(
            touched(
                _supplier_lines_ever().filter(account__category=side), hidden, "counterparty_id"
            )
        )
        for side in SUPPLIER_SIDES
    }


def build_supplier_position(
    authority: Authority, params: Params, metric: Metric, started: object
) -> Report:
    report = skeleton(authority, params, metric, started)
    supplier_id = params.filters.get("supplier")
    hidden = hidden_line_filter(authority)
    if params.view == "transactions":
        return _supplier_lines_list(authority, params, report, supplier_id, hidden)
    marks = _supplier_marks(hidden)
    lines = _supplier_lines(params.as_of)
    if supplier_id:
        lines = lines.filter(counterparty_id=supplier_id)
    marked = marks["supplier_payable"] | marks["supplier_advance"]
    seen = lines.exclude(hidden) if hidden is not None else lines
    # a supplier whose figure has ever mixed with hidden lines is always shown, withheld
    present = set(seen.values_list("counterparty_id", flat=True)) | (
        marked if not supplier_id else marked & {uuid.UUID(supplier_id)}
    )
    payable: dict[uuid.UUID, int] = defaultdict(int)
    advance: dict[uuid.UUID, int] = defaultdict(int)
    # one row per supplier and side: the same signed sums as adding each line (query follow-up)
    for row in seen.values("counterparty_id", "account__category").annotate(
        d=Sum("debit_minor"), c=Sum("credit_minor")
    ):
        d, c = int(row["d"] or 0), int(row["c"] or 0)
        if row["account__category"] == "supplier_payable":
            payable[row["counterparty_id"]] += c - d
        else:
            advance[row["counterparty_id"]] += d - c
    suppliers = Supplier.objects.in_bulk(list(present))
    rows = []
    for pk in present:
        owed: Any = WITHHELD if pk in marks["supplier_payable"] else payable.get(pk, 0)
        ahead: Any = WITHHELD if pk in marks["supplier_advance"] else advance.get(pk, 0)
        if owed == 0 and ahead == 0:
            continue
        net = owed - ahead if is_number(owed) and is_number(ahead) else WITHHELD
        supplier = suppliers[pk]
        rows.append(
            Row(
                {"supplier": supplier.name, "payable": owed, "advances": ahead, "net": net},
                (supplier.name_key, str(pk)),
                metric_link(
                    "supplier-payable",
                    view="transactions",
                    supplier=pk,
                    as_of=params.as_of.isoformat(),
                ),
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("supplier", "Supplier"),
            Column("payable", "Payable after credits", "money"),
            Column("advances", "Advances", "money"),
            Column("net", "Net position", "money"),
        ],
    )
    total_owed = _total(r.cells["payable"] for r in rows)
    total_adv = _total(r.cells["advances"] for r in rows)
    net_total = (
        total_owed - total_adv if is_number(total_owed) and is_number(total_adv) else WITHHELD
    )
    report.figures = [
        Figure("payable", "Supplier payable (after recognized credits)", "money", total_owed,
               link=lines_link(metric, params)),
        Figure("advances", "Advances: payments not yet applied", "money", total_adv,
               link=lines_link(metric, params)),
        Figure("net", "Net position", "money", net_total),
    ]  # fmt: skip
    _withheld(report, sum(1 for r in rows if WITHHELD in r.cells.values()))
    report.notes = [
        "Posted invoices and openings less credits and allocated payments; advances are shown "
        "apart, and the net is payable less advances. A return dispatched without a recognized "
        "credit does not reduce what is owed. Purchases and cash paid are not general expenses.",
        "A credit recognized and not yet applied is inside the payable figure here, not shown "
        "apart: the supplier's statement shows it for today (D09-14).",
    ]
    report.detail_links = [("Suppliers' purchases", "/purchases/")]
    report.empty_text = "No supplier balance is recorded yet."
    return report


def _supplier_lines_list(
    authority: Authority, params: Params, report: Report, supplier_id: str | None, hidden: Any
) -> Report:
    lines = _supplier_lines(params.as_of).select_related("journal__document", "account")
    if supplier_id:
        lines = lines.filter(counterparty_id=supplier_id)
    marked = set().union(*_supplier_marks(hidden).values())
    if hidden is not None:
        lines = lines.exclude(hidden)  # not listed and not added up (G09-01)
    documents = [line.journal.document for line in lines]
    links = document_links(authority, documents)
    names = {
        s.pk: s.name for s in Supplier.objects.filter(pk__in={ln.counterparty_id for ln in lines})
    }
    rows = []
    for line in lines:
        doc = line.journal.document
        advance_side = line.account.category == "supplier_advance"
        rows.append(
            Row(
                {
                    "date": line.journal.posting_date,
                    "document": doc.number,
                    "supplier": names.get(line.counterparty_id, ""),
                    "what": line.journal.purpose.replace("_", " "),
                    "side": "Advance" if advance_side else "Payable",
                    "amount": (line.debit_minor - line.credit_minor)
                    if advance_side
                    else (line.credit_minor - line.debit_minor),
                },
                (line.journal.posted_at.isoformat(), str(line.pk)),
                links.get(doc.pk, ""),
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("date", "Posted on", "date"),
            Column("document", "Document"),
            Column("supplier", "Supplier"),
            Column("what", "What"),
            Column("side", "Counts toward"),
            Column("amount", "Effect", "money"),
        ],
    )
    if marked and (supplier_id is None or uuid.UUID(supplier_id) in marked):
        _withheld(report, 0, listed=True)
    report.notes = [
        "Every journal line through the as-of date that makes up the supplier figures; a "
        "reversal is its own opposite line. Payable lines add to what is owed; advance lines add "
        "to advances."
    ]
    report.detail_links = [
        (
            "Back to the supplier position",
            metric_link("supplier-payable", as_of=params.as_of.isoformat()),
        )
    ]
    return report


register(
    Metric(
        key="supplier-payable",
        title="Supplier payable, advances and net",
        group="money",
        needs=(("report.finance",),),
        version="2",
        basis="Posted invoices and openings less credits and allocated payments and applications.",
        display_rule=(
            "Advances shown separately, with the net position; unallocated credits are inside the "
            "payable (D09-14); dispatch alone is excluded."
        ),
        build=build_supplier_position,
        params=(SUPPLIER,),
        transactions=True,
    )
)


# --- cash in and out --------------------------------------------------------------------------


ACCOUNT = Param("account", "Cash account", env.parse_uuid, None, "Limit to one cash account.")


def _transfer_sides(documents: list[PostedDocument]) -> dict[uuid.UUID, tuple[Any, Any]]:
    """(source, target) ledger accounts of each internal transfer among ``documents`` (a
    reversal is looked up through the document it reverses)."""
    originals = {d.reversal_of_id or d.pk for d in documents}
    return {
        t.document_id: (t.source.account_id, t.target.account_id)
        for t in CashTransfer.objects.filter(document_id__in=originals).select_related(
            "source", "target"
        )
    }


def _cash_marks(by_account: dict[Any, CashAccount], hidden: Any) -> dict[Any, tuple[bool, bool]]:
    """For each visible cash ledger account: whether a line the viewer may not see has ever been
    posted on it as a debit (cash in) and as a credit (cash out)."""
    return touched(
        JournalLine.objects.filter(account_id__in=list(by_account)), hidden, "account_id"
    )


def _cash_lines_list(
    authority: Authority,
    params: Params,
    report: Report,
    by_account: dict[Any, CashAccount],
    start: date,
    chosen: str | None,
) -> Report:
    """Every journal line of the cash accounts the viewer may see in the period that the viewer
    may see: the visible lines behind the cash in and out figures. A line of a document the viewer
    may not see (money moved to or from an account they may not see) is neither listed nor added
    into any row (G09-01); the account's figures that would include it are withheld."""
    accounts = {
        pk: cash_account
        for pk, cash_account in by_account.items()
        if chosen is None or str(cash_account.pk) == chosen
    }
    hidden = hidden_line_filter(authority)
    marks = _cash_marks(accounts, hidden)
    query = JournalLine.objects.filter(
        account_id__in=list(accounts),
        journal__posting_date__gte=start,
        journal__posting_date__lte=params.as_of,
    )
    if hidden is not None:
        query = query.exclude(hidden)
    lines = list(query.select_related("journal__document"))
    documents = [ln.journal.document for ln in lines]
    links = document_links(authority, documents)
    sides = _transfer_sides(documents)
    rows = []
    for line in lines:
        doc = line.journal.document
        what = line.journal.purpose.replace("_", " ")
        if line.journal.purpose == "transfer":
            source, target = sides.get(doc.reversal_of_id or doc.pk, (None, None))
            other = target if source == line.account_id else source
            what = "transfer" if other in by_account else "other cash movement"
        rows.append(
            Row(
                {
                    "date": line.journal.posting_date,
                    "document": doc.number,
                    "account": accounts[line.account_id].account.name,
                    "what": what,
                    "cash_in": line.debit_minor,
                    "cash_out": line.credit_minor,
                },
                (line.journal.posted_at.isoformat(), str(line.pk)),
                links.get(doc.pk, ""),
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("date", "Posted on", "date"),
            Column("document", "Document"),
            Column("account", "Account"),
            Column("what", "What"),
            Column("cash_in", "In", "money"),
            Column("cash_out", "Out", "money"),
        ],
    )
    report.figures = [
        Figure(
            "listed_in",
            "Cash in on the lines listed",
            "money",
            sum(r.cells["cash_in"] for r in rows) if rows else NOTHING,
        ),
        Figure(
            "listed_out",
            "Cash out on the lines listed",
            "money",
            sum(r.cells["cash_out"] for r in rows) if rows else NOTHING,
        ),
    ]
    if marks:
        _withheld(report, 0, listed=True)
    if not sees_all_cash(authority):
        report.omitted.append("Cash accounts you may not see")
        report.notes.append(LEFT_OUT)
    report.notes.append(
        "Every journal line of the accounts shown in the period; a reversal is its own opposite "
        "line. Debits add to the account's cash, credits take from it."
    )
    report.detail_links = [
        (
            "Back to cash in and out",
            metric_link(
                "cash-flow", **{"from": start.isoformat(), "as_of": params.as_of.isoformat()}
            ),
        )
    ]
    report.empty_text = "No cash movement in this period for these accounts."
    return report


def build_cash_flow(
    authority: Authority, params: Params, metric: Metric, started: object
) -> Report:
    report = skeleton(authority, params, metric, started)
    if report.interval is None:  # a flow metric always carries its interval
        raise RuntimeError("A period metric must carry an interval.")
    start = report.interval[0]
    visible = visible_cash_accounts(authority, active_only=False)
    by_account = {c.account_id: c for c in visible}
    if params.view == "transactions":
        return _cash_lines_list(
            authority, params, report, by_account, start, params.filters.get("account")
        )
    hidden = hidden_line_filter(authority)
    marks = _cash_marks(by_account, hidden)
    in_cutoff = JournalLine.objects.filter(
        account_id__in=list(by_account), journal__posting_date__lte=params.as_of
    )
    if hidden is not None:
        in_cutoff = in_cutoff.exclude(hidden)
    transfer_lines = list(
        in_cutoff.filter(
            journal__purpose="transfer", journal__posting_date__gte=start
        ).select_related("journal__document")
    )
    sides = _transfer_sides([ln.journal.document for ln in transfer_lines])
    # every account's opening and period flows from one grouped query (query follow-up of S11
    # N1): the same sums as filtering the cut-off lines account by account
    before = Q(journal__posting_date__lt=start)
    in_period = Q(journal__posting_date__gte=start) & ~Q(journal__purpose="transfer")
    sums = {
        row["account_id"]: row
        for row in in_cutoff.values("account_id").annotate(
            od=Sum("debit_minor", filter=before),
            oc=Sum("credit_minor", filter=before),
            pd=Sum("debit_minor", filter=in_period),
            pc=Sum("credit_minor", filter=in_period),
        )
    }
    rows = []
    chosen = params.filters.get("account")
    for account_id, cash_account in by_account.items():
        if chosen is not None and str(cash_account.pk) != chosen:
            continue  # narrows the rows only: transfers are judged against every account
        mine = sums.get(account_id, {})
        opening = int(mine.get("od") or 0) - int(mine.get("oc") or 0)
        d, c = int(mine.get("pd") or 0), int(mine.get("pc") or 0)
        t_in = t_out = 0
        for line in (ln for ln in transfer_lines if ln.account_id == account_id):
            doc = line.journal.document
            source, target = sides.get(doc.reversal_of_id or doc.pk, (None, None))
            other = target if source == account_id else source
            if other in by_account:  # both accounts visible: an internal transfer
                t_in += line.debit_minor
                t_out += line.credit_minor
            else:  # cannot happen for a viewer the line is hidden from; kept for a full viewer
                d += line.debit_minor
                c += line.credit_minor
        debit_mark, credit_mark = marks.get(account_id, (False, False))
        mixed = debit_mark or credit_mark
        cells: dict[str, Any] = {
            "account": cash_account.account.name,
            "opening": WITHHELD if mixed else opening,
            "cash_in": WITHHELD if debit_mark else d,
            "cash_out": WITHHELD if credit_mark else c,
            "transfers_in": t_in,
            "transfers_out": t_out,
            "closing": WITHHELD if mixed else opening + d - c + t_in - t_out,
        }
        rows.append(
            Row(
                cells,
                (cash_account.account.code, str(cash_account.pk)),
                metric_link(
                    "cash-flow",
                    view="transactions",
                    account=cash_account.pk,
                    **{"from": start.isoformat(), "as_of": params.as_of.isoformat()},
                ),
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("account", "Account"),
            Column("opening", "Opening", "money"),
            Column("cash_in", "Cash in", "money"),
            Column("cash_out", "Cash out", "money"),
            Column("transfers_in", "Transfers in", "money"),
            Column("transfers_out", "Transfers out", "money"),
            Column("closing", "Closing", "money"),
        ],
    )
    report.figures = [
        Figure(
            "cash_in",
            "Cash in (accounts you may see)",
            "money",
            _total(r.cells["cash_in"] for r in rows),
            link=lines_link(metric, params),
        ),
        Figure(
            "cash_out",
            "Cash out (accounts you may see)",
            "money",
            _total(r.cells["cash_out"] for r in rows),
            link=lines_link(metric, params),
        ),
    ]
    _withheld(report, sum(1 for r in rows if WITHHELD in r.cells.values()))
    if not sees_all_cash(authority):
        report.omitted.append("Cash accounts you may not see")
        report.notes.append(LEFT_OUT)
    report.notes.append(
        "Journal cash debits and credits by recorded account and posting date, in the period. "
        "Transfers between accounts you may see are shown apart and net to zero across them. "
        "Cash recorded is not revenue, bill totals or profit."
    )
    report.detail_links = [
        (
            "Cash close variance",
            metric_link(
                "cash-variance", **{"from": start.isoformat(), "as_of": params.as_of.isoformat()}
            ),
        ),
        ("Money", "/money/"),
    ]
    report.empty_text = "No cash account is recorded, or none is open to you."
    return report


register(
    Metric(
        key="cash-flow",
        title="Cash in and out",
        group="money",
        needs=(("report.finance",),),
        version="2",
        basis="Journal cash debit and credit by actual recorded account and posting period.",
        display_rule=(
            "Internal transfers separate; accounts that may pay salaries need cash.full, and a "
            "figure that would include their movements is withheld."
        ),
        build=build_cash_flow,
        params=(ACCOUNT,),
        flow=True,
        transactions=True,
    )
)


# --- cash variance ----------------------------------------------------------------------------


def _recorded_by(rows: Any, end: Any) -> Any:
    """Rows whose document was recorded before ``end`` and not reversed by a reversal recorded
    before it: the same basis as the closes themselves (recorded time, G09-07)."""
    undone = PostedDocument.objects.filter(reversal_of__isnull=False, posted_at__lt=end).values(
        "reversal_of_id"
    )
    return rows.filter(document__posted_at__lt=end).exclude(document_id__in=undone)


def build_cash_variance(
    authority: Authority, params: Params, metric: Metric, started: object
) -> Report:
    report = skeleton(authority, params, metric, started)
    if report.interval is None:  # a flow metric always carries its interval
        raise RuntimeError("A period metric must carry an interval.")
    start = report.interval[0]
    end = local_day_end(params.as_of)
    visible = visible_cash_accounts(authority, active_only=False)
    marks = _cash_marks({c.account_id: c for c in visible}, hidden_line_filter(authority))
    # One basis for everything: what was recorded by the end of the cutoff day. A close, review
    # or correction recorded later, whatever its date, does not change what an earlier date says
    # (D09-01, G09-07); the latest close is the last in S07's recording order.
    closes = list(
        recording_order(
            CashClose.objects.filter(
                cash_account__in=visible,
                cutoff_date__lte=params.as_of,
                document__posted_at__lt=end,
            )
        ).select_related("cash_account__account", "document")
    )
    latest: dict[uuid.UUID, CashClose] = {}
    for close in closes:
        latest[close.cash_account_id] = close
    shown = [c for c in closes if c.cutoff_date >= start]
    links = document_links(authority, [c.document for c in shown])
    # what each shown close had corrected, and which were reviewed, by the end of the cutoff day:
    # two grouped queries for all of them (query follow-up of S11 N1)
    corrected_by = {
        row["close_id"]: int(row["s"] or 0)
        for row in _recorded_by(CashCorrection.objects.filter(close__in=shown), end)
        .values("close_id")
        .annotate(s=Sum("amount_minor"))
    }
    reviewed_set = set(
        _recorded_by(CashCloseReview.objects.filter(close__in=shown), end).values_list(
            "close_id", flat=True
        )
    )
    rows = []
    latest_total: Any = 0
    for close in sorted(shown, key=lambda c: (c.cutoff_date, c.document.number), reverse=True):
        is_latest = latest[close.cash_account_id].pk == close.pk
        # Every amount of a close of a touched account is withheld (D09-25, S07 D07-26): the
        # person who records a close types the count, so counted less the variance is the
        # recorded cash; and a hidden posting recorded after a count sits whole in the variance.
        mixed = any(marks.get(close.cash_account.account_id, (False, False)))
        if is_latest:
            latest_total = (
                WITHHELD
                if mixed or latest_total is WITHHELD
                else latest_total + close.variance_minor
            )
        corrected = corrected_by.get(close.pk, 0)
        was_reviewed = close.pk in reviewed_set
        status = (
            "Awaiting review"
            if not was_reviewed
            else (
                "Reviewed, amounts withheld"  # whether a difference is left would say it is 0
                if mixed
                else (
                    "Reviewed, difference left to correct"
                    if close.variance_minor - corrected
                    else "Reviewed"
                )
            )
        )
        rows.append(
            Row(
                {
                    "account": close.cash_account.account.name,
                    "cutoff": close.cutoff_date,
                    # the recorded cash would include movements the viewer may not see
                    "expected": WITHHELD if mixed else close.expected_minor,
                    "counted": WITHHELD if mixed else close.counted_minor,
                    "variance": WITHHELD if mixed else close.variance_minor,
                    "status": status if is_latest else "Replaced by a later close",
                },
                (close.cutoff_date.isoformat(), str(close.pk)),
                links.get(close.document_id) or f"/money/cash-close/?close={close.pk}",
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("account", "Account"),
            Column("cutoff", "Cutoff", "date"),
            Column("expected", "Expected", "money"),
            Column("counted", "Counted", "money"),
            Column("variance", "Variance", "money"),
            Column("status", "Status", "status"),
        ],
    )
    report.figures = [
        Figure(
            "variance",
            "Variance of each account's latest close",
            "money",
            latest_total if any(latest[c.cash_account_id].pk == c.pk for c in shown) else None,
            note="" if shown else "No close has its cutoff in this period.",
        )
    ]
    _withheld(
        report,
        sum(1 for r in rows if r.cells["expected"] is WITHHELD)
        + (1 if report.figures[0].value is WITHHELD else 0),
    )
    if not sees_all_cash(authority):
        report.omitted.append("Cash accounts you may not see")
        report.notes.append(LEFT_OUT)
    report.notes.append(
        "Counted less expected at each close's cutoff, as recorded by the end of the as-of day. "
        "A variance is a difference to review: it implies no stock correction and no cause."
    )
    report.empty_text = "No cash close with a cutoff in this period."
    return report


register(
    Metric(
        key="cash-variance",
        title="Cash variance",
        group="money",
        needs=(("report.finance",),),
        version="2",
        basis="Counted less expected at the cash-close cutoff.",
        display_rule="A difference to review; no stock correction or cause is implied.",
        build=build_cash_variance,
        flow=True,
    )
)


# --- operating expense in permitted categories ------------------------------------------------

UNCATEGORISED = "none"
CATEGORY = Param(
    "category",
    "Category",
    lambda text: UNCATEGORISED if text.strip() == UNCATEGORISED else env.parse_uuid(text),
    None,
    "Limit to one category.",
)


def _with_category(lines: Any) -> Any:
    """Each line with the category of its document's expense (a reversal's line goes to the
    original's category), as ``category_id``; None when the document is not an expense."""
    category = Expense.objects.filter(
        document_id=Coalesce(
            OuterRef("journal__document__reversal_of_id"), OuterRef("journal__document_id")
        )
    ).values("category_id")[:1]
    return lines.annotate(category_id=Subquery(category))


def _key(category_id: Any) -> str:
    return str(category_id) if category_id else UNCATEGORISED


def build_operating_expense(
    authority: Authority, params: Params, metric: Metric, started: object
) -> Report:
    report = skeleton(authority, params, metric, started)
    if report.interval is None:  # a flow metric always carries its interval
        raise RuntimeError("A period metric must carry an interval.")
    start = report.interval[0]
    accounts = Account.objects.filter(category="operating_expense", restricted=False)
    hidden = hidden_line_filter(authority)
    expense_lines = JournalLine.objects.filter(account__in=accounts)
    # the categories of every hidden line ever, and the window's other lines, are read in the
    # database (query follow-up of S11 N1); a line is hidden exactly when the old reading found
    # its id among ``expense_lines.filter(hidden)``
    marked: set[str] = set()
    window = expense_lines.filter(
        journal__posting_date__gte=start, journal__posting_date__lte=params.as_of
    )
    if hidden is not None:
        hidden_lines = expense_lines.filter(hidden)
        marked = {
            _key(found)
            for found in _with_category(hidden_lines).values_list("category_id", flat=True)
        }
        window = window.exclude(pk__in=hidden_lines.values("pk"))
    window = _with_category(window)
    category = params.filters.get("category")
    if params.view == "transactions":
        lines = list(window.select_related("journal__document"))
        return _expense_lines(authority, params, report, lines, category, marked)
    names = {str(c.pk): c.name for c in ExpenseCategory.objects.all()}
    totals: dict[str, int] = defaultdict(int)
    for row in window.values("category_id").annotate(d=Sum("debit_minor"), c=Sum("credit_minor")):
        totals[_key(row["category_id"])] += int(row["d"] or 0) - int(row["c"] or 0)
    rows = []
    # A category that has ever held a line the viewer may not see is always shown, withheld, so
    # its presence does not mark the days such a line was posted.
    for key in {k for k, v in totals.items() if v} | marked:
        minor: Any = WITHHELD if key in marked else totals[key]
        label = names.get(key, "Other (no category recorded)")
        rows.append(
            Row(
                {"category": label, "amount": minor},
                (label.lower(), key),
                metric_link(
                    "operating-expense",
                    view="transactions",
                    category=key,
                    **{"from": start.isoformat(), "as_of": params.as_of.isoformat()},
                ),
            )
        )
    if category is not None:  # the filter narrows the summary too, so the echo is true
        rows = [row for row in rows if row.key[1] == category]
    fill_page(
        report,
        rows,
        params,
        [
            Column("category", "Expense category (permitted)"),
            Column("amount", "Accrued in the period", "money"),
        ],
    )
    report.figures = [
        Figure(
            "permitted_total",
            "Expense accrued in the permitted categories shown",
            "money",
            _total(r.cells["amount"] for r in rows) if rows else NOTHING,
            note="Not a total of all expense.",
            link=lines_link(metric, params),
        )
    ]
    _withheld(report, sum(1 for r in rows if r.cells["amount"] is WITHHELD))
    report.omitted.append("Pay is not part of these figures")
    report.notes = [
        "Signed expense accruals in the categories shown; a payment is not counted again and a "
        "reversal counts as its own opposite entry. This is not a total of all expense, and no "
        "figure for pay is included.",
    ]
    report.empty_text = "No expense was accrued in this period."
    return report


def _expense_lines(
    authority: Authority,
    params: Params,
    report: Report,
    lines: list[Any],
    category: str | None,
    marked: set[str],
) -> Report:
    chosen = [ln for ln in lines if category is None or _key(ln.category_id) == category]
    links = document_links(authority, [ln.journal.document for ln in chosen])
    rows = [
        Row(
            {
                "date": ln.journal.posting_date,
                "document": ln.journal.document.number,
                "what": ln.journal.purpose.replace("_", " "),
                "amount": ln.debit_minor - ln.credit_minor,
            },
            (ln.journal.posted_at.isoformat(), str(ln.pk)),
            links.get(ln.journal.document_id, ""),
        )
        for ln in chosen
    ]
    fill_page(
        report,
        rows,
        params,
        [
            Column("date", "Posted on", "date"),
            Column("document", "Document"),
            Column("what", "What"),
            Column("amount", "Effect", "money"),
        ],
    )
    if marked and (category is None or category in marked):
        _withheld(report, 0, listed=True)
    report.omitted.append("Pay is not part of these figures")
    report.notes = [
        "The expense journal lines of the category in the period; a reversal is its own "
        "opposite line."
    ]
    report.detail_links = [
        (
            "Back to operating expense",
            metric_link(
                "operating-expense",
                **{
                    "from": (params.start or params.as_of.replace(day=1)).isoformat(),
                    "as_of": params.as_of.isoformat(),
                },
            ),
        )
    ]
    return report


register(
    Metric(
        key="operating-expense",
        title="Operating expense (permitted categories)",
        group="money",
        needs=(("report.finance",),),
        version="2",
        basis="Signed expense accruals in permitted categories.",
        display_rule=(
            "Payment not counted again; no all-expense total; pay shown separately only "
            "with its own capability."
        ),
        build=build_operating_expense,
        params=(CATEGORY,),
        flow=True,
        transactions=True,
    )
)


# --- open money items -------------------------------------------------------------------------


def build_money_open(
    authority: Authority, params: Params, metric: Metric, started: object
) -> Report:
    report = skeleton(authority, params, metric, started)
    expenses = open_expenses(authority)
    unclassified = unclassified_receipts(authority)
    found = latest_closes(authority)
    awaiting = closes_awaiting_review(authority, found)
    held = withholding(authority)
    to_correct = closes_to_correct(authority, held, found)
    shown_due = [due for _, due in expenses if due is not None]

    def close_amount(closes: list[CashClose]) -> Any:
        # a close of a touched account has every amount withheld (D09-25, S07 D07-26); what the
        # others still have to correct is cash.correctable of each, read together
        total = close_total(held, closes)
        return WITHHELD if not isinstance(total, int) else total

    items = [
        (
            "Expenses awaiting payment",
            len(expenses),
            sum(shown_due) if len(shown_due) == len(expenses) else WITHHELD,
            "/money/expense/",
        ),
        (
            "Unclassified cash receipts",
            len(unclassified),
            sum(r.amount_minor for r in unclassified),
            "/money/receipt/",
        ),
        (
            "Cash closes awaiting review",
            len(awaiting),
            close_amount(awaiting),
            "/money/cash-close/",
        ),
        (
            "Reviewed closes with a difference left to correct",
            len(to_correct),
            close_amount(to_correct),
            "/money/cash-close/",
        ),
    ]
    waiting = sum(count for _, count, _, _ in items)
    if held.hidden is not None:
        # a reviewed close whose amounts are withheld is counted here, whatever is left: that a
        # remainder is or is not zero is one of its amounts (S07 follow-up W3, D09-25); not
        # added to the figure below, since it may be waiting for nobody
        withheld_reviewed = reviewed_withheld_closes(authority, held, found)
        items.append(
            (
                "Reviewed closes whose amounts are withheld",
                len(withheld_reviewed),
                WITHHELD,
                "/money/cash-close/",
            )
        )
    # "none" for an empty line, "withheld" where part of the amount is on an account the viewer
    # may not see; neither is ever "unknown", which is kept for unknown cost (G09-15)
    rows = [
        Row(
            {"what": label, "count": count, "amount": amount if count else NOTHING},
            (f"{i}", label),
            link,
        )
        for i, (label, count, amount, link) in enumerate(items)
    ]
    fill_page(
        report,
        rows,
        params,
        [
            Column("what", "Item"),
            Column("count", "Count", "int"),
            Column("amount", "Amount", "money"),
        ],
    )
    if any(row.cells["amount"] is WITHHELD for row in rows):
        _withheld(report, sum(1 for row in rows if row.cells["amount"] is WITHHELD))
    report.figures = [Figure("open_items", "Money items waiting for action", "int", waiting)]
    if not sees_all_cash(authority):
        report.omitted.append("Cash accounts you may not see")
    report.notes = [
        "Each line is a count of records waiting for someone, not a performance score. An amount "
        "is withheld where a part of it involves an account you may not see, or a close of a cash "
        "account that has moved money to or from one.",
    ]
    report.empty_text = "Nothing is waiting."
    return report


register(
    Metric(
        key="money-open-items",
        title="Money items waiting for action",
        group="money",
        needs=(("report.finance",),),
        version="1",
        basis=(
            "Expenses awaiting payment, unclassified receipts and cash closes awaiting review "
            "or correction."
        ),
        display_rule="Exception counts, not negligence scores.",
        build=build_money_open,
        historic=False,
    )
)


# --- pay (payroll.read) -----------------------------------------------------------------------


def build_payroll(authority: Authority, params: Params, metric: Metric, started: object) -> Report:
    """Approved, paid and outstanding pay, by staff record, from S08's own figures (the same
    numbers as the Pay screen). Needs ``payroll.read``; for everyone else the metric does not
    exist (FORBIDDEN before anything is read)."""
    report = skeleton(authority, params, metric, started)
    per: dict[uuid.UUID, dict[str, Any]] = {}
    for original, fig in _pay_figures():
        if not fig.standing:
            continue
        row = per.setdefault(
            original.employee_id, {"employee": original.employee, "approved": 0, "paid": 0}
        )
        row["approved"] += fig.approved
        row["paid"] += fig.paid
    rows = [
        Row(
            {
                "employee": data["employee"].label,
                "approved": data["approved"],
                "paid": data["paid"],
                "outstanding": data["approved"] - data["paid"],
            },
            (data["employee"].staff_code, str(pk)),
            "/pay/",
        )
        for pk, data in per.items()
    ]
    fill_page(
        report,
        rows,
        params,
        [
            Column("employee", "Staff record"),
            Column("approved", "Approved", "money"),
            Column("paid", "Paid", "money"),
            Column("outstanding", "Outstanding", "money"),
        ],
    )
    approved = sum(r.cells["approved"] for r in rows)
    paid = sum(r.cells["paid"] for r in rows)
    report.figures = [
        Figure("approved", "Pay approved", "money", approved),
        Figure("paid", "Pay paid", "money", paid),
        Figure("outstanding", "Pay outstanding", "money", approved - paid),
    ]
    report.notes = [
        "Restricted: shown only to holders of the pay-reading capability and never exported. "
        "Approved is the latest standing version of each accrual; paid is the recorded payments "
        "allocated to it; outstanding is the difference.",
    ]
    report.detail_links = [("Pay", "/pay/")]
    report.empty_text = "No pay record is approved yet."
    return report


def _pay_figures() -> list[tuple[Any, accruals.Figures]]:
    """``accruals.figures`` of every original accrual, from four queries whatever the number of
    accruals (query follow-up of S11 N1), with the same rules: the posted versions of each chain
    in version order; a version stands while its document is not reversed; approved is the net
    of the latest standing version; paid and reduced are the payment and pay-reduction
    allocations to the standing versions' obligations."""
    from clinic.finance.models import Allocation
    from clinic.people.models import PayAccrual

    originals = list(accruals.originals().select_related("employee"))
    ids = [original.pk for original in originals]
    chains: dict[Any, list[Any]] = defaultdict(list)
    for version in (
        PayAccrual.objects.filter(Q(pk__in=ids) | Q(corrects_id__in=ids), status="posted")
        .select_related("posted_document")
        .order_by("version_no")
    ):
        chains[version.corrects_id or version.pk].append(version)
    documents = [v.posted_document_id for chain in chains.values() for v in chain]
    undone = set(
        PostedDocument.objects.filter(reversal_of_id__in=documents).values_list(
            "reversal_of_id", flat=True
        )
    )
    standing = {
        pk: [v for v in chain if v.posted_document_id is None or v.posted_document_id not in undone]
        for pk, chain in chains.items()
    }
    obligations = {v.obligation_id for chain in standing.values() for v in chain if v.obligation_id}
    allocated: dict[tuple[Any, str], int] = defaultdict(int)
    for row in (
        Allocation.objects.filter(
            obligation_id__in=obligations, settlement__kind__in=("payment", "pay_reduction")
        )
        .values("obligation_id", "settlement__kind")
        .annotate(s=Sum("amount_minor"))
    ):
        allocated[(row["obligation_id"], row["settlement__kind"])] += int(row["s"] or 0)
    found = []
    for original in originals:
        chain = standing.get(original.pk, [])
        mine = {v.obligation_id for v in chain if v.obligation_id is not None}
        found.append(
            (
                original,
                accruals.Figures(
                    approved=(chain[-1].net_minor or 0) if chain else 0,
                    paid=sum(allocated[(o, "payment")] for o in mine),
                    reduced=sum(allocated[(o, "pay_reduction")] for o in mine),
                    standing=bool(chain),
                ),
            )
        )
    return found


register(
    Metric(
        key="payroll",
        title="Pay approved, paid and outstanding",
        group="money",
        needs=(("payroll.read",),),
        version="1",
        basis="Signed approved accruals; payment allocations; the difference.",
        display_rule=(
            "Explicit payroll capability; unauthorized fields are omitted, never shown as zero."
        ),
        build=build_payroll,
        historic=False,
        exportable=False,
    )
)
