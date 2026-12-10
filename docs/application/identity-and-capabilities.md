# Identity, capabilities and recovery (S01)

Status: PROPOSED engineering choices made while implementing S01 on 3 November 2026 under the owner's authorization of 2 November 2026 ([AGENTS.md](../../AGENTS.md)). They implement decision A09 and the capability model of the [contracts](../technical-plan/contracts-and-permissions.md); they confirm no staff assignment. Everything below is exercised only with synthetic accounts. Decision context: [S01 decision record](s01-decision-record.md). Task state: [S01 task record](../tasks/s01-catalogue/task.md).

## What exists

- **One named account per person.** `clinic_identity.User` (username, full name). No shared or generic account is created by the software, there is no superuser or staff flag, and the generic Django admin is not installed. A leaver's account is deactivated, never deleted.
- **Capabilities, not roles.** A capability is a name such as `stock.adjust`. A *grant* gives one capability to one person for a window, with a reason, a separate **maker** (`granted_by`) and **reviewer** (`reviewed_by`), and an optional documented exception. Bundles (below) are only a way to create several grants at once; nothing assigns a bundle to a real person.
- **Three levels** (registry: `src/clinic/identity/capabilities.py`, seeded into the database by migration `0002`):
  - *ordinary*: works as soon as granted.
  - *privileged*: works only after **another person** confirms the grant, and only in a session that passed the **second step** (MFA).
  - *restricted* (payroll, financial approval, cash complete history, infrastructure, and the power to grant restricted access): as privileged, and only a holder of `grant.restricted` (the designated clinic authority) may grant, confirm, follow up or revoke them; they can never be lent as cover.
- **Cover (delegation).** A person lends a capability they hold *directly* to a colleague for at most 14 days. It ends by itself, ends the moment the lender loses the capability, is never chained, never carries a restricted power, and a privileged one needs its own confirmation by someone who is neither maker, lender nor borrower.
- **Sessions.** Server-side, one hour idle, twelve hours absolute, ended by any password change, MFA reset or replacement, or deactivation (a per-account generation number).
- **Sign-in throttle** (identity follow-up, 6 November 2026, [D01-23](s01-decision-record.md)). Wrong passwords never lock an account. They are counted per account and *source* (a known device: a browser where the account completed a sign-in, second step included, recognised by a signed `clinic_device` cookie that a password change or reset, MFA reset or deactivation invalidates; else the client address), per account, and per client address; a full counter pauses only what it counts, for 15 minutes: 5 failures pause one account from one source, 10 close one account to every source except its known devices, 20 pause one address for everyone without a known device. After a first pause each later failure from that source or address pauses again at once, until a correct sign-in from that source, the console or a quiet day. While an account is closed, each failing source is spent: a fresh one pauses the account once more, and every spent source is paused for an hour (a proposed figure) and can no longer pause the account at once, so nobody can hold an account closed with one or a few sources. The windows are fixed (up to about twice a limit around a boundary). A paused attempt is refused before the password is read, with the same message as every other refusal. Unknown names are counted exactly like accounts, and no counter stores a typed name. Wrong second-step codes and wrong current passwords in a password change (which only a session past the password can send) still lock the account itself after five, so whoever has the password can lock the person out everywhere until the maintainer unlocks it (an owner question in the identity follow-up record).
- **Passwords** are hashed with Django's scrypt (memory-hard, no extra package); hashes made earlier with PBKDF2 are rewritten at the person's next correct sign-in ([D01-24](s01-decision-record.md)). Argon2 needs the `argon2-cffi` package, an owner decision.
- **Landing.** After sign-in a person goes to `/start/`, which sends them to the first screen of their own global bar, or shows a neutral page when their access opens no screen yet (PROPOSED under owner question O-01, [D01-26](s01-decision-record.md)).
- **Audit.** Every identity action and every refusal is an append-only `IdentityEvent` (no passwords, codes or secrets). The runtime database role can insert and read the table but not update, delete or truncate it. S02's general audit event is expected to absorb it.

## Capabilities and suggested bundles

The table is the registry as of S01 (a test keeps this document, the registry and the seeded database in step). "Level" is the S01 proposal; the owner's Q-03 answer decides who gets what.

