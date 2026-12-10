"""S06's opening post and abandon refuse a draft a trial import created, except inside that
import's own posting, withdraw or abandon (wave board G10-16 and G10-20 (d); D06-30, D06-31,
D10-40).

Before this guard the reviewer could post the preparer's import-created draft through S06's
own service, leaving the import batch unposted and its control-sheet approval bypassed; and its
creator could abandon it there, leaving an approved batch unpostable. The marker is a context
variable that only S10's supplier poster, withdraw and abandon set, so no route or parameter
can claim it. Every name and figure is synthetic (LCU/2).
"""

from __future__ import annotations

import uuid

import pytest

from clinic.finance import supplier_money
from clinic.finance.models import SupplierOpening
from clinic.imports import staging
from clinic.imports.cutoffs import posting_batch
from clinic.imports.models import StagedBatch, StagedRow
from clinic.imports.testing import CUTOFF, ImportWorld, supplier_row
from clinic.operations.testing import lcu
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

CONTROL = {
    "rows": 1,
    "amount_minor": 12000,
    "by_kind": {"payable": 12000},
}


def submitted(w: ImportWorld) -> tuple[StagedBatch, SupplierOpening]:
    batch = w.stage("supplier", [supplier_row("SYN-S1", w.supplier_a.name, "120.00")])
    w.validate(batch)
    w.submit(batch)
    row = StagedRow.objects.get(batch_id=batch.pk, row_number=1)
    assert row.supplier_opening is not None
    return batch, row.supplier_opening


def post_directly(w: ImportWorld, opening: SupplierOpening) -> object:
    opening.refresh_from_db()
    return supplier_money.post_opening(
        w.ctx(w.reviewer), key=uuid.uuid4(), opening_id=opening.pk, version=opening.version
    )


def test_an_import_draft_is_refused_through_s06_and_posts_with_its_batch(
    import_world: ImportWorld,
) -> None:
    w = import_world
    batch, opening = submitted(w)
    with pytest.raises(ClinicError) as refused:
        post_directly(w, opening)
    assert refused.value.code is ErrorCode.FORBIDDEN
    assert "posted with its batch" in refused.value.message
    opening.refresh_from_db()
    assert opening.status == "draft"
    # Another batch's marker is not this batch's: still refused.
    with posting_batch(uuid.uuid4()), pytest.raises(ClinicError):
        post_directly(w, opening)
    # The import's own path, after its control-sheet approval, posts it.
    w.approve(batch, {**CONTROL, "by_supplier": {w.supplier_a.name: 12000}})
    w.post(batch)
    opening.refresh_from_db()
    assert opening.status == "posted"


def test_an_ordinary_s06_draft_posts_as_before(import_world: ImportWorld) -> None:
    """A draft entered in S06 itself (no import row) is untouched by the guard."""
    w = import_world
    opening = supplier_money.start_opening(
        w.authority(w.preparer), supplier=w.supplier_b, kind="payable", basis="aggregate",
        cutoff_date=CUTOFF, amount=lcu(5000), evidence="SYN statement 2026-11-02",
    )  # fmt: skip
    post_directly(w, opening)
    opening.refresh_from_db()
    assert opening.status == "posted"


# --- abandoning an import's draft (G10-20 (d), D06-31) ------------------------------------------


def abandon_directly(w: ImportWorld, opening: SupplierOpening) -> SupplierOpening:
    opening.refresh_from_db()
    return supplier_money.abandon_opening(
        w.authority(), opening.pk, opening.version, reason="SYN abandon"
    )


