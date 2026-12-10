"""Stock and Item screens through HTTP: direct unauthorized URLs fail (T12), the two-step item
form, the batch export, search and paging."""

from __future__ import annotations

import csv
import io
from collections.abc import Callable
from datetime import date

import pytest
from django.test import Client

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item
from clinic.identity import services as identity
from clinic.identity.models import IdentityEvent, User
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock, enrol, sign_in_client
from clinic.inventory import services as inventory
from clinic.inventory.models import Batch

pytestmark = pytest.mark.django_db

MakeUser = Callable[..., User]
AuthorityFor = Callable[..., Authority]


@pytest.fixture
def reader(designated: User, make_user: MakeUser, authority_for: AuthorityFor) -> User:
    person = make_user("reader")
    identity.apply_bundle(
        authority_for(designated), grantee=person, bundle="counter", reason="synthetic"
    )
    return person


@pytest.fixture
def exporter(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor,
    frozen_clock: Clock,
) -> User:  # fmt: skip
    person = make_user("exporter")
    identity.apply_bundle(
        authority_for(designated), grantee=person, bundle="stock_coordinator", reason="synthetic"
    )
    grant = identity.grant_capability(
        authority_for(designated), grantee=person, capability="data.export", reason="synthetic"
    )
    identity.review_grant(authority_for(second_admin), grant, approve=True)
    enrol(person, frozen_clock.now())
    return person


def _protected_paths(item: Item) -> list[str]:
    return [
        "/stock/",
        f"/stock/items/{item.pk}/",
        "/stock/batches/export.csv",
        "/stock/items/new/",
        f"/stock/items/{item.pk}/edit/identity/",
        f"/stock/items/{item.pk}/edit/units/",
        f"/stock/items/{item.pk}/details/",
        f"/stock/items/{item.pk}/packs/new/",
        f"/stock/items/{item.pk}/batches/new/",
        "/settings/",
        "/settings/clinic/",
        "/people/",
    ]


def test_t12_every_catalogue_url_refuses_an_anonymous_caller(paracetamol: Item) -> None:
    client = Client()
    for path in _protected_paths(paracetamol):
        response = client.get(path)
        assert response.status_code == 302, path
        assert response["Location"].startswith("/login/"), path
        assert b"Paracetamol" not in response.content
        post = client.post(path, {"sku": "SYN-HACK"})
        assert post.status_code == 302, path
    assert not Item.objects.filter(sku="SYN-HACK").exists()


def test_t12_a_reader_sees_stock_but_every_change_and_the_export_is_denied(
    reader: User, password: str, paracetamol: Item
) -> None:
    client = sign_in_client(reader, password)
    assert client.get("/stock/").status_code == 200
    assert client.get(f"/stock/items/{paracetamol.pk}/").status_code == 200
    denied = [
        p
        for p in _protected_paths(paracetamol)
        if p not in {"/stock/", f"/stock/items/{paracetamol.pk}/"}
    ]
    for path in denied:
        assert client.get(path).status_code == 403, path
    before = (Item.objects.count(), paracetamol.version)
    assert client.post("/stock/items/new/", {"sku": "SYN-X"}).status_code == 403
    assert (
        client.post(
            f"/stock/items/{paracetamol.pk}/edit/identity/", {"sku": "SYN-X", "version": "1"}
        ).status_code
        == 403
    )
    paracetamol.refresh_from_db()
    assert (Item.objects.count(), paracetamol.version) == before


def test_t12_batch_export_is_denied_without_the_export_capability_and_leaks_nothing(
    reader: User, password: str, paracetamol: Item, editor: Authority
) -> None:
    inventory.register_batch(
        editor, paracetamol, lot="SYN-LOT-9", expiry_date=date(2027, 1, 31), expiry_precision="day"
    )
    client = sign_in_client(reader, password)
    response = client.get("/stock/batches/export.csv")
    assert response.status_code == 403
    assert b"SYN-LOT-9" not in response.content
    assert IdentityEvent.objects.filter(action="access.denied", capability__contains="data.export")
    assert not IdentityEvent.objects.filter(action="export.batches").exists()


def test_t12_export_is_inert_for_an_unreviewed_or_mfa_less_grant(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, password: str,
    paracetamol: Item,
) -> None:  # fmt: skip
    person = make_user("pending")
    identity.apply_bundle(
        authority_for(designated), grantee=person, bundle="stock_coordinator", reason="x"
    )
    identity.grant_capability(
        authority_for(designated), grantee=person, capability="data.export", reason="x"
    )  # never reviewed
    client = sign_in_client(person, password)
    response = client.get("/stock/batches/export.csv")
    assert response.status_code in {302, 403}  # sent to set up MFA, never served
    assert response.status_code == 403 or response["Location"] == "/mfa/setup/"
    assert not IdentityEvent.objects.filter(action="export.batches").exists()


