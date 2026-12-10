"""S10 two-connection races with real commits (T13), on the S02 harness.

1. Two reviewers approve one submitted batch at once: the batch row lock queues the second,
   which then finds the batch approved (VERSION_CONFLICT); one approval document exists. Without
   that lock the draft version check still refuses the second (lock-removal record).
2. A post races the post of another batch that repeats the same source row and opens the same
   medicine (a re-import): the second queues behind the first on the medicine's locks (S10's
   scope and holding locks; S01's item lock and S05's count-start locks queue it too), then
   finds that the medicine already has stock and refuses whole; one opening, one identity. The
   refusal comes from the first-record re-check, not from the source-identity unique
   constraint: no race here reaches that constraint, for stock or any other target (G10-18).
3. Two cutover declarations of one group: one cutover document.

Each race reads, while the second call waits, which row it is queued for from a third
connection (the S03 root-gate pattern, G03-02). The lock-removal experiments that made races 1
and 2 fail are recorded in docs/tasks/s10-import/evidence/. Timing (``second_was_blocked``) is
evidence from this machine only; the outcomes asserted afterwards do not depend on it.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from clinic.identity.testing import Clock
from clinic.imports import cutover
from clinic.imports.models import Cutover, SourceIdentity, StagedBatch, StockOpening
from clinic.imports.testing import CUTOFF, ImportWorld, build_import_world, stock_row
from clinic.inventory.models import StockMovement
from clinic.operations.models import PostedDocument
from clinic.operations.testing import race_and_see
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial


@pytest.fixture
def committed_imports(committed_db: None, frozen_clock: Clock) -> ImportWorld:
    return build_import_world(frozen_clock.now())


def _code(error: BaseException | None) -> ErrorCode | None:
    return error.code if isinstance(error, ClinicError) else None


def _submitted(w: ImportWorld, rows: list[dict[str, str]]) -> StagedBatch:
    batch = w.stage("stock", rows)
    w.validate(batch)
    return w.submit(batch)


def _tables(seen: Any) -> list[tuple[str | None, str | None]]:
    return [(w.table, w.mode) for w in seen.waits]


def test_two_approvals_of_one_batch(committed_imports: ImportWorld) -> None:
    w = committed_imports
    batch = _submitted(w, [stock_row("SYN-R1", "20", code=w.tablets.sku)])
    control = {"rows": 1, "unknown_cost_rows": 1, "quantities": {w.tablets.sku: "20"}}
    version = batch.version

    def approve(user: Any) -> Any:
        from clinic.imports import openings

        return lambda: openings.approve(
            w.ctx(user), key=uuid.uuid4(), batch_id=batch.pk, version=version, control=control
        )

    seen = race_and_see(approve(w.reviewer), approve(w.second_reviewer))
    assert seen.race.first.error is None
    assert _code(seen.race.second.error) is ErrorCode.VERSION_CONFLICT
    if seen.race.second_was_blocked:
        # Queued on the batch's row (lock_draft's SELECT ... FOR UPDATE of the batch).
        assert _tables(seen) == [("clinic_imports_stagedbatch", "AccessExclusiveLock")], seen.waits
    batch.refresh_from_db()
    assert (batch.stage, batch.approved_by_id) == ("approved", w.reviewer.pk)
    assert PostedDocument.objects.filter(doc_type="imports.approval.stock").count() == 1


def test_a_post_racing_a_reimport_of_the_same_row(committed_imports: ImportWorld) -> None:
    w = committed_imports
    rows = [stock_row("SYN-R1", "20", code=w.tablets.sku)]
    first = _submitted(w, rows)
    # The re-import: another file with the same source row, staged before the first posts.
    second = _submitted(w, [stock_row("SYN-R1", "20", code=w.tablets.sku, counted="SYN Other")])
    control = {"rows": 1, "unknown_cost_rows": 1, "quantities": {w.tablets.sku: "20"}}
    for batch in (first, second):
        w.approve(batch, control)
        batch.refresh_from_db()

    def post(batch: StagedBatch, user: Any) -> Any:
        return lambda: w.post(batch, user=user)

    seen = race_and_see(post(first, w.reviewer), post(second, w.second_reviewer))
    assert seen.race.first.error is None
    assert _code(seen.race.second.error) is ErrorCode.INVALID_VALUE, seen.race.second.error
    if seen.race.second_was_blocked:
        assert seen.waits, "the second post waited on a lock"
    assert StockOpening.objects.filter(item=w.tablets).count() == 1
    assert StockMovement.objects.filter(item=w.tablets).count() == 1
    assert SourceIdentity.objects.filter(source_id="SYN-R1").count() == 1
    second.refresh_from_db()
    assert second.status == "draft"


def test_two_cutover_declarations_of_one_group(committed_imports: ImportWorld) -> None:
    w = committed_imports
    w.run(
        "stock",
        [stock_row("SYN-R1", "20", code=w.tablets.sku)],
        {"rows": 1, "unknown_cost_rows": 1, "quantities": {w.tablets.sku: "20"}},
    )

    def declare(user: Any) -> Any:
        return lambda: cutover.declare_cutover(
            w.ctx(user),
            key=uuid.uuid4(),
            group="stock",
            cutover_date=CUTOFF,
            superseded_sources="SYN stock register",
        )

    seen = race_and_see(declare(w.reviewer), declare(w.second_reviewer))
    assert seen.race.first.error is None
    assert seen.race.second.error is not None
    assert Cutover.objects.filter(group="stock").count() == 1
    assert PostedDocument.objects.filter(doc_type="imports.cutover.stock").count() == 1
