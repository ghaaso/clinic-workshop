"""S09 screens and routes: the doctor overview (UI-01) and its four category pages (UI-02 to
UI-05), the report pages and JSON reports (``GET /reports/<metric>/``) and the export (UI-63).

Every page, JSON report and export is built from the same metric functions in
``clinic.reporting.metrics`` inside one database snapshot, under the same capabilities. Nothing
is computed in the browser and nothing is cached: a report is read from the posted records each
time it is asked for. A metric the viewer may not read answers exactly like a metric that does not
exist (FORBIDDEN), so no report address reveals what exists.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlencode

from django import forms
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from clinic.identity import services as identity
from clinic.identity.permissions import Authority, error_response, wants_json
from clinic.reporting import envelope as env
from clinic.reporting import exports, registry
from clinic.reporting.envelope import Param, Params, Report
from clinic.reporting.registry import Metric, may_read
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.ui import forest
from clinic.ui.forms import ClinicForm
from clinic.ui.responses import request_id

CARD_ROWS = 5
FORBIDDEN_TEXT = "You cannot perform or view this."
STOCK = (("report.stock",),)
FINANCE = (("report.finance",),)
EITHER = (("report.stock",), ("report.finance",))


def _authority(request: HttpRequest) -> Authority:
    return request.authority  # type: ignore[attr-defined, no-any-return]


# --- guards -----------------------------------------------------------------------------------


def _signed_in_or_redirect(request: HttpRequest) -> HttpResponse | None:
    authority = _authority(request)
    if authority.authenticated:
        return None
    if wants_json(request) or request.GET.get("format") == "json":
        return _json_error(
            request, ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
        )
    from django.shortcuts import redirect

    return redirect("/login/?" + urlencode({"next": request.get_full_path()}))


def _refuse(request: HttpRequest, capabilities: str) -> HttpResponse:
    """The one FORBIDDEN answer, recorded as an access.denied event (like ``requires``)."""
    authority = _authority(request)
    identity.record_event(
        "access.denied",
        outcome="denied",
        actor=authority.user,
        capability=capabilities,
        detail={"path": request.path, "method": request.method},
    )
    error = ClinicError(
        ErrorCode.FORBIDDEN,
        FORBIDDEN_TEXT,
        suggested_next_action="Ask the person who manages access.",
    )
    if request.GET.get("format") == "json" or request.POST.get("format") == "json":
        return _json_error(request, error)
    return error_response(request, error)


def _json_error(request: HttpRequest, error: ClinicError) -> HttpResponse:
    return JsonResponse(error.to_envelope(request_id=request_id(request)), status=error.http_status)


def _fail(request: HttpRequest, error: ClinicError) -> HttpResponse:
    if wants_json(request) or request.GET.get("format") == "json":
        return _json_error(request, error)
    return error_response(request, error)


def _has_any(authority: Authority, alternatives: Iterable[tuple[str, ...]]) -> bool:
    return any(authority.has(*names) for names in alternatives)


# --- parameters -------------------------------------------------------------------------------


def _query(request: HttpRequest) -> dict[str, str]:
    return {key: request.GET[key] for key in request.GET}


class FilterForm(ClinicForm):
    """The filter row of a report page, built from the metric's allowlist."""


def _filter_form(metric: Metric, params: Params, bound: bool) -> FilterForm:
    form = FilterForm()
    form.fields["as_of"] = forms.CharField(
        label="As of", required=False, widget=forms.DateInput({"type": "date"})
    )
    if metric.flow:
        form.fields["from"] = forms.CharField(
            label="From", required=False, widget=forms.DateInput({"type": "date"})
        )
    for spec in metric.params:
        form.fields[spec.name] = forms.CharField(
            label=spec.label, required=False, help_text=spec.help
        )
    initial: dict[str, Any] = {"as_of": params.as_of.isoformat()}
    if metric.flow:
        initial["from"] = (params.start or params.as_of.replace(day=1)).isoformat()
    initial.update({k: v for k, v in params.filters.items() if v is not None})
    form.initial = initial
    for name, field in form.fields.items():
        field.widget.attrs.setdefault("id", f"id_{name}")
        if field.help_text:  # the id the shared form partial gives the help text
            field.widget.attrs["aria-describedby"] = f"id_{name}_help"
        if name in initial:
            field.initial = initial[name]
    return form