def test_an_import_draft_is_not_abandoned_through_s06_and_its_batch_still_posts(
    import_world: ImportWorld,
) -> None:
    """Before the guard its creator (the preparer) could abandon it through S06, which left the
    approved batch unpostable until it was withdrawn and submitted again."""
    w = import_world
    batch, opening = submitted(w)
    assert opening.created_by_id == w.preparer.pk
    with pytest.raises(ClinicError) as refused:
        abandon_directly(w, opening)
    assert refused.value.code is ErrorCode.FORBIDDEN
    assert "belongs to a trial import" in refused.value.message
    assert "withdrawing or abandoning that batch" in refused.value.message
    # Another batch's marker is not this batch's: still refused.
    with posting_batch(uuid.uuid4()), pytest.raises(ClinicError):
        abandon_directly(w, opening)
    opening.refresh_from_db()
    assert opening.status == "draft"
    w.approve(batch, {**CONTROL, "by_supplier": {w.supplier_a.name: 12000}})
    w.post(batch)
    opening.refresh_from_db()
    assert opening.status == "posted"


def test_the_import_withdraw_and_abandon_still_abandon_its_drafts(
    import_world: ImportWorld,
) -> None:
    w = import_world
    batch, opening = submitted(w)
    batch.refresh_from_db()
    staging.withdraw(w.authority(), batch.pk, batch.version)
    opening.refresh_from_db()
    assert opening.status == "abandoned"
    batch.refresh_from_db()
    assert batch.stage == "validated"
    # Submitted again: a new draft, which the batch's own abandon then abandons.
    w.submit(batch)
    renewed = StagedRow.objects.get(batch_id=batch.pk, row_number=1).supplier_opening
    assert renewed is not None and renewed.pk != opening.pk
    batch.refresh_from_db()
    staging.abandon(w.authority(), batch.pk, batch.version, reason="SYN not needed")
    renewed.refresh_from_db()
    assert renewed.status == "abandoned"


def test_an_ordinary_s06_draft_is_still_abandoned_by_its_creator_only(
    import_world: ImportWorld,
) -> None:
    w = import_world
    opening = supplier_money.start_opening(
        w.authority(w.preparer), supplier=w.supplier_b, kind="payable", basis="aggregate",
        cutoff_date=CUTOFF, amount=lcu(5000), evidence="SYN statement 2026-11-02",
    )  # fmt: skip
    with pytest.raises(ClinicError) as refused:
        supplier_money.abandon_opening(
            w.authority(w.reviewer), opening.pk, opening.version, reason="SYN abandon"
        )
    assert "Only the person who entered" in refused.value.message
    abandon_directly(w, opening)
    opening.refresh_from_db()
    assert opening.status == "abandoned"


def test_a_fault_while_withdrawing_rolls_every_draft_back_and_the_withdraw_then_runs(
    import_world: ImportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The withdraw abandons its drafts one by one inside one transaction: a fault at the second
    leaves the batch submitted and both drafts as they were; withdrawing again then works."""
    w = import_world
    batch = w.stage(
        "supplier",
        [
            supplier_row("SYN-S1", w.supplier_a.name, "120.00"),
            supplier_row("SYN-S2", w.supplier_b.name, "30.00"),
        ],
    )
    w.validate(batch)
    w.submit(batch)
    originals = [
        row.supplier_opening
        for row in StagedRow.objects.filter(batch_id=batch.pk).order_by("row_number")
    ]
    assert all(o is not None for o in originals)
    real = supplier_money.abandon_opening
    calls: list[object] = []

    def second_fails(*args: object, **kwargs: object) -> SupplierOpening:
        calls.append(args[1])
        if len(calls) == 2:
            raise RuntimeError("SYN fault at the second draft")
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(supplier_money, "abandon_opening", second_fails)
    batch.refresh_from_db()
    with pytest.raises(RuntimeError):
        staging.withdraw(w.authority(), batch.pk, batch.version)
    for opening in originals:
        assert opening is not None
        opening.refresh_from_db()
        assert opening.status == "draft"
    batch.refresh_from_db()
    assert batch.stage == "submitted"
    monkeypatch.setattr(supplier_money, "abandon_opening", real)
    staging.withdraw(w.authority(), batch.pk, batch.version)
    for opening in originals:
        assert opening is not None
        opening.refresh_from_db()
        assert opening.status == "abandoned"
