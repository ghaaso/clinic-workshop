# UI state glossary (S00)

| Field | Value |
| --- | --- |
| Status | PROPOSED |
| Date | 2 November 2026 |
| Slice | S00 deliverable ([implementation plan](implementation-plan.md)) |
| Decisions | A10 (server-rendered responsive web), A16 (four-slot screens on a task forest) in the [decision log](decision-log.md) |
| Acceptance test | T23 (PROPOSED 2026-11-02) in the [implementation plan](implementation-plan.md) |
| Question | Q-19, answered provisionally by the owner on 3 November 2026, in the [decision log](decision-log.md) |
| Source of terms | [contracts and permissions](contracts-and-permissions.md); journeys from section 4.6 of the [notebook reconciliation](../research/notebook-reconciliation-2026-10.md); shortcuts from the [efficiency review](efficiency-ai-red-team-review.md); owner instruction [USER-15](../clinic-planning-brief.md) |

This glossary lists every planned screen or screen node, its major regions and the user-visible states it must show. It is a design contract for the UI track. It is not an implemented screen set and has not been usability-tested. Nothing here is clinic-validated, and the PROPOSED and REPORTED labels of its sources stand. Drafted by a delegated agent from the sources above and reviewed by the S00 lead; see the [S00 decision record](../application/s00-decision-record.md).

**Q-19 was answered provisionally on 3 November 2026:** the owner accepted S01's seven proposed answers as the provisional UI contract freeze ([decision log](decision-log.md)); the provisional behavior below is now the frozen rule set, changed only through a reviewed contract change, and S12 pilot evidence can reopen it:

- A region is a card, a table, a form step or an action group.
- Alerts share the exceptions region (R4).
- The dashboard limit is per view, with drill-down per card.
- The reconciliation screen is one summary card, one table and the case actions.
- A table's filters belong to that table and are not a separate region.

The global navigation bar and the breadcrumb are outside the count (A16). Row IDs (UI-nn) are stable references for T23 and the UI track.

## Region slots

Every screen has at most these four slots (A16). Anything more becomes a child node reached by drill-down, a grouped category (at most four per level) or a page.

| Slot | Name | Holds |
| --- | --- | --- |
| R1 | Context strip | Where the user is and what they are looking at: record identity, scope, period, as_of and freshness, step n of N |
| R2 | One primary action or form step | A single action, an action group, or one form step of at most four fields |
| R3 | One list or table | One list or table, with its own filters and paging (default page size 25, maximum 100) |
| R4 | Exceptions / related | Warnings, errors and blocked reasons, plus cross-entity links (bill, case, supplier, period). The data model is a graph; the user sees a forest with a breadcrumb path |

Rules:

- At most four fields per form step.
- A slot may be unused; the inventory writes "—".
- Dashboard views use R1 for the freshness strip and R2-R4 for at most three cards. This keeps both "four regions" and "four cards per view" true (see Open items).
- Drill-down reaches any pruned detail within two steps (T23).

## Record and interaction states

Wording follows the shared vocabulary and the error table in the [contracts](contracts-and-permissions.md). Status is always shown as text as well as colour. The application's error codes are typed in `src/clinic/shared/errors.py`, which a test keeps in step with the contract table.

### Record states

| State | Meaning (from the contracts) | Required UI treatment |
| --- | --- | --- |
| Draft | Saved work; no stock or monetary effect | Label "Draft"; buttons "Save draft" and a separate named post action, never one ambiguous "Save" |
| Posted | Server committed the transaction and returned its durable ID | Shown only after the server response; detail shows human number, status, actor/time, units/currency, source links, correction history |
| Reversed | A linked opposite posting exists; original history remains | Show original and reversal together with a link; do not hide the original |
| Accepted / rejected | Checked delivery quantities; only accepted quantity enters owned stock | Show both quantities per line; rejected quantity and reason visible; not counted in on-hand |
| On-hand / available | Recorded physical holdings / eligible usable holdings now | Show both with the unit; for available, show the evaluation time |
| Counted zero / uncounted | An explicit observation of zero / no observation yet | Never render blank as zero; show last observation and later movement count |
| Bill reference | Link to a bill, not proof of stock entry or cash receipt | Label as a reference; no implication of payment or handover |
| Supplier payable / advance | Amount owed / payment not yet applied | Show separately, with net position |
| Return dispatched / credit recognized | Physical event / separate supplier settlement event | Two distinct statuses; dispatch alone does not reduce payable |
| Pay approved / paid / outstanding | Accrued obligation / actual recorded settlement / remaining amount | Three distinct figures; shown only with payroll capability |
| Unknown value | Missing supporting cost, not zero | Show "unknown" with coverage; never zero |
| Cause unresolved | Quantity/cash may be corrected without a verified explanation | Show the status on the adjustment and case; no loss, theft or fault wording |
| Awaiting verification (PROPOSED) | A delivery check is saved but not yet verified or posted | Status text; list shows age; goods are not on-hand until posted |
| Not supplied (PROPOSED) | An ordered line the supplier did not deliver; open until carried forward or cancelled | Show open quantity and disposition; warning, not error, when ordering the item again |
| Period (PROPOSED) | Time between two accepted counts of the same medicine, not a calendar week | Show both count times, not a week label |
| Quantities agree (PROPOSED) | The numbers match; not proof that every record is right | Outcome as text; do not word it as verified or correct |
| Unmatched quantity (PROPOSED) | Implied usage minus non-sale use minus billed quantity; a difference to explain, not a loss | Neutral wording; link to the case |
| Incomplete (PROPOSED) | A count, draft or boundary line is missing for the period | List the missing inputs; no posting action offered |
| Reported cause (PROPOSED) | An explanation someone gave; not a finding | Label "reported"; "supported" only with linked evidence |
| Notified (PROPOSED) | In-app record of who was told about a case | Show recipients/time; state that nothing is sent outside the application |