| Capability | Level | Meaning |
| --- | --- | --- |
| `catalogue.read` | ordinary | See the medicine catalogue: items, units, batches. |
| `catalogue.edit` | ordinary | Add and change items, unit conversions, batches (S01 addition). |
| `stock.read` | ordinary | See stock levels and locations. |
| `issue.create` | ordinary | Start an issue of stock to a patient or for use. |
| `issue.post` | ordinary | Post an issue so it changes stock. |
| `receipt.create` | ordinary | Record a delivery check. |
| `receipt.post` | ordinary | Post an accepted receipt so it changes stock. |
| `purchase.request` | ordinary | Request a purchase. |
| `purchase.approve` | restricted | Approve a purchase request (financial approval). |
| `count.capture` | ordinary | Count stock and save observations. |
| `stock.adjust` | privileged | Post a reviewed stock adjustment. |
| `stock.reverse` | privileged | Reverse a posted stock document. |
| `case.close` | privileged | Close a discrepancy case. |
| `supplier.read` | ordinary | See suppliers and their balances. |
| `invoice.post` | privileged | Post a supplier invoice. |
| `credit.post` | privileged | Post a supplier credit. |
| `money.pay` | privileged | Pay a supplier or a non-payroll obligation. |
| `expense.post` | privileged | Post an expense. |
| `money.receive` | privileged | Record a cash receipt. |
| `cash.full` | restricted | See the complete history of a cash account that may pay salaries. |
| `cash.close` | restricted | Close a cash account at a cutoff. |
| `payroll.read` | restricted | See pay records (restricted). |
| `payroll.write` | restricted | Change pay records (restricted). |
| `payroll.approve` | restricted | Approve a pay accrual (restricted). |
| `payroll.pay` | restricted | Record a pay payment (restricted). |
| `report.stock` | ordinary | See stock reports. |
| `report.finance` | privileged | See permitted finance reports (salary excluded). |
| `data.export` | privileged | Export data: batches, stock, finance within the viewer's scope. |
| `user.manage` | privileged | Create people, assign and review ordinary and privileged access. |
| `grant.restricted` | restricted | Grant, review or reset restricted powers (designated authority). |
| `audit.read` | privileged | Read the audit trail within the viewer's scope. |
| `clinic.configure` | privileged | Change clinic settings and locations (S01 addition). |
| `system.deploy` | restricted | Deploy the application (infrastructure authority). |
| `system.backup` | restricted | Run and verify backups (infrastructure authority). |
| `system.recover` | restricted | Restore the system from backup (infrastructure authority). |
| `reconciliation.review` | privileged | Review a period reconciliation and post count-derived usage. |
| `reference.record` | ordinary | Enter bill-book lines, ordinary or missing-medicine. |
| `case.notify` | ordinary | Record who was told about a case (in-app only). |
| `receipt.verify` | ordinary | Verify and post another person's delivery check. |
| `order.line.update` | ordinary | Set an order line's not-supplied disposition. |

