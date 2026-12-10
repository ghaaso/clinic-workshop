"""S08 rules on the generic reversal of pay documents (D08-08, D08-20, D08-21).

- Nobody reverses a document of their own pay: an accrual, a correction or a payment of the
  staff record linked to them.
- An accrual or a correction is reversed by a second person: neither its maker nor its approver
  (gate G08-02). Reversing a reduction raises what is due again, and reversing an original frees
  its period for a new accrual, so one person alone must not do either. Until Q-03 says who may,
  the reversal needs a third holder of ``payroll.approve``.

Registered with ``operations.reversal.REVERSAL_CHECKS`` by the app's ``ready()``; migrations
0009 and 0011 check the same in the database when the reversal document is inserted.
"""

from __future__ import annotations

from clinic.identity.permissions import Authority
from clinic.operations.kernel import CommandContext
from clinic.operations.models import PostedDocument
from clinic.people.accruals import _not_own
from clinic.people.models import PayAccrual, PayPayment
from clinic.people.staff import actor
from clinic.shared.errors import ClinicError, ErrorCode

WHAT = "reverse a document of"


def no_reversal_of_own_pay(ctx: CommandContext, original: PostedDocument) -> None:
    if not original.doc_type.startswith("people."):
        return
    accrual = PayAccrual.objects.select_related("employee").filter(posted_document=original)
    payment = PayPayment.objects.select_related("employee").filter(document=original)
    found = accrual.first() or payment.first()
    if found is None:
        return
    _not_own(ctx.authority, found.employee, WHAT)
    if isinstance(found, PayAccrual):
        me = actor(ctx.authority).pk
        if me in (found.created_by_id, original.posted_by_id):
            raise ClinicError(
                ErrorCode.FORBIDDEN,
                "The person who prepared or approved this pay accrual does not reverse it.",
                suggested_next_action="Ask another holder of the approval permission.",
            )


# The notes beside the reversal form on Document detail (kernel registry G08-24, PE-06),
# registered by the app's ready(). One plain sentence each, never an amount: the kernel asks
# only for a document the viewer may see and may still reverse, and these return nothing to a
# viewer without payroll.read in case a later caller asks more widely.
ORIGINAL_NOTE = "Reversing this accrual frees its source and its pay period for a new accrual."
REDUCTION_NOTE = "Reversing this reduction raises what is due to the employee again."


def _version(authority: Authority, document: PostedDocument) -> PayAccrual | None:
    if not authority.has("payroll.read"):
        return None
    return (
        PayAccrual.objects.filter(posted_document=document)
        .only("pk", "corrects", "delta_minor")
        .first()
    )


def original_accrual_note(authority: Authority, document: PostedDocument) -> str | None:
    """An original accrual's reversal frees its source and period (D08-07)."""
    version = _version(authority, document)
    if version is None or version.corrects_id is not None:
        return None
    return ORIGINAL_NOTE


def reduction_note(authority: Authority, document: PostedDocument) -> str | None:
    """A reduction's reversal raises what is due again (D08-09); a raising correction gets none."""
    version = _version(authority, document)
    if version is None or version.corrects_id is None:
        return None
    if version.delta_minor is None or version.delta_minor >= 0:
        return None
    return REDUCTION_NOTE