The reconciliation outcome texts in section 4.2 of the [notebook reconciliation](../research/notebook-reconciliation-2026-10.md) (Quantities agree, Unbilled usage, Bills exceed implied usage, Stock variance, Incomplete, Found stock) are PROPOSED display labels.

### Interaction states

| State | Trigger / source | Required UI treatment |
| --- | --- | --- |
| Saving / posting | Command in flight | Show in-progress; no "Posted" until the durable ID returns; no guessed success toast |
| Unknown outcome | Timeout; RETRYABLE_BUSY / 503 | Show "Checking whether this was posted" with document/key; poll the operation; retry with the same key only |
| Disconnected / unsaved | Connection lost | Stop claiming saves succeeded; show the last server-confirmed state; keep unsent input visibly unsaved in memory; no offline posting |
| Version conflict | VERSION_CONFLICT / 409 | Preserve local entries for comparison; no last-write-wins |
| Idempotency conflict | IDEMPOTENCY_CONFLICT / 409 | Offer inspection of the original; new key only for an intentionally new command |
| Forbidden | FORBIDDEN / 403 or non-enumerating 404 | No hidden payload and no hint that the record exists; same protection on file and job URLs; unauthorized fields omitted, never zero |
| Validation error | 422 with field_errors | Inline at the field plus a summary; entered values kept; keyed by stable line ID |
| Authentication expired | AUTH_EXPIRED / 401 | Ask to sign in again; no posting until authenticated |
| Insufficient stock | INSUFFICIENT_STOCK / 409 | Refresh authorized batch quantities; do not auto-switch medicine |
| Batch not usable | BATCH_NOT_USABLE / 422 | Show the specific allowed reason; no bypass for counter users |
| Count in progress | COUNT_IN_PROGRESS / 409 | Link the active count for permitted users; choose another task or request release |
| Count stale | COUNT_STALE / 409 | Require review or recount; never silently recalculate |
| Period closed / dependent postings | PERIOD_CLOSED, DEPENDENT_POSTINGS / 409 | Post a correction in an open period; show the dependency list; no cascade |
| Reconciliation incomplete | RECONCILIATION_INCOMPLETE / 409 (PROPOSED) | List the missing inputs; no posting |
| Bill line assigned | BILL_LINE_ASSIGNED / 409 (PROPOSED) | Show the owning period; reassignment is a reviewed action |
| Open order line | OPEN_ORDER_LINE, warning (PROPOSED) | Show the open line; ordering remains possible |
| Empty list | No rows for the applied filters | PROPOSED treatment (the contracts do not define it): say nothing matches, show the applied filters, show no zero totals |

## Screen inventory

Each row fills at most the four slots. "—" means unused. "Fields per S0x contract" means the field set is not yet fixed by the contracts and must not be guessed. Dashboard rows list their cards in R2-R4. Role shortcuts (Receive, Issue, Count, Pay, Review, Bills, Order) are navigation links into the nodes below, not extra regions. Capabilities not in the capability table are marked PROPOSED capability or "per S0x contract".