def test_the_export_returns_batches_with_an_audited_manifest_and_no_formulas(
    exporter: User, password: str, paracetamol: Item, editor: Authority, frozen_clock: Clock
) -> None:
    catalogue.update_item_details(
        editor, paracetamol, generic_name="", manufacturer="", category="",
        expected_version=paracetamol.version,
    )  # fmt: skip
    inventory.register_batch(
        editor,
        paracetamol,
        lot="=HYPERLINK(1)",
        expiry_date=date(2027, 1, 31),
        expiry_precision="day",
    )
    inventory.register_batch(
        editor, paracetamol, lot="SYN-M", expiry_date=date(2027, 3, 1), expiry_precision="month"
    )
    client = sign_in_client(exporter, password, frozen_clock)
    response = client.get("/stock/batches/export.csv")
    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/csv")
    assert response["Cache-Control"] == "no-store"
    rows = list(csv.DictReader(io.StringIO(response.content.decode())))
    lots = {row["lot"]: row for row in rows}
    assert "'=HYPERLINK(1)" in lots  # neutralized, not a live formula
    assert lots["SYN-M"]["expiry"] == "2027-03 (month only)"
    event = IdentityEvent.objects.get(action="export.batches")
    assert event.detail["rows"] == 2 and len(event.detail["sha256"]) == 64
    assert event.actor_id == exporter.pk


def test_formula_cells_are_neutralized() -> None:
    from clinic.catalogue.views import neutralize_cell

    for dangerous in ("=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx"):
        assert neutralize_cell(dangerous).startswith("'")
    assert neutralize_cell("SYN-OK") == "SYN-OK"


def test_the_two_step_item_form_creates_the_item_with_exact_units(
    editor: Authority, password: str
) -> None:
    person = editor.user
    assert person is not None
    client = sign_in_client(person, password)
    first = client.post(
        "/stock/items/new/",
        {"sku": "SYN-0100", "display_name": "SYN Amoxicillin", "strength_text": "250 mg",
         "dosage_form": "capsule"},
    )  # fmt: skip
    assert first.status_code == 302 and first["Location"] == "/stock/items/new/units/"
    step2 = client.get("/stock/items/new/units/")
    assert b"Step 2 of 2" in step2.content
    done = client.post(
        "/stock/items/new/units/",
        {"base_unit": "capsule", "quantum": "1", "pack_label": "strip", "units_per_pack": "10"},
    )
    assert done.status_code == 302
    item = Item.objects.get(sku="SYN-0100")
    strip = item.conversions.get(unit_key="strip")
    assert catalogue.to_base_quantity(item, strip, "10").to_wire() == "100.000000"


def test_a_fractional_tablet_pack_is_refused_inline_and_keeps_the_entered_values(
    editor: Authority, password: str
) -> None:
    client = sign_in_client(_user(editor), password)
    client.post(
        "/stock/items/new/",
        {"sku": "SYN-0101", "display_name": "SYN Tab", "strength_text": "1 mg",
         "dosage_form": "tablet"},
    )  # fmt: skip
    response = client.post(
        "/stock/items/new/units/",
        {"base_unit": "tablet", "quantum": "1", "pack_label": "half", "units_per_pack": "1/2"},
    )
    assert response.status_code == 200
    body = response.content.decode()
    # P-09: the refusal says what a pack must hold, without a ratio rule.
    assert "whole number of stock units (at least 1)" in body and 'value="1/2"' in body
    assert 'role="alert"' in body and 'aria-invalid="true"' in body
    assert not Item.objects.filter(sku="SYN-0101").exists()


def test_step_two_without_step_one_goes_back_to_step_one(editor: Authority, password: str) -> None:
    client = sign_in_client(_user(editor), password)
    response = client.get("/stock/items/new/units/")
    assert response.status_code == 302 and response["Location"] == "/stock/items/new/"


def test_the_ambiguity_warning_shows_same_name_items_without_merging(
    editor: Authority, password: str, paracetamol: Item
) -> None:
    client = sign_in_client(_user(editor), password)
    response = client.post(
        "/stock/items/new/",
        {"sku": "", "display_name": "SYN Paracetamol", "strength_text": "250 mg",
         "dosage_form": "tablet"},
    )  # fmt: skip
    assert response.status_code == 200  # the empty code keeps the form open
    body = response.content.decode()
    assert "Items with the same name already exist" in body and "SYN-0001" in body