def _address(path: str, report: Report, **extra: Any) -> str:
    query = {**report.applied_filters, **extra}
    return path + "?" + urlencode({k: v for k, v in query.items() if v not in (None, "")})


# --- UI: a report page and the JSON report ----------------------------------------------------


GROUP_SCREEN = {"review": "UI-02", "stock": "UI-03", "purchasing": "UI-04", "money": "UI-05"}


def _crumbs(authority: Authority, node: str) -> list[dict[str, str]]:
    """The path to a screen in this person's tree (G09-13): the forest's own breadcrumb, which
    climbs only through screens the person sees."""
    return forest.breadcrumb(node, capabilities=authority.capabilities)


def _report_crumbs(authority: Authority, metric: Metric, title: str) -> list[dict[str, str]]:
    """A report page sits under its category page, or under the overview when the person does
    not see that category (a finance viewer reading the valuation estimate, filed under Stock)."""
    visible = forest.visible_for(authority.capabilities)
    node = GROUP_SCREEN.get(metric.group, "UI-01")
    if node not in visible:
        node = "UI-01"
    if node not in visible:
        return [{"label": title}]
    crumbs = _crumbs(authority, node)
    crumbs[-1] = {"label": crumbs[-1]["label"], "url": forest.BUILT_ROUTES[node]}
    return [*crumbs, {"label": title}]


def _refused_capabilities(metric: Metric | None) -> str:
    """What the audit event records for a refused report: the metric's own alternatives when it
    exists (G09-17), the report capabilities otherwise. The answer to the caller is the same."""
    if metric is None:
        return "report.stock,report.finance"
    return "|".join("+".join(alternative) for alternative in metric.needs)


@require_http_methods(["GET", "HEAD"])
def report(request: HttpRequest, metric_key: str) -> HttpResponse:
    """``GET /reports/<metric>/``: HTML for people, JSON for ``Accept: application/json`` or
    ``?format=json``; the same query and capabilities either way."""
    guard = _signed_in_or_redirect(request)
    if guard is not None:
        return guard
    authority = _authority(request)
    metric = registry.get(metric_key)
    if metric is None or not may_read(authority, metric):
        return _refuse(request, _refused_capabilities(metric))
    query = _query(request)
    as_json = request.GET.get("format") == "json" or wants_json(request)
    query.pop("format", None)
    try:
        params = env.parse_params(query, metric.params, allow_from=metric.flow)
        if params.view == "transactions" and not metric.transactions:
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                "This report has no separate transactions list.",
                field_errors={"view": ["Use summary."]},
            )
        result = registry.run(authority, metric, params)
    except ClinicError as error:
        return _fail(request, error)
    if as_json:
        return JsonResponse(env.to_json(result))
    can_export = metric.exportable and authority.has("data.export")
    path = f"/reports/{metric.key}/"
    next_url = _address(
        path,
        result,
        cursor=result.next_cursor,
        page_size=result.page_size,
        view=result.view if result.view != "summary" else "",
    )
    return render(
        request,
        "reporting/report.html",
        {
            "report": result,
            "form": _filter_form(metric, params, bool(query)),
            "r3_label": "Included transactions" if result.view == "transactions" else "Detail",
            "can_export": can_export,
            "export_url": "/history/export/?"
            + urlencode(
                {"metric": metric.key, **{k: v for k, v in result.applied_filters.items()}}
            ),
            "next_url": next_url,
            "transactions_url": _address(path, result, view="transactions")
            if metric.transactions and result.view == "summary"
            else "",
            "json_url": _address(path, result, format="json"),
            "breadcrumb": _report_crumbs(authority, metric, result.title),
        },
    )


# --- UI-02 to UI-05: the four category pages -------------------------------------------------


@dataclass(frozen=True, slots=True)
class Category:
    key: str
    label: str
    url: str
    glossary: str
    screen: str
    access: tuple[tuple[str, ...], ...]
    holds: str
    metrics: tuple[str, ...]  # the cards, R2 to R4 in order
    exceptions: tuple[tuple[str, str], ...]  # (metric, figure) pairs summed into the count


