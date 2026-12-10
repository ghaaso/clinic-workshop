"""T23 (as far as S01 reaches) and the keyboard/accessibility audit of every S01 screen.

Renders each screen as a signed-in person, then checks the HTML: at most four regions, exactly
the regions the registry declares, at most four fields per form step, every field labelled,
focusable controls only, landmarks and a skip link. This is a structural audit of server-rendered
HTML; it is not a usability test and not a screen-reader test.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from django.template import Context, Template, TemplateSyntaxError
from django.test import Client

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item
from clinic.identity import services as identity
from clinic.identity.models import CapabilityGrant, User
from clinic.identity.testing import Clock, enrol, sign_in_client
from clinic.inventory import services as inventory
from clinic.ui.screens import BY_KEY, SCREENS
from clinic.ui.templatetags.ui_tags import RegionBudgetError, count_fields

pytestmark = pytest.mark.django_db

GLOSSARY = Path(__file__).resolve().parents[4] / "docs" / "technical-plan" / "ui-state-glossary.md"


class Audit(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.regions: list[str] = []
        self.step_fields: list[tuple[int, int]] = []  # (declared fields, step)
        self.ids: set[str] = set()
        self.id_list: list[str] = []  # every id as written, to find a duplicate
        self.describedby: list[str] = []  # every aria-describedby reference
        self.label_targets: set[str] = set()
        self.controls: list[dict[str, str | None]] = []
        self.problems: list[str] = []
        self.h1 = 0
        self.main = False
        self.first_link: str | None = None
        self.nav_labelled = False
        self.lang = ""
        self.aria_labels: set[str] = set()
        self.main_items = 0  # top-level items of the Main navigation (owner decision USER-20)
        self._in_main = False
        self._main_depth = 0
        self.main_text = ""
        self.label_text: dict[str, str] = {}  # what each label says, by the id it names
        self._open_label = ""
        self.unlabelled_cells = 0  # table cells that would stack without a name at phone width
        self.table_heads = 0

    def handle_data(self, data: str) -> None:
        if self._in_main:
            self.main_text += data
        if self._open_label:
            self.label_text[self._open_label] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "label":
            self._open_label = ""
        if self._in_main and tag == "ul":
            self._main_depth -= 1
        if self._in_main and tag == "nav":
            self._in_main = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if a.get("id"):
            self.ids.add(a["id"] or "")
            self.id_list.append(a["id"] or "")
        self.describedby += (a.get("aria-describedby") or "").split()
        if "data-region" in a:
            self.regions.append(a["data-region"] or "")
        if "data-form-step" in a:
            self.step_fields.append((int(a.get("data-fields") or 0), int(a["data-form-step"] or 0)))
        if tag == "html":
            self.lang = a.get("lang") or ""
        if tag == "h1":
            self.h1 += 1
        if tag == "main":
            self.main = a.get("id") == "main"
        if tag == "a" and self.first_link is None:
            self.first_link = a.get("href")
        if tag == "nav" and a.get("aria-label") == "Main":
            self._in_main = True
        elif self._in_main and tag == "ul":
            self._main_depth += 1
        elif self._in_main and tag == "li" and self._main_depth == 1:
            self.main_items += 1
        if tag == "nav" and a.get("aria-label"):
            self.nav_labelled = True
        if tag == "th" and a.get("scope") == "col":
            self.table_heads += 1
        if tag == "td" and not a.get("data-label") and not a.get("colspan"):
            self.unlabelled_cells += 1
        if tag == "label" and a.get("for"):
            self.label_targets.add(a["for"] or "")
            self._open_label = a["for"] or ""
            self.label_text.setdefault(self._open_label, "")
        if tag in {"input", "select", "textarea"} and a.get("type") not in {"hidden", "submit"}:
            self.controls.append(a)
        if (a.get("tabindex") or "0").lstrip("-").isdigit() and int(a.get("tabindex") or 0) > 0:
            self.problems.append(f"positive tabindex on <{tag}>")
        for handler in ("onclick", "onkeydown", "onmousedown"):
            if handler in a:
                self.problems.append(f"{handler} on <{tag}>: use a real control")
        if a.get("role") == "button" and tag not in {"button", "a"}:
            self.problems.append("div/span acting as a button")


def audit(html: str) -> Audit:
    parser = Audit()
    parser.feed(html)
    return parser


# Empty since the S01 identity follow-up labelled the People action cell (merged 3 November 2026);
# a template outside this package that loses a label fails this test until its owner fixes it.
KNOWN_UNLABELLED_CELLS: frozenset[str] = frozenset()


def check_page(html: str, declared: tuple[str, ...], *, labelled_cells: bool = True) -> None:
    report = audit(html)
    assert report.lang == "en"
    assert report.h1 == 1, "one level-one heading"
    assert report.main, "a main landmark with id=main"
    assert report.first_link == "#main", "the skip link comes first"
    assert tuple(report.regions) == declared, report.regions
    assert len(report.regions) <= 4 and len(set(report.regions)) == len(report.regions)
    for fields, step in report.step_fields:
        assert fields <= 4, f"form step {step} has {fields} fields"
    for control in report.controls:
        ident = control.get("id")
        assert ident and (report.label_text.get(ident, "").strip() or control.get("aria-label")), (
            f"a control needs a label with text: {control}"
        )
    assert not report.problems, report.problems
    # Moved from the retired prototype audit: ids are unique; every aria-describedby has a target.
    assert len(report.id_list) == len(set(report.id_list)), "duplicate ids on the page"
    assert all(ref in report.ids for ref in report.describedby), "aria-describedby points nowhere"
    assert report.main_items <= 4, f"the global bar shows {report.main_items} items; four at most"
    assert "Your cover" not in report.main_text and "Sign out" not in report.main_text, (
        "the account menu, not the bar, holds Your cover and Sign out"
    )
    if labelled_cells:
        assert not report.unlabelled_cells, "every table cell carries data-label (phone layout)"
    # Status is text: nothing relies on colour alone, and no empty links or buttons.
    assert not re.search(r"<a[^>]*>\s*</a>|<button[^>]*>\s*</button>", html)


@pytest.fixture
def world(frozen_clock: Clock, password: str) -> dict[str, object]:
    """An owner who can reach every S01 screen, an item with a pack, a batch and a grant."""
    owner, _ = identity.console_bootstrap(
        "syn-owner", "SYN Owner",
        ["user.manage", "grant.restricted", "catalogue.read", "catalogue.edit", "stock.read",
         "clinic.configure", "data.export"],
        reason="synthetic UI audit", at=frozen_clock.now(),
    )  # fmt: skip
    owner.set_password(password)
    owner.must_change_password = False
    owner.save()
    enrol(owner, frozen_clock.now())
    from clinic.identity.permissions import Authority

    authority = Authority(owner, mfa_verified=True, at=frozen_clock.now())
    item = catalogue.create_item(
        authority, sku="SYN-0001", display_name="SYN Paracetamol", strength_text="500 mg",
        dosage_form="tablet", base_unit="tablet", quantum="1", pack_label="strip",
        units_per_pack="10",
    )  # fmt: skip
    catalogue.create_item(
        authority, sku="SYN-0002", display_name="SYN Paracetamol", strength_text="250 mg",
        dosage_form="tablet", base_unit="tablet", quantum="1",
    )  # fmt: skip
    inventory.register_batch(
        authority, item, lot="SYN-A", expiry_date=None, expiry_precision="unknown"
    )
    nurse = User.objects.create_user("syn-nurse", "SYN Nurse", password)
    grant = identity.grant_capability(
        authority, grantee=nurse, capability="stock.adjust", reason="synthetic"
    )
    client = sign_in_client(owner, password, frozen_clock)
    return {"client": client, "item": item, "nurse": nurse, "grant": grant, "owner": owner}


def s01_pages(item: Item, nurse: User, grant: CapabilityGrant) -> dict[str, str]:
    """The S01 screens by registry key, as the owner's client can open them (also used by the
    browser layout test)."""
    return {
        "stock": "/stock/",
        "item": f"/stock/items/{item.pk}/",
        "item_new_identity": "/stock/items/new/",
        "item_new_units": "/stock/items/new/units/",
        "item_edit_identity": f"/stock/items/{item.pk}/edit/identity/",
        "item_edit_units": f"/stock/items/{item.pk}/edit/units/",
        "item_details": f"/stock/items/{item.pk}/details/",
        "pack_new": f"/stock/items/{item.pk}/packs/new/",
        "batch_new": f"/stock/items/{item.pk}/batches/new/",
        "people": "/people/",
        "access": f"/people/{nurse.pk}/access/",
        "person_new": "/people/new/",
        "person_cover": f"/people/{nurse.pk}/cover/",
        "person_action": f"/people/{nurse.pk}/reset-mfa/",
        "grant_action": f"/people/grants/{grant.pk}/review/",
        "settings": "/settings/",
        "settings_clinic": "/settings/clinic/",
    }


def test_every_s01_screen_stays_within_four_regions_and_four_fields(
    world: dict[str, object], password: str
) -> None:
    client: Client = world["client"]  # type: ignore[assignment]
    item: Item = world["item"]  # type: ignore[assignment]
    nurse: User = world["nurse"]  # type: ignore[assignment]
    grant: CapabilityGrant = world["grant"]  # type: ignore[assignment]
    client.post(
        "/stock/items/new/",
        {"sku": "SYN-NEW", "display_name": "SYN New", "strength_text": "1 mg", "dosage_form": "x"},
    )  # leaves a step-1 draft so step 2 can render
    pages = s01_pages(item, nurse, grant)
    mismatched = {}
    for key, path in pages.items():
        response = client.get(path)
        assert response.status_code == 200, (key, path)
        html = response.content.decode()
        found = tuple(audit(html).regions)
        if found != BY_KEY[key].regions:
            mismatched[key] = found
            continue
        check_page(html, BY_KEY[key].regions, labelled_cells=key not in KNOWN_UNLABELLED_CELLS)
    assert not mismatched, mismatched


def test_the_sign_in_family_and_the_error_page_stay_within_budget(
    world: dict[str, object], password: str, frozen_clock: Clock
) -> None:
    anonymous = Client()
    check_page(anonymous.get("/login/").content.decode(), BY_KEY["sign_in"].regions)
    owner: User = world["owner"]  # type: ignore[assignment]
    half = Client()
    half.post("/login/", {"username": owner.username, "password": password})
    check_page(half.get("/login/mfa/").content.decode(), BY_KEY["mfa_step"].regions)
    check_page(half.get("/login/recovery/").content.decode(), BY_KEY["recovery_step"].regions)
    clerk = User.objects.create_user("syn-clerk", "SYN Clerk", password)
    plain = Client()
    plain.post("/login/", {"username": clerk.username, "password": password})
    forbidden = plain.get("/people/")
    assert forbidden.status_code == 403
    check_page(forbidden.content.decode(), BY_KEY["error"].regions)
    check_page(plain.get("/password/change/").content.decode(), BY_KEY["password_change"].regions)
    started = Client()
    started.post("/login/", {"username": clerk.username, "password": password})
    started.get("/mfa/setup/")
    started.post("/mfa/setup/", {"action": "start"})
    check_page(started.get("/mfa/setup/").content.decode(), BY_KEY["mfa_setup"].regions)


def test_the_region_tag_refuses_a_fifth_region_a_repeat_and_an_unknown_slot() -> None:
    def render(source: str) -> str:
        return Template("{% load ui_tags %}" + source).render(Context({}))

    with pytest.raises(RegionBudgetError):
        render('{% region "R1" "a" %}x{% endregion %}{% region "R1" "b" %}y{% endregion %}')
    with pytest.raises(RegionBudgetError):
        render('{% region "R5" "a" %}x{% endregion %}')
    ok = render(
        '{% region "R1" "a" %}x{% endregion %}{% region "R2" "b" %}y{% endregion %}'
        '{% region "R3" "c" %}z{% endregion %}{% region "R4" "d" %}w{% endregion %}'
    )
    assert ok.count("data-region=") == 4


def test_the_form_step_tag_refuses_a_fifth_field_but_ignores_hidden_inputs_and_buttons() -> None:
    four = "".join(f'<input name="f{i}">' for i in range(4))
    template = (
        '{% load ui_tags %}{% form_step 1 1 "x" %}' + four + "{{ extra|safe }}{% endform_step %}"
    )
    allowed = Template(template).render(
        Context({"extra": '<input type="hidden" name="h"><button>go</button><input type="submit">'})
    )
    assert 'data-fields="4"' in allowed
    with pytest.raises(RegionBudgetError):
        Template(template).render(Context({"extra": "<select name='s'></select>"}))
    with pytest.raises(TemplateSyntaxError):
        Template("{% load ui_tags %}{% region %}")


def test_count_fields_counts_visible_controls_only() -> None:
    html = (
        '<input name=a><input type="hidden" name=b><textarea></textarea><select></select><button>'
    )
    assert count_fields(html) == 3


def _glossary_regions(row_id: str) -> tuple[str, ...]:
    for line in GLOSSARY.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"| {row_id} |"):
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            return tuple(
                slot for slot, cell in zip(("R1", "R2", "R3", "R4"), cells[5:9], strict=True)
                if cell != "—"
            )  # fmt: skip
    raise AssertionError(f"{row_id} not in the glossary")


# Where the built screen uses a region the glossary leaves unused, or the reverse. Each is
# recorded in docs/application/s01-ui-contract.md as a proposed glossary update; a new
# difference fails this test until it is recorded there too.
# Empty since the root applied the S01 proposals (UI-57 R3, UI-65 R4) to the glossary at the
# S01 merge on 3 November 2026.
KNOWN_DEVIATIONS: dict[str, str] = {}


def test_built_screens_match_the_glossary_except_for_the_recorded_deviations() -> None:
    found = {}
    for screen in SCREENS:
        if screen.glossary_id == "PROPOSED":
            continue
        # R4 (exceptions/related) is drawn only when it has something to say, so a screen
        # without a current warning does not count as deviating from a glossary R4 entry.
        planned = tuple(
            slot
            for slot in _glossary_regions(screen.glossary_id)
            if slot != "R4" or "R4" in screen.regions or screen.key == "item_new_identity"
        )
        if screen.key == "item_new_identity":
            planned = tuple(slot for slot in planned if slot != "R4")
        if planned != screen.regions:
            found[screen.key] = (planned, screen.regions)
    assert set(found) == set(KNOWN_DEVIATIONS), found
    for key, (planned, built) in found.items():
        assert len(built) <= 4 and set(planned) <= {"R1", "R2", "R3", "R4"}, key


def test_navigation_is_labelled_and_only_lists_what_the_person_may_open(
    world: dict[str, object], password: str
) -> None:
    owner_page = world["client"].get("/stock/").content.decode()  # type: ignore[attr-defined]
    assert 'nav aria-label="Main"' in owner_page
    assert all(f'href="{p}"' in owner_page for p in ("/stock/", "/people/", "/settings/"))
    assert 'aria-current="page"' in owner_page
    reader = Client()
    reader.post("/login/", {"username": "syn-nurse", "password": password})
    page = reader.get("/password/change/").content.decode()
    assert 'href="/people/"' not in page and 'href="/settings/"' not in page