Suggested bundles (the "Yes" cells of the contract's role table; optional and separate-grant cells are left out):

- **counter**: `catalogue.read`, `stock.read`, `issue.create`, `issue.post`, `reference.record`, `report.stock`
- **stock coordinator**: `catalogue.read`, `catalogue.edit`, `stock.read`, `issue.create`, `issue.post`, `receipt.create`, `receipt.post`, `purchase.request`, `count.capture`, `order.line.update`, `reference.record`, `report.stock`
- **finance operator**: `supplier.read`, `invoice.post`, `credit.post`, `money.pay`, `expense.post`, `money.receive`, `reference.record`, `report.finance`
- **doctor reviewer**: `catalogue.read`, `stock.read`, `count.capture`, `supplier.read`, `invoice.post`, `credit.post`, `report.stock`, `report.finance`, `audit.read`

Pay administrator and system maintainer have no default bundle: payroll and infrastructure powers are always separate explicit grants.

## Explaining an assignment

For any person, `uv run --locked python manage.py explain_access <username> --settings=<settings>` lists every grant and cover: the capability and level, its state (effective, awaiting review, expired, revoked, not yet effective), the reason given, who made it, who confirmed it, any written exception, and the window. The same list is the table on the person's Access screen (UI-57). A maintainer can therefore say, for every capability anyone holds, who gave it, why, and who checked it.

## First set-up of an installation (console)

Nobody can sign in on a new installation, and the software never guesses accounts. The maintainer creates the designated authority from the server console:

```bash
uv run --locked python manage.py bootstrap_access <username> "<Full name>" user.manage grant.restricted --reason "<why>" --settings=<settings>
```

The command prints a one-time temporary password. The person signs in, chooses their own password and sets up the second step. The console grants carry the reason as their written exception and do not lapse (so a one-person clinic is never locked out of its own system); they are listed on the People screen for a second person to confirm when one exists. After that, access is managed on the People screen.

## Recovery runbook (tested with synthetic accounts)

| Situation | Who | What happens | Tests |
| --- | --- | --- | --- |
| Forgot a password | A `user.manage` holder if the person has never held privileged access; the designated authority (`grant.restricted`) if they hold or ever held privileged access; the maintainer's console only if they hold or ever held restricted powers | A new one-time temporary password is shown once; the person's sessions end; they must choose their own at next sign-in | `test_review_findings.py::test_c2_*` |
| Lost the authenticator, still has recovery codes | The person | A recovery code (single use, stored hashed) replaces the code at the second step; they are sent to set up a new authenticator when two or fewer codes remain | `test_mfa_recovery.py`, `test_views.py` |
| Lost the authenticator and the codes | The same three tiers as for a password; **never oneself** | MFA and recovery codes are cleared, every session of the person ends, privileged powers stay inert until the person sets up a new authenticator; the event records who identified the person and how | `test_mfa_recovery.py::test_lost_authenticator_and_codes_*` |
| The person holds or **ever held** *restricted* powers (including the designated authority itself, even after its restricted grant was revoked) | The maintainer, at the server console only | `manage.py reset_mfa <username> --reason "<how identified>"` and `manage.py reset_password <username> --reason "<how identified>"` (a one-time temporary password is printed; the person must change it; sessions end; any lockout is cleared): both recorded as console events. The application refuses these in the browser so one designated authority cannot take over another. Django's own `changepassword` and `createsuperuser` are disabled because they leave no audit trail | `test_review_findings.py::test_c2_credentials_of_a_restricted_holder_*`, `test_console_and_events.py` |
| Someone leaves | A `user.manage` holder (the designated authority if the person holds privileged access) | Account deactivated, sessions end at once, all grants and cover to and from them revoked | `test_mfa_recovery.py::test_a_leaver_loses_everything_at_once` |
| Paused by someone guessing the username | Usually nobody: the person signs in from a device they used before, or waits 15 minutes. If needed, the maintainer, console | `manage.py unlock_account <username> --reason "..."` clears the account's own counters and any second-step lock (an address counter is left: it counts other names too); audited. Password resets clear them too | `test_signin_throttle.py`, `test_review_round2.py::test_n5_*` |
| Everyone at one address (the clinic's Wi-Fi, say) refused on new browsers after someone tried many names from it | The maintainer, console | `manage.py unlock_address <address> --reason "..."` clears that address's counter (IPv6 per /64); it does not end by itself while failures keep coming; audited | `test_signin_throttle.py::test_the_console_clears_a_paused_address` |
| Sole designated authority loses everything | The maintainer, console | `reset_password` and `reset_mfa`, then `bootstrap_access` (idempotent) if a grant is missing | `test_console_and_events.py` |
| Privilege self-grant attempt | Anyone | Refused in the service and by a database check constraint; recorded as a denied event | `test_grants.py` |

**Rule for credential resets (gate finding G01-01):** revoking or rejecting access does not make a person ordinary again. An in-application password or MFA reset is possible only (a) by a `user.manage` holder for a person who has never held privileged or restricted access (any privileged or restricted grant ever requested counts, including one still pending, rejected or revoked before it was confirmed), or (b) by a `grant.restricted` holder for a person who holds or ever held privileged access but never held restricted powers. Anyone who holds or ever held restricted powers is reset only through the audited console. Otherwise a user manager could revoke a privileged person's grants, reset their credentials and sign in as them.

Hand the temporary password to the person in person: whoever creates or resets an account knows it until the person changes it, and the application cannot tell who signs in first. Privileged grants are therefore not confirmed until the person has chosen their own password, and the confirmer should check with the person.

Known limits, recorded rather than hidden: the authenticator secret is stored in the database in clear (protected by database access, not encryption; encryption needs a key held outside the database, an S11 hosting decision); a person's first authenticator is trusted on first use, which is why privileged grants cannot be confirmed until the person has chosen their own password; the sign-in throttle cannot tell people apart who share one address and have no device cookie (a new browser, cleared cookies): someone at the clinic's own address can pause sign-in there for them (5 failures against one name are enough for that person); an attacker with many addresses gets 10 guesses per account and then one per 15 minutes, and can keep a person off new devices with about 96 addresses reused daily or a fixed pool of about 40; whoever has a person's password can lock that person out everywhere with wrong second-step codes; and 20 failures per address per 15 minutes across names; the per-address request limit is the proxy's (S11); sign-in timing can reveal whether a username exists to a patient attacker, and until everyone has signed in once after the scrypt change, an account still on PBKDF2 answers faster than an unknown name.

## Refused requests on routes several roles open

`requires("a", "b")` needs every named capability. A route that more than one capability set opens passes the whole list as `requires(*first_set, tried=[first_set, second_set, ...])`; the `access.denied` event then carries every alternative in `detail.alternatives` (the `capability` column still shows only the first set). A route that does not pass `tried` records only its own names. Known limit: the UI track's `requires_any` (`clinic/ui/access.py`, owned by that track) guards each alternative with a separate `requires`, so until it passes `tried` the refusal records only the first alternative's names.