CATEGORIES: tuple[Category, ...] = (
    Category(
        "review",
        "Review",
        "/overview/review/",
        "UI-02",
        "overview_review",
        EITHER,
        "Reconciliations awaiting review, open cases by age and other work awaiting review.",
        ("reconciliations-awaiting-review", "open-cases", "work-awaiting-review"),
        (
            ("reconciliations-awaiting-review", "awaiting"),
            ("open-cases", "open_cases"),
            ("work-awaiting-review", "work"),
        ),
    ),
    Category(
        "stock",
        "Stock watch",
        "/overview/stock/",
        "UI-03",
        "overview_stock",
        STOCK,
        "Stock near expiry, return deadlines and days since each medicine was last counted.",
        ("near-expiry", "return-deadlines", "last-count"),
        (
            ("near-expiry", "near_expiry"),
            ("return-deadlines", "deadlines"),
            ("last-count", "never_or_overdue"),
        ),
    ),
    Category(
        "purchasing",
        "Purchasing",
        "/overview/purchasing/",
        "UI-04",
        "overview_purchasing",
        STOCK,
        "Receipts awaiting verification, order lines not supplied and items against their "
        "review level.",
        ("awaiting-verification", "order-lines-not-supplied", "reorder-review"),
        (("awaiting-verification", "awaiting"), ("order-lines-not-supplied", "lines")),
    ),
    Category(
        "money",
        "Money",
        "/overview/money/",
        "UI-05",
        "overview_money",
        FINANCE,
        "Supplier payable and advances, cash in and out with variance, and operating expense "
        "in permitted categories.",
        ("supplier-payable", "cash-flow", "operating-expense"),
        (("money-open-items", "open_items"),),
    ),
)
BY_KEY = {category.key: category for category in CATEGORIES}


def _may_open(authority: Authority, category: Category) -> bool:
    return authority.authenticated and _has_any(authority, category.access)


def _union_params(keys: Iterable[str]) -> list[Param]:
    found: dict[str, Param] = {}
    for key in keys:
        metric = registry.get(key)
        if metric is not None:
            for spec in metric.params:
                found.setdefault(spec.name, spec)
    return list(found.values())


def _params_for(metric: Metric, parsed: Params, *, rows: int) -> Params:
    names = {spec.name for spec in metric.params}
    return Params(
        as_of=parsed.as_of,
        start=parsed.start if metric.flow else None,
        page_size=rows,
        filters={k: v for k, v in parsed.filters.items() if k in names},
    )


def _summary_report(
    authority: Authority, title: str, parsed: Params, reports: list[Report]
) -> Report:
    """The freshness strip of a dashboard view: one envelope for the whole view."""
    started = reports[0].generated_at if reports else clock.now()
    top = env.new_report(
        metric="overview",
        title=title,
        definition_version="1",
        basis="A dashboard of the metrics below.",
        display_rule="Exception counts first, then the permitted totals.",
        params=parsed,
        generated_at=started,
        capabilities=registry.scope_of(authority),
    )
    # The reports count unlike things (layers, items, periods, figures), so their counts are not
    # added up: the strip says how many reports leave something out, and each says what (G09-17).
    affected = [
        r for r in reports if r.unknown_count or r.withheld_count or r.excluded_count or r.partial
    ]
    top.partial = any(r.coverage == "incomplete" for r in reports)
    top.coverage_text = (
        f"{top.coverage.capitalize()}: {len(affected)} of {len(reports)} reports below leave "
        "something unknown, withheld or excluded; each one says what, in its own terms."
        if affected
        else "Complete: nothing is unknown, withheld or excluded in the reports below."
    )
    for r in reports:
        for item in r.omitted:
            if item not in top.omitted:
                top.omitted.append(item)
    return top


def _run_dashboard(
    authority: Authority, keys: Iterable[str], parsed: Params, rows: int
) -> list[Report]:
    jobs = []
    for key in keys:
        metric = registry.get(key)
        if metric is not None and may_read(authority, metric):
            jobs.append((metric, _params_for(metric, parsed, rows=rows)))
    return registry.run_many(authority, jobs) if jobs else []


def _dashboard_params(request: HttpRequest, keys: Iterable[str], *, allow_from: bool) -> Params:
    query = _query(request)
    allowed = _union_params(keys)
    if "as_of" in query:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "The overview shows the current state; open a report to choose an as-of date.",
            field_errors={"as_of": ["Open a report to choose a date."]},
        )
    if "from" in query and not allow_from:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "Unknown filter 'from'.",
            field_errors={"from": ["Unknown filter."]},
        )
    for forbidden in ("view", "cursor", "page_size", "format"):
        if forbidden in query:
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                f"Unknown filter {forbidden!r}.",
                field_errors={forbidden: ["Unknown filter."]},
            )
    return env.parse_params(query, allowed, allow_from=allow_from)


