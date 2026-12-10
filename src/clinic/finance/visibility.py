"""The correction of a close of a touched cash account is a document the viewer may not see
(S07 follow-up, gate round 1 of 8c02fc6, W1; D07-29).

Every amount of such a close is withheld (D07-26): the count less the variance is the recorded
cash. A correction moves recorded cash toward the count, so a full correction's amount is the
close's variance, and a count typed as the sum of the visible lines makes that variance the
hidden total. For a viewer who does not see everything that touched the account, its corrections
(and their reversals) are therefore hidden like the salary account's own documents: left out of
History, document detail, operation status, every list and every figure, through the same
registry (``operations.visibility.HIDDEN_RULES``) and the same line filter. The account counts as
touched by the other rules only; a correction never touches a cash account of its own.
"""

from __future__ import annotations

from django.db.models import Q

from clinic.finance.models import CashAccount, CashCorrection, JournalLine
from clinic.identity.permissions import Authority


def corrections_of_withheld_closes(authority: Authority) -> Q | None:
    from clinic.finance.reports import hidden_line_filter

    others = hidden_line_filter(authority, skip=corrections_of_withheld_closes)
    if others is None:
        return None
    cash_ledgers = CashAccount.objects.values("account_id")
    touched = JournalLine.objects.filter(others, account_id__in=cash_ledgers).values("account_id")
    corrections = CashCorrection.objects.filter(cash_account__account_id__in=touched).values(
        "document_id"
    )
    return Q(pk__in=corrections) | Q(reversal_of_id__in=corrections)
