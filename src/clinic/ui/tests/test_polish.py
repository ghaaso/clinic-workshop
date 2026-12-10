"""The UI polish follow-up (wording, forms and navigation; docs/tasks/polish-followup/task.md):
the shared helpers it added, each checked on its own."""

from __future__ import annotations

from django import forms
from django.template.loader import render_to_string

from clinic.catalogue.forms import ItemUnitsEditForm, freeze
from clinic.identity.forms import grant_choices, plain_meaning
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.ui.context import bar_for
from clinic.ui.forest import ROLES
from clinic.ui.forms import ClinicForm
from clinic.ui.wording import no_access


def test_a_refusal_names_what_is_missing_and_keeps_the_capability_as_a_trailing_reference() -> None:
    assert (
        no_access("receiving deliveries", "receipt.create")
        == "Your access does not include receiving deliveries (receipt.create)."
    )


class _Entry(ClinicForm):
    sku = forms.CharField(label="Item code")
    note = forms.CharField(label="Note", required=False)


def test_a_bare_required_is_replaced_by_the_sentence_the_service_gave() -> None:
    """P-06: "Required." said nothing; the refusal's own sentence says what to do."""
    form = _Entry({"sku": "SYN-1", "note": ""})
    form.add_clinic_error(
        ClinicError(
            ErrorCode.INVALID_VALUE, "Enter the item code.", field_errors={"sku": ["Required."]}
        )
    )
    assert form.errors["sku"] == ["Enter the item code."]
    other = _Entry({"sku": "SYN-1", "note": ""})
    other.add_clinic_error(
        ClinicError(
            ErrorCode.INVALID_VALUE, "Enter the item code.", field_errors={"sku": ["Too long."]}
        )
    )
    assert other.errors["sku"] == ["Too long."], "only the bare placeholder is replaced"


def test_an_unbound_form_can_still_show_a_refusal() -> None:
    """P-11 opens some forms unbound (the second-step setup start); adding an error to one used to
    raise AttributeError (no cleaned_data), a 500 page instead of the message."""
    form = _Entry()
    assert not form.is_bound
    form.add_clinic_error(ClinicError(ErrorCode.INVALID_VALUE, "Confirm your authenticator first."))
    assert form.non_field_errors() == ["Confirm your authenticator first."]
    assert "sku" not in form.errors, "no required error before anything is typed"


def test_a_supplier_page_marks_purchases_as_the_current_bar_item() -> None:
    """P-18: /suppliers/... belongs under Purchases, which does not start with its address."""
    everyone = frozenset().union(*(role.capabilities for role in ROLES))

    def current(path: str) -> list[str]:
        marked = []
        for item in bar_for(everyone, path):
            members = item.get("members", [item])
            marked += [m["label"] for m in members if m["current"]]
        return marked

    assert current("/suppliers/1c0a8c1e-0000-0000-0000-000000000000/") == ["Purchases"]
    assert current("/purchases/receive/") == ["Purchases"]
    assert current("/stock/") == ["Stock"]


def test_the_shared_form_page_styles_an_ending_as_a_danger_action_only_when_flagged() -> None:
    """P-19: an ending or a reset is an outlined danger button that names the effect."""
    form = _Entry()
    base = {"form": form, "heading": "End access", "submit_label": "End access"}
    plain = render_to_string("clinic/form_page.html", base)
    flagged = render_to_string("clinic/form_page.html", {**base, "danger": True})
    assert '<button type="submit">End access</button>' in plain
    assert '<button type="submit" class="danger">End access</button>' in flagged


def test_a_field_fixed_by_use_is_read_only_and_says_why() -> None:
    form = ItemUnitsEditForm()
    freeze(form, ("base_unit", "quantum"))
    html = str(form["base_unit"]) + str(form["quantum"])
    assert html.count("readonly") == 2
    assert form.fields["quantum"].help_text == "Fixed: the item is in use."
    assert form.fields["base_unit"].widget.attrs["aria-describedby"] == "id_base_unit_help"


def test_access_choices_lead_with_the_meaning_and_carry_no_slice_note() -> None:
    """P-13: meaning first, the code and level after it, no "(S01 addition)"."""
    singles = dict(grant_choices()[2][1])
    assert singles["issue.post"] == "Post an issue so it changes stock (issue.post; ordinary)"
    assert plain_meaning("clinic.configure") == "Change clinic settings and locations"
    assert not any("addition" in label for label in singles.values())
