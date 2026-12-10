"""Which posted documents a person may see (D02-11; review round 1, R6 and R12).

``audit.read`` shows stock documents, finance documents also need ``report.finance``, restricted
ones ``payroll.read``; registered rules can hide more (``HIDDEN_RULES``: documents that moved a
salary-paying cash account also need ``cash.full``, S08). A document the viewer may not see
answers like a missing one (FORBIDDEN, nothing about its existence), and a list that names other
documents, such as the later postings that block a reversal, names only the visible ones and
counts the rest.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from django.db.models import Q, QuerySet

from clinic.identity.permissions import Authority
from clinic.operations.models import PostedDocument

VIEW_NEEDS: dict[str, tuple[str, ...]] = {
    "stock": ("audit.read",),
    "finance": ("audit.read", "report.finance"),
    "restricted": ("audit.read", "payroll.read"),
    "security": ("audit.read",),
}
NOT_VISIBLE = "You cannot perform or view this."

# Further rules a module registers for documents a viewer may not see even with the class's
# capabilities (additive, S08 D08-14): each takes the viewer and returns a filter matching the
# documents hidden from them, or None. The salary-account rule (documents that moved a
# salary-paying cash account need ``cash.full``) is registered by ``clinic.people``.
HiddenRule = Callable[[Authority], Q | None]
HIDDEN_RULES: list[HiddenRule] = []


def register_hidden_rule(rule: HiddenRule) -> HiddenRule:
    if rule not in HIDDEN_RULES:
        HIDDEN_RULES.append(rule)
    return rule


def hidden_from(authority: Authority) -> Q | None:
    """One filter matching every document a registered rule hides from ``authority``."""
    found: Q | None = None
    for rule in HIDDEN_RULES:
        part = rule(authority)
        if part is not None:
            found = part if found is None else found | part
    return found


def visible_classifications(authority: Authority) -> list[str]:
    return [name for name, needs in VIEW_NEEDS.items() if authority.has(*needs)]


def visible_documents(authority: Authority) -> QuerySet[PostedDocument]:
    documents = PostedDocument.objects.filter(classification__in=visible_classifications(authority))
    hidden = hidden_from(authority)
    return documents.exclude(hidden) if hidden is not None else documents


def can_view(authority: Authority, document: PostedDocument) -> bool:
    if document.classification not in visible_classifications(authority):
        return False
    hidden = hidden_from(authority)
    return hidden is None or not PostedDocument.objects.filter(hidden, pk=document.pk).exists()


def split_visible(
    authority: Authority, documents: Iterable[PostedDocument]
) -> tuple[list[PostedDocument], int]:
    """The documents ``authority`` may see, and how many others were left out."""
    allowed = set(visible_classifications(authority))
    documents = list(documents)
    rule = hidden_from(authority)
    withheld: set[object] = set()
    if rule is not None:
        ids = [document.pk for document in documents]
        withheld = set(PostedDocument.objects.filter(rule, pk__in=ids).values_list("pk", flat=True))
    shown: list[PostedDocument] = []
    hidden = 0
    for document in documents:
        if document.classification in allowed and document.pk not in withheld:
            shown.append(document)
        else:
            hidden += 1
    return shown, hidden


def describe(authority: Authority, documents: Iterable[PostedDocument], limit: int = 10) -> str:
    """Comma-separated numbers of the visible documents, then a count of the hidden ones."""
    shown, hidden = split_visible(authority, documents)
    parts = [document.number for document in shown[:limit]]
    if len(shown) > limit:
        parts.append(f"{len(shown) - limit} more")
    if hidden:
        parts.append(f"{hidden} later posting{'' if hidden == 1 else 's'} you cannot view")
    return ", ".join(parts)
