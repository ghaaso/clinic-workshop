"""The screens S01 built, each with the regions it declares (A16, T23).

The UI state glossary (docs/technical-plan/ui-state-glossary.md) is the plan; this registry is
what the code does. A test renders every screen below and checks that the regions in the HTML
are exactly the declared ones, within four, and that no form step has more than four fields.
Screens that the glossary does not list (sign-in and the person actions) are marked PROPOSED
in docs/application/s01-ui-contract.md.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Screen:
    key: str
    glossary_id: str  # "UI-06" etc., or "PROPOSED" for a node the glossary lacks
    name: str
    regions: tuple[str, ...]


SCREENS: tuple[Screen, ...] = (
    Screen("stock", "UI-06", "Stock", ("R1", "R2", "R3", "R4")),
    Screen("item", "UI-07", "Item", ("R1", "R2", "R3", "R4")),
    # R4 (ambiguous-match warning) is added when items with the same name exist.
    Screen("item_new_identity", "UI-08", "Item form, step 1: identity", ("R1", "R2")),
    Screen("item_new_units", "UI-09", "Item form, step 2: units", ("R1", "R2", "R4")),
    Screen("people", "UI-56", "People", ("R1", "R2", "R3", "R4")),
    Screen("access", "UI-57", "Access grant", ("R1", "R2", "R3", "R4")),
    Screen("settings", "UI-64", "Settings", ("R1", "R3")),
    Screen("settings_clinic", "UI-65", "Clinic and locations", ("R1", "R2", "R4")),
    Screen("item_edit_identity", "UI-08", "Item form, step 1 (edit)", ("R1", "R2", "R4")),
    Screen("item_edit_units", "UI-09", "Item form, step 2 (edit)", ("R1", "R2", "R4")),
    Screen("item_details", "PROPOSED", "Item details (optional)", ("R1", "R2")),
    Screen("pack_new", "PROPOSED", "Pack size", ("R1", "R2")),
    Screen("batch_new", "PROPOSED", "Add batch", ("R1", "R2", "R4")),
    Screen("sign_in", "PROPOSED", "Sign in", ("R1", "R2", "R4")),
    Screen("mfa_step", "PROPOSED", "Second step", ("R1", "R2", "R4")),
    Screen("recovery_step", "PROPOSED", "Recovery code", ("R1", "R2", "R4")),
    Screen("mfa_setup", "PROPOSED", "Set up second step", ("R1", "R2", "R4")),
    Screen("password_change", "PROPOSED", "Choose password", ("R1", "R2")),
    Screen("person_new", "PROPOSED", "Add a person", ("R1", "R2", "R4")),
    Screen("person_cover", "PROPOSED", "Add cover", ("R1", "R2", "R4")),
    Screen("person_action", "PROPOSED", "Person action (reason)", ("R1", "R2", "R4")),
    Screen("grant_action", "PROPOSED", "Grant action (reason)", ("R1", "R2", "R4")),
    Screen("error", "PROPOSED", "Error page", ("R1", "R2", "R4")),
    # S02: R2 (reverse) and R4 (corrections, dependents) are drawn only when they apply.
    Screen("history", "UI-60", "History", ("R1", "R3", "R4")),
    Screen("document_detail", "UI-61", "Document detail", ("R1", "R2", "R3", "R4")),
    Screen("operation_status", "UI-62", "Operation status", ("R1", "R2", "R4")),
    # S03 (clinic.purchasing.views).
    Screen("reorder", "UI-10", "Reorder review", ("R1", "R2", "R3", "R4")),
    Screen("purchases", "UI-21", "Purchases", ("R1", "R2", "R3", "R4")),
    Screen("purchase_request_new", "UI-22", "Purchase request (new)", ("R1", "R2", "R3", "R4")),
    Screen("purchase_request", "UI-22", "Purchase request", ("R1", "R2", "R3", "R4")),
    Screen(
        "purchase_request_step",
        "UI-22",
        "Purchase request: approval, ordered or cancel",
        ("R1", "R2", "R3", "R4"),
    ),
    Screen("receive_delivery", "UI-23", "Receive, step 1: delivery", ("R1", "R2", "R4")),
    Screen("receive_lines", "UI-24", "Receive, step 2: lines", ("R1", "R2", "R3", "R4")),
    Screen("receive_quantities", "UI-24", "Receive, step 2: quantities", ("R1", "R2", "R3", "R4")),
    Screen("receive_batch", "UI-25", "Receive, step 3: batch and expiry", ("R1", "R2", "R4")),
    Screen(
        "receive_finish", "UI-26", "Receive, step 4: invoice and save", ("R1", "R2", "R3", "R4")
    ),
    Screen("awaiting_verification", "UI-27", "Receipts awaiting verification", ("R1", "R3", "R4")),
    Screen("verify_receipt", "UI-28", "Verify and post", ("R1", "R2", "R3", "R4")),
    Screen("lines_not_supplied", "UI-29", "Order lines not supplied", ("R1", "R2", "R3", "R4")),
    Screen("line_disposition", "UI-30", "Line disposition", ("R1", "R2", "R4")),
    Screen("supplier", "UI-31", "Supplier", ("R1", "R2", "R3", "R4")),
    Screen("supplier_schedule", "UI-32", "Supplier schedule information", ("R1", "R2", "R4")),
    Screen("supplier_new", "PROPOSED", "Add supplier", ("R1", "R2", "R4")),
    # S07: the Money landing and its cash screens; the reconciliation view is PROPOSED.
    Screen("money", "UI-49", "Money", ("R1", "R3", "R4")),
    Screen("expense", "UI-52", "Expense", ("R1", "R2", "R4")),
    Screen("cash_receipt", "UI-53", "Cash receipt", ("R1", "R2", "R4")),
    Screen("internal_transfer", "UI-54", "Internal transfer", ("R1", "R2", "R4")),
    Screen("cash_close", "UI-55", "Cash close", ("R1", "R2", "R3", "R4")),
    Screen("cash_close_detail", "UI-55", "Cash close review", ("R1", "R2", "R3", "R4")),
    Screen("control_reconciliation", "PROPOSED", "Control reconciliation", ("R1", "R3")),
    # S04: issue (the counter landing), pending references and the bill-book entry; the issue
    # result, acknowledgment, history and the two abandon screens are PROPOSED.
    Screen("issue", "UI-14", "Issue, step 1: item and quantity", ("R1", "R2", "R4")),
    Screen("issue_edit", "UI-14", "Issue, step 1 (change)", ("R1", "R2", "R4")),
    Screen("issue_reference", "UI-15", "Issue, step 2: reference", ("R1", "R2", "R4")),
    Screen("pending_references", "UI-16", "Pending references", ("R1", "R2", "R3", "R4")),
    Screen("bills", "UI-17", "Bills", ("R1", "R2", "R3", "R4")),
    Screen("bill_source", "UI-18", "Bill-book entry, step 1: source", ("R1", "R2", "R4")),
    Screen("bill_details", "UI-19", "Bill-book entry, step 2: details", ("R1", "R2", "R4")),
    Screen("bill_lines", "UI-20", "Bill-book entry, step 3: item lines", ("R1", "R2", "R3", "R4")),
    Screen("issue_result", "PROPOSED", "Issue posted", ("R1", "R2", "R4")),
    Screen("issue_acknowledgment", "PROPOSED", "Issue acknowledgment", ("R1", "R3", "R4")),
    Screen("issue_history", "PROPOSED", "Issue history", ("R1", "R3", "R4")),
    Screen("issue_abandon", "PROPOSED", "Abandon issue draft", ("R1", "R2")),
    Screen("bill_abandon", "PROPOSED", "Abandon bill-book entry", ("R1", "R2")),
    # S06: returns, supplier invoices and credits, supplier payments and the return policy.
    Screen("returns", "UI-11", "Returns and expiry", ("R1", "R2", "R3", "R4")),
    Screen("return_dispatch", "UI-12", "Return dispatch", ("R1", "R2", "R4")),
    Screen(
        "supplier_invoice_identity",
        "UI-33",
        "Supplier invoice, step 1: identity",
        ("R1", "R2", "R4"),
    ),
    Screen(
        "supplier_invoice_matching",
        "UI-34",
        "Supplier invoice, step 2: matching",
        ("R1", "R2", "R3", "R4"),
    ),
    Screen("supplier_credit", "UI-35", "Supplier credit", ("R1", "R2", "R4")),
    Screen("pay_supplier", "UI-50", "Pay supplier, step 1", ("R1", "R2", "R4")),
    Screen(
        "pay_allocations", "UI-51", "Pay supplier, step 2: allocations", ("R1", "R2", "R3", "R4")
    ),
    Screen("return_policy", "UI-67", "Return policy", ("R1", "R2", "R4")),
    # S05: counts, period reconciliation, cases, adjustments and item mode; count cancel, count
    # set-aside and adjustment review are PROPOSED.
    Screen("adjust", "UI-13", "Expiry or damage adjustment", ("R1", "R2", "R4")),
    Screen("adjust_review", "PROPOSED", "Review adjustment", ("R1", "R2", "R4")),
    Screen("counts", "UI-36", "Counts", ("R1", "R2", "R3", "R4")),
    Screen("count_start", "UI-37", "Count, step 1: medicine", ("R1", "R2", "R4")),
    Screen("count_observe", "UI-38", "Count, step 2: observations", ("R1", "R2", "R3", "R4")),
    Screen("count_cancel", "PROPOSED", "Cancel count", ("R1", "R2", "R4")),
    Screen("count_review", "UI-39", "Count review and adjustment", ("R1", "R2", "R3", "R4")),
    Screen("count_set_aside", "PROPOSED", "Set a count aside", ("R1", "R2", "R4")),
    Screen("period", "UI-40", "Period reconciliation review", ("R1", "R2", "R3", "R4")),
    Screen("period_boundary", "UI-41", "Reconciliation: boundary lines", ("R1", "R2", "R3", "R4")),
    Screen(
        "period_usage",
        "UI-42",
        "Reconciliation: post count-derived usage",
        ("R1", "R2", "R3", "R4"),
    ),
    Screen("cases", "UI-43", "Cases", ("R1", "R3", "R4")),
    Screen("case", "UI-44", "Case follow-up", ("R1", "R2", "R3", "R4")),
    Screen("case_notify", "UI-45", "Case: notify", ("R1", "R2", "R4")),
    Screen("case_link", "UI-46", "Case: link bill or cash record", ("R1", "R2", "R4")),
    Screen("case_cause", "UI-47", "Case: reported cause and cash explanation", ("R1", "R2", "R4")),
    Screen("case_close", "UI-48", "Case: close", ("R1", "R2", "R3", "R4")),
    Screen("item_mode", "UI-66", "Item mode and variance review level", ("R1", "R2", "R4")),
    # S08: pay (restricted to the payroll permissions).
    Screen("pay", "UI-58", "Pay", ("R1", "R2", "R3", "R4")),
    Screen("pay_approval", "UI-59", "Pay accrual approval", ("R1", "R2", "R4")),
    Screen("pay_staff", "UI-69", "Staff records and periods", ("R1", "R2", "R3", "R4")),
    Screen("pay_accrual_new", "UI-70", "Prepare a pay accrual", ("R1", "R2", "R4")),
    Screen("pay_accrual", "UI-71", "Pay accrual record", ("R1", "R2", "R3", "R4")),
    Screen("pay_payment_new", "UI-72", "Record a pay payment", ("R1", "R2", "R4")),
    # S09: the doctor overview, its four category pages, a report page and the export.
    Screen("overview", "UI-01", "Overview", ("R1", "R2", "R3", "R4")),
    Screen("overview_review", "UI-02", "Overview: Review", ("R1", "R2", "R3", "R4")),
    Screen("overview_stock", "UI-03", "Overview: Stock watch", ("R1", "R2", "R3", "R4")),
    Screen("overview_purchasing", "UI-04", "Overview: Purchasing", ("R1", "R2", "R3", "R4")),
    Screen("overview_money", "UI-05", "Overview: Money", ("R1", "R2", "R3", "R4")),
    Screen("report", "PROPOSED", "Report", ("R1", "R2", "R3", "R4")),
    Screen("export", "UI-63", "Export", ("R1", "R2", "R4")),
    # S10: staged import, openings, the reconciliation sheet, the source ledger and cutover.
    Screen("imports", "UI-68", "Import (staged)", ("R1", "R2", "R3", "R4")),
    Screen("import_mapping", "PROPOSED", "New column mapping", ("R1", "R2", "R4")),
    Screen("import_batch", "UI-68", "Import batch", ("R1", "R2", "R3", "R4")),
    Screen("import_row", "PROPOSED", "Import row decision", ("R1", "R2", "R4")),
    Screen("import_approve", "PROPOSED", "Import approval", ("R1", "R2", "R4")),
    Screen("import_sheet", "PROPOSED", "Import reconciliation sheet", ("R1", "R3", "R4")),
    Screen("import_ledger", "PROPOSED", "Source ledger", ("R1", "R3", "R4")),
    Screen("import_cutover", "PROPOSED", "Cutover", ("R1", "R2", "R3", "R4")),
    Screen("import_abandon", "PROPOSED", "Abandon import", ("R1", "R2", "R4")),
)

# Screens the UI package builds itself (clinic.ui.views), kept apart from SCREENS so that the slices
# that append their own entries at the end of SCREENS never touch these lines.
UI_SCREENS: tuple[Screen, ...] = (Screen("covers", "PROPOSED", "Your cover", ("R1", "R3", "R4")),)

ALL_SCREENS = (*SCREENS, *UI_SCREENS)
BY_KEY = {screen.key: screen for screen in ALL_SCREENS}