def _card_link(metric: Metric, parsed: Params) -> str:
    query = {
        k: v
        for k, v in parsed.filters.items()
        if k in {s.name for s in metric.params} and v is not None
    }
    if metric.flow and parsed.start:
        query["from"] = parsed.start.isoformat()
    return f"/reports/{metric.key}/" + ("?" + urlencode(query) if query else "")


def _category_page(request: HttpRequest, category: Category) -> HttpResponse:
    guard = _signed_in_or_redirect(request)
    if guard is not None:
        return guard
    authority = _authority(request)
    if not _may_open(authority, category):
        return _refuse(request, ",".join(name for alt in category.access for name in alt))
    try:
        parsed = _dashboard_params(request, category.metrics, allow_from=category.key == "money")
        wanted = [
            *category.metrics,
            *(("cash-variance", "money-open-items") if category.key == "money" else ()),
        ]
        reports = _run_dashboard(authority, wanted, parsed, CARD_ROWS)  # one snapshot for all
    except ClinicError as error:
        return _fail(request, error)
    by_key = {r.metric: r for r in reports}
    cards: list[dict[str, Any]] = []
    for key in category.metrics:
        result = by_key.get(key)
        if result is None:
            continue
        metric = registry.REGISTRY[key]
        if key == "cash-flow" and "cash-variance" in by_key:
            variance = by_key["cash-variance"]
            result.figures = [*result.figures, *variance.figures]
            for item in variance.omitted:
                if item not in result.omitted:
                    result.omitted.append(item)
        cards.append(
            {
                "report": result,
                "rows_shown": bool(result.rows),
                "full_url": _card_link(metric, parsed),
            }
        )
    freshness = _summary_report(
        authority, category.label, parsed, [card["report"] for card in cards]
    )
    freshness.applied_filters = {
        **freshness.applied_filters,
        **{k: v for k, v in parsed.applied().items() if k != "as_of"},
    }
    related: list[tuple[str, str]] = []
    if category.key == "money":
        waiting = by_key.get("money-open-items")
        if waiting is not None:
            related.append(
                (
                    f"{waiting.figures[0].value} money item(s) waiting for action",
                    "/reports/money-open-items/",
                )
            )
        related.append(("Valuation estimate", "/reports/valuation/"))
        if authority.has("payroll.read"):
            related.append(("Pay (restricted)", "/reports/payroll/"))
    related.append(("All categories", "/overview/"))
    return render(
        request,
        "reporting/category.html",
        {
            "title": category.label if category.key != "money" else "Money overview",
            "report": freshness,
            "cards": cards,
            "related": related,
            "breadcrumb": _crumbs(authority, category.glossary),
        },
    )


@require_http_methods(["GET", "HEAD"])
def overview_review(request: HttpRequest) -> HttpResponse:
    return _category_page(request, BY_KEY["review"])


@require_http_methods(["GET", "HEAD"])
def overview_stock(request: HttpRequest) -> HttpResponse:
    return _category_page(request, BY_KEY["stock"])


@require_http_methods(["GET", "HEAD"])
def overview_purchasing(request: HttpRequest) -> HttpResponse:
    return _category_page(request, BY_KEY["purchasing"])


@require_http_methods(["GET", "HEAD"])
def overview_money(request: HttpRequest) -> HttpResponse:
    return _category_page(request, BY_KEY["money"])


# --- UI-01: the overview ----------------------------------------------------------------------


