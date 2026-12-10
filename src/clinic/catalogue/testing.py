"""Shared fixtures (plugin loaded by src/conftest.py): authorities and a synthetic catalogue."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date

import pytest

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item
from clinic.identity import services as identity
from clinic.identity.models import User
from clinic.identity.permissions import Authority


@pytest.fixture
def editor(
    designated: User, make_user: Callable[..., User], authority_for: Callable[..., Authority]
) -> Authority:
    """A stock coordinator (catalogue.read and catalogue.edit among others)."""
    person = make_user("coordinator")
    identity.apply_bundle(
        authority_for(designated), grantee=person, bundle="stock_coordinator", reason="synthetic"
    )
    return authority_for(person)


@pytest.fixture
def configurer(
    designated: User,
    second_admin: User,
    make_user: Callable[..., User],
    authority_for: Callable[..., Authority],
) -> Authority:
    """Someone holding clinic.configure (privileged: reviewed by a second person, MFA on)."""
    person = make_user("configurer")
    grant = identity.grant_capability(
        authority_for(designated), grantee=person, capability="clinic.configure", reason="synthetic"
    )
    identity.review_grant(authority_for(second_admin), grant, approve=True)
    return authority_for(person)


@pytest.fixture
def paracetamol(editor: Authority) -> Item:
    """SYN Paracetamol 500 mg tablet; base unit tablet; 1 strip = 10, 1 box = 100."""
    item = catalogue.create_item(
        editor,
        sku="SYN-0001",
        display_name="SYN Paracetamol",
        strength_text="500 mg",
        dosage_form="tablet",
        base_unit="tablet",
        quantum="1",
        pack_label="strip",
        units_per_pack="10",
        effective_from=date(2026, 1, 1),
    )
    catalogue.add_pack_version(
        editor, item, pack_label="box", units_per_pack="100", effective_from=date(2026, 1, 1)
    )
    return item