| ID | Screen / node | Parent | Slice | Capability | R1 context | R2 primary action / step | R3 list / table | R4 exceptions / related |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| UI-01 | Overview (doctor overview) | root | S09 | report.stock; report.finance (permitted) | as_of, generated_at, filters, coverage | Open first exception | Categories: Review, Stock watch, Purchasing, Money (4), each with an exception count | Unknown or excluded counts; omitted restricted items |
| UI-02 | Overview: Review | UI-01 | S09 | report.stock; report.finance | Freshness strip | Card: reconciliations awaiting review or incomplete | Card: open cases by age | Card: work awaiting review (drafts, issues pending a reference, mismatches, pending settlements) |
| UI-03 | Overview: Stock watch | UI-01 | S09 | report.stock | Freshness strip | Card: near expiry | Card: return deadlines (unknown policy listed separately) | Card: days since each medicine's last count |
| UI-04 | Overview: Purchasing | UI-01 | S09 | report.stock | Freshness strip | Card: receipts awaiting verification | Card: order lines not supplied | Card: items at or below review level with open order quantity |
| UI-05 | Overview: Money | UI-01 | S09 | report.finance (permitted) | Freshness strip | Card: supplier payable, advances, net | Card: cash in/out and variance (approved accounts) | Card: operating expense (permitted categories); no all-expense total |
| UI-06 | Stock | root | S01 | catalogue.read; stock.read | Location scope, as_of | Add item (edit grant per S01 contract) | Items: name, strength, form, on-hand, available | Expiry and held-stock notices; open order-line warnings |
| UI-07 | Item | UI-06 | S01 | catalogue.read; stock.read | Name, strength, form, base unit | Edit item | Batches: code, expiry, on-hand, available | Open order lines, last count, open cases, reconciliation history |
| UI-08 | Item form, step 1: identity | UI-07 | S01 | catalogue.edit | Step 1 of 2 | Code, name, strength, form (S01 built, PROPOSED 2026-11-03) | — | Ambiguous-match warning |
| UI-09 | Item form, step 2: units and conversions | UI-07 | S01 | catalogue.edit | Step 2 of 2 | Unit, step, pack name, pack size (S01 built, PROPOSED 2026-11-03) | — | UNIT_PRECISION message |
| UI-10 | Reorder review (Order) | UI-06 | S03 | stock.read; purchase.request | Items with a review level (blank by default) | Start order | Items: on-hand, open order quantity, review level | OPEN_ORDER_LINE warning; no automatic ordering |
| UI-11 | Returns and expiry | UI-06 | S06 | stock.read; return dispatch per S06 contract | Near-expiry horizon; return-policy status | Action group: record return dispatch; adjust expiry or damage | Batches near expiry or with a return deadline | Returns awaiting credit |
| UI-12 | Return dispatch | UI-11 | S06 | per S06 contract | Item and receipt layers | Layer quantities, eligibility evidence/override, dispatch reference | — | Settlement pending; policy unknown notice |
| UI-13 | Expiry or damage adjustment | UI-11 | S05 | stock.adjust | Item and batch | Reason code, batch, quantity, evidence (the reviewer is the second person who confirms at posting, not a field; reworded 2026-11-03) | — | Not a return and not an issue |
| UI-14 | Issue, step 1: item and quantity (counter landing) | root | S04 | issue.create/post | Item identity, on-hand and available; step 1 of 2 | Item, batch (FEFO suggestion), quantity, override reason (only if batch changed) | — | INSUFFICIENT_STOCK, BATCH_NOT_USABLE, COUNT_IN_PROGRESS |
| UI-15 | Issue, step 2: reference | UI-14 | S04 | issue.create/post | Step 1 summary; step 2 of 2 | Purpose, bill reference or pending reason, occurred_at | — | Post status recovery; unknown-outcome state |
| UI-16 | Pending references (end of day) | UI-14 | S04 | issue.create/post; reference.record (PROPOSED capability) | Date and owner | Add bill reference | Issues with pending reason | Reason counts and age |
| UI-17 | Bills | UI-06 | S04 | reference.record (PROPOSED capability) | Book and date window | New bill-book entry | Bill references: book, number, page, date, type | Boundary-day and unassigned lines |
| UI-18 | Bill-book entry, step 1: source | UI-17 | S04 | reference.record (PROPOSED capability) | Step 1 of 3 | Source type, book, page, number | — | No patient details recorded |
| UI-19 | Bill-book entry, step 2: details | UI-17 | S04 | reference.record (PROPOSED capability) | Bill identity | Date, type (ordinary/missing-medicine), case link (missing-medicine only) | — | Case link target |
| UI-20 | Bill-book entry, step 3: item lines | UI-17 | S04 | reference.record (PROPOSED capability) | Bill identity | Add line: item, quantity | Lines entered | BILL_LINE_ASSIGNED; boundary-day notice |
| UI-21 | Purchases | root | S03 | purchase.request; receipt.create/post; receipt.verify; supplier.read | Supplier and date window | Action group: receive delivery; new purchase request | Orders and receipts: number, supplier, status | Awaiting verification; lines not supplied |
| UI-22 | Purchase request | UI-21 | S03 | purchase.request | Supplier | Built as four screens: new, detail, and step pages for approval, ordered and cancel (S03 built 2026-11-04) | Lines | Verbal-approval evidence; OPEN_ORDER_LINE |
| UI-23 | Receive, step 1: delivery | UI-21 | S03 | receipt.create/post | Step 1 of 4 | Supplier, delivery date, supplier delivery reference | — | Draft state |
| UI-24 | Receive, step 2: quantities per line | UI-21 | S03 | receipt.create/post | Line item and unit; step 2 of 4 | Offered, accepted, rejected, rejected reason (built as two screens: add a line; quantities; S03 2026-11-04) | Lines so far | RECEIPT_SPLIT; UNIT_PRECISION |
| UI-25 | Receive, step 3: batch and expiry | UI-21 | S03 | receipt.create/post | Line item; step 3 of 4 | Batch code, expiry, expiry precision | — | Missing-batch warning |
| UI-26 | Receive, step 4: invoice and payment note, send for verification | UI-21 | S03 | receipt.create/post | Step 4 of 4 | Invoice attachment, payment noted as payment draft; Send for verification | Lines summary | Draft only; goods not on-hand until posted |
| UI-27 | Receipts awaiting verification | UI-21 | S03 | receipt.verify (PROPOSED capability) | Age summary | — | Delivery checks: supplier, date, receiver, age | Not on-hand until posted |
| UI-28 | Verify and post | UI-27 | S03 | receipt.verify | Receipt number, Awaiting verification, receiver | Verifier, verified lines, invoice attachment, payment-draft confirmation (S03 built 2026-11-04) | Lines: offered, accepted, rejected | RECEIPT_SPLIT; Q-18 timing note |
| UI-29 | Order lines not supplied | UI-21 | S03 | order.line.update (PROPOSED capability) | Supplier scope | Update line | Lines: ordered, received, cancelled, open, times requested, disposition | OPEN_ORDER_LINE; supplier link |
| UI-30 | Line disposition | UI-29 | S03 | order.line.update (PROPOSED capability) | Line identity | Disposition (not supplied, carry forward, cancel), supplier note | — | Duplicate-order warning |
| UI-31 | Supplier | UI-21 | S03 (timeline S06) | supplier.read | Supplier identity; usual order/delivery days (information only) | Post supplier invoice | Timeline: goods, invoices, payments, credits (S06) | Payable, advance, net; return policy status |
| UI-32 | Supplier schedule information | UI-31 | S03 | per S03 contract | Supplier identity | Usual order days, usual delivery days, channel (free text) | — | No timers or alerts |
| UI-33 | Supplier invoice, step 1: identity | UI-31 | S06 | invoice/credit.post | Step 1 of 2 | Supplier reference, due date | — | Duplicate-reference warning |
| UI-34 | Supplier invoice, step 2: matching | UI-31 | S06 | invoice/credit.post | Step 2 of 2 | Mismatch reason | Amount lines against receipt matches | Zero tolerance unless a reviewed variance |
| UI-35 | Supplier credit | UI-31 | S06 | invoice/credit.post | Supplier and return | Credit evidence, amount, invoice/return links | — | Dispatch versus credit recognized |
| UI-36 | Counts | root | S05 | count.capture | Scope; last count dates | Start count | Counts: scope, status, observations | Reconciliations awaiting review; open cases |
| UI-37 | Count, step 1: scope | UI-36 | S05 | count.capture | Days since last count | Medicine, location (all batches incl. held) | — | COUNT_IN_PROGRESS link |
| UI-38 | Count, step 2: observations | UI-36 | S05 | count.capture | Medicine, cutoff, count in progress | Observed quantity (zero explicit), found-stock details, counted-by or reported-by person | Batches: uncounted / counted zero / counted | COUNT_STALE; later movements |
| UI-39 | Count review and adjustment | UI-36 | S05 | stock.adjust | Medicine, cutoff, counted by | Reviewed delta, reason, case links, reviewer | Book at cutoff, observed, later movements, delta | Cause unresolved; stale observation |
| UI-40 | Period reconciliation review | UI-36 | S05 | reconciliation.review (PROPOSED capability) | Summary card: medicine, two count times, counted by, mode, outcome, opening, receipts, billed, unmatched | Case actions: acknowledge, assign boundary lines, open case, post | Lines: stock column and bill column, drilling to documents | Incomplete inputs, drafts in period, boundary lines |
| UI-41 | Reconciliation: boundary lines | UI-40 | S05 | reconciliation.review (PROPOSED capability) | Period and count days | Assign boundary line (reviewer confirms suggested default) | Boundary bill lines | BILL_LINE_ASSIGNED owner period |
| UI-42 | Reconciliation: post count-derived usage | UI-40 | S05 | reconciliation.review (PROPOSED capability) | Implied usage, non-sale use, billed, unmatched | Bill-linked usage quantity, remainder reason, reviewer | Supporting bill lines | Remainder posts as cause unresolved |
| UI-43 | Cases | UI-36 | S05 | case.notify; case.close | Scope | — | Cases: item, period, age, quantity/bill/cash track states | Cases awaiting an owner |
| UI-44 | Case follow-up | UI-43 | S05 | case.notify; case.close | Case identity, source, track states | Action group: notify, link record, close | Case events | Reconciliation, bill links, cash links, reported cause |
| UI-45 | Case: notify | UI-44 | S05 | case.notify (PROPOSED capability) | Case identity | Recipients, note | — | In-app only |
| UI-46 | Case: link bill or cash record | UI-44 | S05 | reference.record with case.notify or case.close | Case identity | Record, quantity or amount | — | A link never sets Resolved |
| UI-47 | Case: reported cause and cash explanation | UI-44 | S05 | case.close | Case identity | Reported cause, cash explanation | — | Reported, not supported |
| UI-48 | Case: close | UI-44 | S05 | case.close | Case identity | Closure state, reason | Track dispositions | Closure guard |
| UI-49 | Money | root | S06 (landing built by S07) | per child node (each figure behind its own capability) | Account scope, period | — | Categories the viewer may open and, with the finance-report capability, the period's cash positions (without the full cash capability an account that ever moved money to or from a salary-paying account shows its opening, closing and the touched side of cash in or out as withheld; S07 built the landing 2026-11-04, the withholding 2026-11-05; supplier payments arrive with S06) | Unclassified receipts, closes awaiting review, expenses awaiting payment (unallocated remainders arrive with S06) |
| UI-50 | Pay supplier, step 1 | UI-49 | S06 | money.pay | Step 1 of 2 | Amount, account, date, counterparty | — | Actual cash event |
| UI-51 | Pay supplier, step 2: allocations | UI-49 | S06 | money.pay | Payment summary | Allocation per invoice | Open invoices | ALLOCATION_EXCEEDS_DUE; unallocated remainder as advance |
| UI-52 | Expense | UI-49 | S07 | expense.post | Category scope; pay-from account | Category, payee, amount, due date (the pay-from account is context in R1; reworded 2026-11-03; S07 built 2026-11-04) | — | Open expenses with a pay button (a due paid in part from an account the viewer may not see is withheld); payment separate or explicit combined |
| UI-53 | Cash receipt | UI-49 | S07 | money.receive | Account | Amount, received date, reference type, reference (the classify state shows reference type, sales reference and reason instead; S07 built 2026-11-04) | — | Unclassified receipt; sales reference |
| UI-54 | Internal transfer | UI-49 | S07 | per S07 contract (an internal-transfer capability is PROPOSED by S07; until it is registered the interim guard is the pay and receive pair) | Accounts | From, to, amount, date (S07 built 2026-11-04) | — | Separate from cash in/out |
| UI-55 | Cash close | UI-49 | S07 | cash.close | Account, cutoff | Cutoff, counted amount, evidence (the review is a separate step by a second cash.close holder, not a field; a close's own page holds review or correction in R2; S07 built 2026-11-04) | Expected versus counted (every amount withheld, the variance and corrections included, for an account that ever moved money to or from a salary-paying account and a viewer without the full cash capability, who is then not offered the correction) | Variance; no stock correction implied |
| UI-56 | People | root | S01 | user.manage (nonprivileged) | Clinic scope | Add or change access | People: bundles, effective dates | Expiring cover; pending privileged grants |
| UI-57 | Access grant | UI-56 | S01 | user.manage | Person | Person, capability bundle, effective from, expires | Grants and cover of the person (S01 built, PROPOSED 2026-11-03) | Distinct reviewer; MFA for privileged |
| UI-58 | Pay (restricted) | UI-56 | S08 | payroll.read | Pay period; access notice | Action group: approve accrual; record payment (fields per S08 contract) | Accruals: due, paid, outstanding | Corrections; payment history |
| UI-59 | Pay accrual approval | UI-58 | S08 | payroll.read; payroll.approve | Policy version | Employee, period, components, reasons | — | Not a bank action |
| UI-60 | History | root | S02 | audit.read (scoped) | Date window (default the last 30 days) and a classification filter within the viewer's visibility (S02 built 2026-11-03) | — | Posted documents and events: number, type, status, actor/time | Reversals; dependent postings as far as visible; reconciliation and case history (S05); money documents are listed only with report.finance as well (D02-19) |
| UI-61 | Document detail | UI-60 | S02 | audit.read; the document type's own reverse capability | Number, status, actor/time, units/currency | Reverse: reason, expected version, dependency confirmation (drawn only when the viewer may reverse; S02 built 2026-11-03) | Lines | Source links, the reversal or the original, dependent postings (drawn only when present) |
| UI-62 | Operation status | originating form | S02 | session (the caller's own key only) | Document and key | Check again (a posted key opens the document directly; S02 built 2026-11-03) | — | "Checking whether this was posted"; posted opens the durable receipt |
| UI-63 | Export | UI-60 | S09 | data.export | Filter and cutoff manifest | Export | — | Payroll export needs its own grant |
| UI-64 | Settings | root | S01 | per S01 contract | Clinic scope | — | Categories: clinic and locations, item mode and review level, return policy, import (4) | — |
| UI-65 | Clinic and locations | UI-64 | S01 | clinic.configure | Clinic | Fields per the S01 UI contract | — | Why there is one usable and one HOLD location (S01 built, PROPOSED 2026-11-03) |
| UI-66 | Item mode and variance review level | UI-64 | S05 | per S05 contract | Item | Item, mode (full capture / count-derived), optional variance review level | — | Mode changes only at a count boundary |
| UI-67 | Return policy | UI-64 | S06 | per S06 contract | Supplier | Fields per S06 contract | — | Unknown policy listed separately |
| UI-68 | Import (staged) | UI-64 | S10 | per S10 contract | Batch | Steps and fields per S10 contract | Staged rows | Exceptions before approval |
| UI-69 | Staff records and periods (PROPOSED) | UI-58 | S08 | payroll.read; payroll.write | Access notice: restricted to payroll permission holders; staff records are synthetic (SYN-) until the clinic confirms its pay arrangements | Two forms: add a staff record (staff code, label, optional linked sign-in account); add a pay period (staff record, first day, last day) | Staff records: staff code, label, linked account (yes or no), periods | Notice: a staff record states no role, contract, headcount or benefit; periods of one record never overlap |
| UI-70 | Prepare a pay accrual (PROPOSED) | UI-58 | S08 | payroll.read; payroll.write | Access notice: restricted to payroll permission holders; staff records are synthetic (SYN-) | Accrual form: staff record and pay period, agreed base amount, source reference, optional due date (Save draft opens the accrual record) | — | What happens next: a draft has no effect; add any agreed additions or reductions with their reasons, then another holder of the approval permission approves it |
| UI-71 | Pay accrual record (PROPOSED) | UI-58 | S08 | payroll.read (the actions inside the page need more; see R2) | Accrual facts: staff record, period, state, base amount, approved, paid, outstanding | Change: on the preparer's own draft add or remove a line or abandon it (with a reason); on a posted original prepare a correction (corrected base amount and reason); links: review for approval (approval permission, not the preparer), record a payment (payment and full cash permissions, not on one's own pay record) | Lines of this version: line, kind, label, amount, reason (a remove button on the preparer's own draft) | Notices (pay is never reduced for a stock or cash difference; how a version is reversed); one table of versions and payments (the payment rows only with the full cash permission); links to Pay and, with the audit permission, to the latest document in History |
| UI-72 | Record a pay payment (PROPOSED) | UI-58 | S08 | payroll.read; payroll.pay; cash.full | Step 1: what this payment settles. Step 2: the chosen accrual or opening balance (staff record, what it is owed for, amount outstanding) | Step 1: one table of approved accruals and standing opening pay balances with an amount outstanding (never one's own pay record); step 2: payment form (salary account, amount paid, date paid, reference) | — | Notice: not a bank instruction; this records a payment already made from a salary account and sends nothing |

## Pruning notes

Each split below keeps the budget; drill-down reaches the pruned detail within two steps (T23).

- Overview (UI-01 to UI-05): about 14 tiles are grouped into 4 categories of at most 3 cards each. Any tile is two steps from the home view.
- Receive (UI-23 to UI-28): the two-step journey is split into 4 form steps for the receiver and a separate verifier node. Awaiting-verification detail is one list away.
- Issue (UI-14 to UI-16): item/batch/quantity and reference are separate steps. The pending view is a child node.
- Bill-book entry (UI-18 to UI-20): 5+ fields become 3 steps. Boundary assignment moves to the reconciliation.
- Period reconciliation (UI-40 to UI-42): the stock and bill columns are one table. Boundary lines and count-derived posting are child nodes.
- Case follow-up (UI-44 to UI-48): notify, link, cause/cash and close are separate forms reached from one action group.
- Supplier (UI-31 to UI-35): schedule information, invoice steps and credit are children. The timeline is the one table.
- Money (UI-49 to UI-55) and People (UI-56 to UI-59 and UI-69 to UI-72): each landing is a category list. Forms are children; payroll is a restricted subtree.
- Item (UI-07 to UI-09): the item form is split into identity and units/conversions pending the S01 contract.

## Open items

- The reorder review level of UI-04 and UI-10 (the stock threshold that prompts a reorder) is not the variance review level of UI-66 (a period-difference threshold on the item): it needs its own item field and screen, still unbuilt. UI-66 was relabelled "Item mode and variance review level" on 4 November 2026.
- Q-19 was answered provisionally on 3 November 2026 with this glossary's behavior taken as asked (the owner accepted S01's seven proposals, which include the three points below); it changes only through a reviewed contract change. The points were:
  - Whether a dashboard view's freshness strip counts as a region. A16 allows four cards per view and four regions per screen; a strip plus four cards would make five, so this draft uses the strip plus at most three cards.
  - Whether role shortcuts (Issue, Bills, Order and the others) are navigation outside the count. The primary-screen list in the contracts omits Issue, Bills and Order, while counter users land in Issue; this draft treats shortcuts as navigation.
  - Where the Review shortcut lands. Section 4.6 of the notebook reconciliation homes reconciliations, cases and receipt verification under Review and also under Counts and Purchases; this draft homes them under Counts and Purchases and uses Review as a shortcut to the Overview Review view.
- The T23 layout audit and component-level guard are not implemented. No screen has been built, rendered at phone or laptop width, or usability-tested.
- Per-role navigation trees (A16) are not defined beyond each role's landing node.
- Field sets marked "per S0x contract" are open until those slices' contracts are written. The contracts have no route for creating a purchase request yet (UI-22), and the capability table gained catalogue editing and clinic configuration from S01 (3 November 2026) but still has no entries for supplier schedule, return dispatch, internal transfer, item mode or review level, or import.
- The empty-list treatment is PROPOSED here; the contracts do not define it.
- S01 (3 November 2026) built the S01 rows and proposes nodes not listed here: the sign-in family (six pages), item details (optional generic name, manufacturer and category on a third optional node), pack size, add batch, add person, cover, and the person and grant action pages; see the [S01 UI contract](../application/s01-ui-contract.md). R4 is drawn only when it has something to say. The inventory had 68 rows until the four PROPOSED pay pages gained rows UI-69 to UI-72 (72 rows); the S00 statement of 69 screens was a miscount.
- UI track (3 November 2026, merged): the per-role navigation trees now exist in `src/clinic/ui/forest.py` and the T23 layout audit in `src/clinic/ui/glossary.py` and its tests, so the two open items above about trees and the audit are closed in code; the owner approved a Playwright development dependency on 3 November 2026 (USER-19) so the phone and laptop width rendering becomes a browser test (see [the UI track page](../application/ui-track.md)). Proposed nodes not listed here: "Your cover" (`/covers/`, any signed-in person, R1, R3, R4) and the shortcut bar; UI-62 is an overlay reached from a form's status area, not a menu child. Capabilities left "per S0x contract" on UI-12, UI-32, UI-49, UI-54, UI-66, UI-67 and UI-68 are named by S05 to S07; the prototypes inherit the parent's until then. UI-13 and UI-52 were reworded to four fields. Role landing screens (PROPOSED): counter Issue, stock coordinator Stock, finance operator Money, doctor reviewer Overview, pay administrator Pay, system maintainer History until S11 adds an operational-health row. The owner held the global navigation bar to four items as well (3 November 2026, USER-20), so "Your cover" sits under the person's name rather than in the bar.
- S02 (3 November 2026, merged) built UI-60 to UI-62 as the rows now read; History joins the global bar through the forest's `BUILT_ROUTES` entry for `/history/`.
- S03 (4 November 2026, merged) built UI-10 and UI-21 to UI-32 as the rows now read and proposes a node not listed here: "Add supplier" (R1, R2, R4) under UI-21. UI-10 shows "review level: not set" until S05 adds the catalogue field.
- S07 (4 November 2026, merged) built UI-49 and UI-52 to UI-55 as the rows now read and proposes a node not listed here: the control reconciliation (R1 as-of, R3 control accounts; `report.finance`) under UI-49.
- S04 (4 November 2026, merged) built UI-14 to UI-20 as described in its [task record](../tasks/s04-issuing/task.md) (UI-14 R1 location, mode, item, on-hand, available, FEFO suggestion and evaluation time; UI-15 R2 "what is this issue", bill book and number in full capture, use note, when it happened; UI-16 R2 the day's owner; UI-17 to UI-20 the bill-book entry in three steps); the expiring-cover example now lives on the built UI-14 and UI-15.
- UI/UX design pass (4 November 2026, merged): a region's label is its visible heading on every built screen, and the design system shows the record and interaction states above through six status kinds (draft, posted, checking, held, refused, info; see section 3 of the [design page](../application/ui-design.md)); the kinds are presentation, not new states. Its owner questions O-02, O-03 and O-05 ask for changes to rows frozen by USER-16 and to the Q-19 reading of where a blocking alert sits; the rows stand until the owner answers.
- S06 (4 November 2026, merged) built UI-11, UI-12, the UI-31 timeline, UI-33 to UI-35, UI-50, UI-51 and UI-67 with the regions listed in D06-18 of its [decision record](../application/s06-decision-record.md); screens for applying an advance or credit, recording a refund and linking a settlement after the fact are not built (the commands exist); the Money landing's supplier-payment entry and remainders are proposed for S07's extension point.
- S05 (4 November 2026, merged) built UI-13 and UI-36 to UI-48 and UI-66 as described in its [task record](../tasks/s05-counts/task.md) and D05-24 of its [decision record](../application/s05-decision-record.md), and proposes nodes not listed here: the adjustment review (`/stock/adjust/<id>/`, the second person who confirms at posting), count cancel and count set-aside (R1, R2, R4). As built: UI-37's scope is the medicine at every active location ("Count, step 1: medicine"); UI-38 hides the book quantity (blind count, D05-07) and marks uncounted lines; UI-39 shows book, found and difference per line and offers "Set this count aside"; UI-40's actions are acknowledge, assign boundary lines, open case, post; UI-66's capability is the PROPOSED `item.mode` with the interim guard `clinic.configure`, and its label is "Item mode and variance review level" (the field is `variance_review_level`, a period-difference threshold; the reorder "review level" of UI-04 and UI-10 keeps its name and is still unbuilt). The 15 prototype rows for these screens were retired on 4 November 2026 with the whole prototype mechanism (G05-22; retirement record `docs/tasks/ui-prototype-retirement/task.md`).
- S08 (4 November 2026, merged) built UI-58 and UI-59 as described in its [task record](../tasks/s08-payroll/task.md) and D08-16 of its [decision record](../application/s08-decision-record.md), and proposed four nodes under UI-58 that now have rows (UI-69 staff records and periods, UI-70 prepare a pay accrual, UI-71 the pay accrual record, UI-72 record a pay payment; PROPOSED, G08-26; the payment page lists opening pay balances since the people follow-up, D08-26). As built: UI-58 R1 shows access, staff records, how periods are set and the policy label rather than a pay period, because no clinic-wide pay period exists (periods belong to each staff record; proposed wording in the task record, gate G08-15); R4 is one combined table of corrections and payments, the payment rows shown only to `cash.full` holders and otherwise a corrections-only region with a line saying why; UI-59 has no R3. The pay subtree is shown only to `payroll.read` holders and the Pay breadcrumb comes from the forest with the viewer's capabilities.
- S09 (5 November 2026, merged) built UI-01 to UI-05 and UI-63 as described in its [task record](../tasks/s09-overview/task.md) and D09-18 to D09-21 of its [decision record](../application/s09-decision-record.md): UI-01 with R1 as_of, generated_at, filters and coverage, R2 "open the first exception" (the first category in the fixed order Review, Stock watch, Purchasing, Money), R3 the four categories with exception counts, R4 unknown or excluded counts and the restricted items left out; UI-02 to UI-05 with the freshness strip and three cards of at most five rows each; UI-63 with the filter-and-cutoff manifest and an unused R3. It proposes a node not listed here: "Report page" under UI-01 (R1 the envelope facts, R2 the figures and the export link, R3 filters and the table, R4 coverage, notes, basis and related links), one per metric at `/reports/<metric>/` with a transactions view. A figure a viewer may not see is shown as "withheld" (D09-15); "none" is an empty set and "unknown" an unknown cost. The reorder review level of UI-04 shows "review level not set" for every item until the catalogue field exists.
- S10 (5 November 2026, merged) built UI-68 as described in its [task record](../tasks/s10-import/task.md): R1 the batch (or the batch list on the home page), R2 the step's form (stage, validate, submit, withdraw, post, the abandon link), R3 the staged rows, paged, R4 the exceptions before approval with every blocking row linked and the no-invention notice. It proposes eight nodes not listed here under UI-68: new mapping, the source ledger, the cutover, the batch page, the row page, the approval page (which shows the batch, never its totals), the reconciliation sheet and the abandon page. The capability stays "per S10 contract" until `import.stage` and `import.approve` are registered (interim guard `clinic.configure`).