@require_http_methods(["GET", "HEAD"])
def overview(request: HttpRequest) -> HttpResponse:
    guard = _signed_in_or_redirect(request)
    if guard is not None:
        return guard
    authority = _authority(request)
    open_to = [c for c in CATEGORIES if _may_open(authority, c)]
    if not open_to:
        return _refuse(request, "report.stock,report.finance")
    keys = {metric for c in open_to for metric, _ in c.exceptions}
    all_keys = {m for c in open_to for m in c.metrics} | keys
    try:
        parsed = _dashboard_params(request, all_keys, allow_from=False)
        reports = _run_dashboard(authority, sorted(all_keys), parsed, 1)
    except ClinicError as error:
        return _fail(request, error)
    figures = {(r.metric, f.key): f for r in reports for f in r.figures}
    categories: list[dict[str, Any]] = []
    for category in open_to:
        count = sum(
            int(figures[pair].value or 0) for pair in category.exceptions if pair in figures
        )
        categories.append(
            {"label": category.label, "url": category.url, "count": count, "holds": category.holds}
        )
    first = next((c for c in categories if c["count"] > 0), None)
    top = _summary_report(authority, "Overview", parsed, reports)
    defaults = {s.name: s.default for s in _union_params(all_keys) if s.default is not None}
    top.applied_filters = {
        **top.applied_filters,
        **{**defaults, **{k: v for k, v in parsed.applied().items() if k != "as_of"}},
    }
    coverage_lines = []
    for r in reports:
        if r.unknown_count:
            coverage_lines.append(f"{r.title}: {r.unknown_count} unknown. {r.unknown_note}")
        if r.excluded_count:
            coverage_lines.append(f"{r.title}: {r.excluded_count} excluded. {r.excluded_note}")
    return render(
        request,
        "reporting/overview.html",
        {
            "report": top,
            "categories": categories,
            "first": first,
            "coverage_lines": coverage_lines,
            "omitted": top.omitted,
            "breadcrumb": _crumbs(authority, "UI-01"),
        },
    )


# --- UI-63: export ----------------------------------------------------------------------------


def _export_metric(authority: Authority, key: str) -> Metric | ClinicError:
    metric = registry.get(key)
    if metric is None or not may_read(authority, metric):
        return ClinicError(ErrorCode.FORBIDDEN, FORBIDDEN_TEXT)
    if not metric.exportable:
        return ClinicError(
            ErrorCode.FORBIDDEN,
            "Pay is never exported. A pay export would need its own grant, which does not exist.",
        )
    return metric


@require_http_methods(["GET", "HEAD", "POST"])
def export(request: HttpRequest) -> HttpResponse:
    guard = _signed_in_or_redirect(request)
    if guard is not None:
        return guard
    authority = _authority(request)
    if not authority.has("data.export"):
        return _refuse(request, "data.export")
    source = request.POST if request.method == "POST" else request.GET
    query = {key: source[key] for key in source if key not in {"csrfmiddlewaretoken", "metric"}}
    key = source.get("metric", "")
    paged = sorted({"cursor", "page_size"} & set(query))
    if paged:  # a file lists everything the filters select, never one page of it (R6)
        return _fail(
            request,
            ClinicError(
                ErrorCode.INVALID_VALUE,
                f"An export takes no {paged[0].replace('_', ' ')}: it lists every row.",
                field_errors={paged[0]: ["Not used for an export."]},
            ),
        )
    choices = [(m.key, m.title) for m in registry.readable(authority) if m.exportable]
    base = {
        "breadcrumb": _crumbs(authority, "UI-63"),
        "choices": choices,
        "refusals": [],
        "report": None,
        "hidden": [],
        "pay_notice": authority.has("payroll.read"),
        "back": "/history/" if authority.has("audit.read") else "",
    }
    if not key:
        return render(request, "reporting/export.html", base)
    chosen = _export_metric(authority, key)
    if isinstance(chosen, ClinicError):
        named = registry.get(key)
        if named is not None and not named.exportable and may_read(authority, named):
            _record_refusal(authority, key, chosen)  # only a person who may read pay asked for it
        return _refuse_export(request, chosen, named)
    metric = chosen
    try:
        params = env.parse_params(query, metric.params, allow_from=metric.flow)
        if params.view == "transactions" and not metric.transactions:
            raise ClinicError(
                ErrorCode.INVALID_VALUE, "This report has no separate transactions list."
            )
        if request.method == "POST":
            return exports.export_csv(
                authority,
                metric,
                replace(params, page_size=exports.ROW_CAP + 1),
                request_id(request),
            )
        preview = exports.preview(authority, metric, params)
    except ClinicError as error:
        return _fail(request, error)
    base["report"] = preview
    base["hidden"] = [("metric", metric.key), *preview.applied_filters.items()]
    return render(request, "reporting/export.html", base)


def _record_refusal(authority: Authority, key: str, error: ClinicError) -> None:
    identity.record_event(
        "export.refused",
        outcome="denied",
        actor=authority.user,
        capability="payroll.export",
        detail={"metric": key, "proposed_grant": "payroll.export", "registered": False},
    )


def _refuse_export(request: HttpRequest, error: ClinicError, metric: Metric | None) -> HttpResponse:
    if error.message == FORBIDDEN_TEXT:
        return _refuse(request, _refused_capabilities(metric))
    return error_response(request, error)