def test_a_stale_edit_gets_a_version_conflict_message(
    editor: Authority, password: str, paracetamol: Item
) -> None:
    client = sign_in_client(_user(editor), password)
    stale = paracetamol.version
    catalogue.update_item_details(
        editor, paracetamol, generic_name="a", manufacturer="b", category="c",
        expected_version=stale,
    )  # fmt: skip
    response = client.post(
        f"/stock/items/{paracetamol.pk}/details/",
        {"generic_name": "mine", "manufacturer": "", "category": "", "version": str(stale)},
    )
    assert response.status_code == 200 and b"Someone else changed this item" in response.content
    assert b'value="mine"' in response.content  # the person's entry is kept for comparison


def test_the_list_searches_pages_and_clamps_the_page_size(
    editor: Authority, reader: User, password: str
) -> None:
    for number in range(30):
        catalogue.create_item(
            editor, sku=f"SYN-{number:04d}", display_name=f"SYN Drug {number:02d}",
            strength_text="1 mg", dosage_form="tablet", base_unit="tablet", quantum="1",
        )  # fmt: skip
    client = sign_in_client(reader, password)
    first = client.get("/stock/")
    assert first.content.count(b"/stock/items/") == 25 and b"Next page" in first.content
    page2_url = first.content.decode().split("Next page")[0].rsplit('<a href="', 1)[1].split('"')[0]
    second = client.get("/stock/" + page2_url.replace("&amp;", "&"))
    assert second.content.count(b"/stock/items/") == 5
    assert b"up to 100 per page" in client.get("/stock/?page_size=5000").content
    assert b"up to 1 per page" in client.get("/stock/?page_size=-3").content
    assert b"up to 25 per page" in client.get("/stock/?page_size=abc").content
    found = client.get("/stock/?q=drug+07")
    assert found.content.count(b"/stock/items/") == 1
    empty = client.get("/stock/?q=nothing-like-this")
    assert b"Nothing matches" in empty.content


def test_batch_notices_count_expired_and_held_batches(
    editor: Authority, reader: User, password: str, paracetamol: Item
) -> None:
    inventory.register_batch(
        editor, paracetamol, lot="SYN-OLD", expiry_date=date(2020, 1, 31), expiry_precision="day"
    )
    inventory.register_batch(
        editor, paracetamol, lot="", expiry_date=None, expiry_precision="unknown"
    )
    client = sign_in_client(reader, password)
    body = client.get("/stock/").content.decode()
    assert (
        "Batches expired: 1" in body
        and "held or quarantined (lot or expiry not verified): 1" in body
    )
    assert Batch.objects.count() == 2


def test_item_detail_for_an_unknown_id_is_404_not_a_data_leak(reader: User, password: str) -> None:
    client = sign_in_client(reader, password)
    assert client.get("/stock/items/00000000-0000-0000-0000-000000000000/").status_code == 404


def _user(authority: Authority) -> User:
    if authority.user is None:
        raise AssertionError("fixture authority has a user")
    return authority.user


def test_the_pack_form_opens_without_errors_before_anything_is_typed(
    editor: Authority, password: str, paracetamol: Item
) -> None:
    """P-11: the pack form was bound on GET and opened showing "required" errors."""
    client = sign_in_client(_user(editor), password)
    html = client.get(f"/stock/items/{paracetamol.pk}/packs/new/").content.decode()
    assert "errorlist" not in html and 'aria-invalid="true"' not in html


def test_an_item_in_use_shows_its_fixed_fields_read_only_with_the_reason(
    editor: Authority, password: str, paracetamol: Item, frozen_clock: Clock
) -> None:
    """P-10: frozen fields are read-only inputs saying why, not editable inputs refused later."""
    client = sign_in_client(_user(editor), password)
    reason = "Fixed: the item is in use."
    free = client.get(f"/stock/items/{paracetamol.pk}/edit/identity/").content.decode()
    assert reason not in free and "readonly" not in free
    Item.objects.filter(pk=paracetamol.pk).update(units_frozen_at=frozen_clock.now())
    identity_html = client.get(f"/stock/items/{paracetamol.pk}/edit/identity/").content.decode()
    assert identity_html.count(reason) == 3 and identity_html.count("readonly") == 3
    units_html = client.get(f"/stock/items/{paracetamol.pk}/edit/units/").content.decode()
    assert units_html.count(reason) == 2 and units_html.count("readonly") == 2
    assert 'aria-describedby="id_sku_help"' in identity_html
