"""Job leases (fencing, expiry, bounded retries) and versioned drafts with the import schema."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db import IntegrityError, transaction

from clinic.operations import drafts, jobs
from clinic.operations.models import ImportBatch, ImportRow, Job, PostedDocument
from clinic.operations.testing import Line, StockWorld, post_reference
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

T0 = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)
LEASE = timedelta(minutes=5)


def test_a_claim_leases_the_oldest_due_job_with_a_fresh_token() -> None:
    later = jobs.enqueue("syn.later", at=T0, run_after=T0 + timedelta(hours=1))
    first = jobs.enqueue("syn.first", at=T0)
    claimed = jobs.claim("worker-1", at=T0, lease=LEASE)
    assert claimed is not None and claimed.pk == first.pk
    assert (claimed.status, claimed.attempts, claimed.lease_owner) == ("running", 1, "worker-1")
    assert claimed.lease_expires_at == T0 + LEASE
    assert jobs.claim("worker-2", at=T0, lease=LEASE) is None  # the other is not due yet
    assert Job.objects.get(pk=later.pk).status == "queued"


def test_an_expired_lease_is_taken_over_and_the_old_holder_cannot_finish() -> None:
    jobs.enqueue("syn.work", at=T0)
    old = jobs.claim("worker-1", at=T0, lease=LEASE)
    assert old is not None
    new = jobs.claim("worker-2", at=T0 + LEASE, lease=LEASE)
    assert new is not None and (new.attempts, new.lease_owner) == (2, "worker-2")
    with pytest.raises(ClinicError) as raised:
        jobs.complete(old, {"done": True}, at=T0 + LEASE)
    assert raised.value.code is ErrorCode.VERSION_CONFLICT
    with pytest.raises(ClinicError):
        jobs.fail(old, "late", at=T0 + LEASE)
    done = jobs.complete(new, {"rows": 3}, at=T0 + LEASE)
    assert (done.status, done.result, done.lease_token) == ("done", {"rows": 3}, None)


def test_failures_back_off_then_the_job_is_dead_and_kept() -> None:
    jobs.enqueue("syn.flaky", at=T0, max_attempts=2)
    first = jobs.claim("w", at=T0)
    assert first is not None
    queued = jobs.fail(first, "  boom\n  again ", at=T0)
    assert (queued.status, queued.run_after, queued.last_error) == (
        "queued",
        T0 + timedelta(minutes=1),
        "boom again",
    )
    assert jobs.claim("w", at=T0) is None
    second = jobs.claim("w", at=T0 + timedelta(minutes=1))
    assert second is not None
    dead = jobs.fail(second, "boom", at=T0 + timedelta(minutes=1))
    assert (dead.status, dead.attempts) == ("dead", 2)
    assert jobs.claim("w", at=T0 + timedelta(days=1)) is None


def test_a_lease_that_expires_on_the_last_attempt_marks_the_job_dead() -> None:
    job = jobs.enqueue("syn.crash", at=T0, max_attempts=1)
    assert jobs.claim("w", at=T0, lease=LEASE) is not None
    assert jobs.claim("w", at=T0 + LEASE, lease=LEASE) is None
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("dead", "Lease expired on the last attempt.")


def test_a_claim_that_marks_a_crashed_job_dead_goes_on_to_the_next_due_job() -> None:
    crashed = jobs.enqueue("syn.crash", at=T0, max_attempts=1)
    assert jobs.claim("w", at=T0, lease=LEASE) is not None
    waiting = jobs.enqueue("syn.next", at=T0 + timedelta(minutes=1))
    claimed = jobs.claim("w", at=T0 + LEASE, lease=LEASE)
    assert claimed is not None and claimed.pk == waiting.pk
    crashed.refresh_from_db()
    assert crashed.status == "dead"


def test_a_failure_after_the_lease_was_lost_is_left_to_the_new_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(job: Job) -> dict[str, Any]:
        raise ValueError("SYN failure")

    real_fail = jobs.fail

    def fail_after_takeover(job: Job, error: str, *, at: datetime | None = None) -> Job:
        Job.objects.filter(pk=job.pk).update(lease_token=uuid.uuid4())  # another worker took it
        return real_fail(job, error, at=at)

    monkeypatch.setattr(jobs, "fail", fail_after_takeover)
    job = jobs.enqueue("syn.broken", at=T0)
    assert jobs.run_one("w", {"syn.broken": broken}, at=T0) is None
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("running", "")


def test_run_one_records_success_failure_and_an_unknown_kind() -> None:
    def ok(job: Job) -> dict[str, Any]:
        return {"seen": job.payload["n"]}

    def broken(job: Job) -> dict[str, Any]:
        raise ValueError("SYN detail that is not stored")

    handlers = {"syn.ok": ok, "syn.broken": broken}
    jobs.enqueue("syn.ok", {"n": 7}, at=T0)
    finished = jobs.run_one("w", handlers, at=T0)
    assert finished is not None and (finished.status, finished.result) == ("done", {"seen": 7})
    jobs.enqueue("syn.broken", at=T0)
    failed = jobs.run_one("w", handlers, at=T0)
    assert failed is not None and (failed.status, failed.last_error) == ("queued", "ValueError")
    failed.delete()
    jobs.enqueue("syn.unknown", at=T0)
    unknown = jobs.run_one("w", handlers, at=T0)
    assert unknown is not None and unknown.last_error == "No handler for job kind syn.unknown."
    assert jobs.run_one("w", handlers, at=T0) is None


def _batch(world: StockWorld, digest: str = "a" * 64) -> ImportBatch:
    return ImportBatch.objects.create(
        kind="opening_stock",
        source_name="SYN-opening.csv",
        source_sha256=digest,
        mapping_version="SYN-1",
        created_by=world.poster,
        created_at=T0,
        updated_at=T0,
    )


def test_a_draft_edit_needs_the_version_the_editor_saw(world: StockWorld) -> None:
    batch = _batch(world)
    with transaction.atomic():
        locked = drafts.lock_draft(ImportBatch, batch.pk, expected_version=1)
        locked.source_name = "SYN-opening-v2.csv"
        drafts.save_edit(locked, at=T0, fields=["source_name"])
    with pytest.raises(ClinicError) as stale:
        drafts.lock_draft(ImportBatch, batch.pk, expected_version=1)
    assert stale.value.code is ErrorCode.VERSION_CONFLICT
    with pytest.raises(ClinicError) as missing:
        drafts.lock_draft(ImportBatch, uuid.uuid4(), expected_version=1)
    assert missing.value.code is ErrorCode.FORBIDDEN
    assert ImportBatch.objects.get(pk=batch.pk).version == 2


def test_a_file_is_staged_once_unless_abandoned_and_a_settled_batch_never_changes(
    world: StockWorld,
) -> None:
    batch = _batch(world)
    with pytest.raises(IntegrityError), transaction.atomic():
        _batch(world)
    with pytest.raises(ClinicError, match="reason"):
        drafts.abandon(drafts.lock_draft(ImportBatch, batch.pk, 1), at=T0, reason=" ")
    drafts.abandon(drafts.lock_draft(ImportBatch, batch.pk, 1), at=T0, reason="Wrong file")
    with pytest.raises(ClinicError, match="abandoned"):
        drafts.lock_draft(ImportBatch, batch.pk, 2)
    with pytest.raises(IntegrityError, match="does not change"), transaction.atomic():
        ImportBatch.objects.filter(pk=batch.pk).update(source_name="x")
    again = _batch(world)
    outcome = post_reference(
        world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "1")]
    )
    document = PostedDocument.objects.get(pk=outcome.document_id)
    drafts.mark_posted(drafts.lock_draft(ImportBatch, again.pk, 1), document, at=T0)
    with pytest.raises(ClinicError, match=document.number):
        drafts.lock_draft(ImportBatch, again.pk, 2)


def test_the_rows_of_a_settled_import_are_neither_changed_nor_added(world: StockWorld) -> None:
    """Root gate G02-05: the batch row was frozen, its rows were not."""
    batch = _batch(world)
    row = ImportRow.objects.create(batch=batch, row_number=1, source_key="SYN-1", data={"q": 1})
    row.data = {"q": 2}
    row.save()  # a draft's rows may change
    drafts.abandon(drafts.lock_draft(ImportBatch, batch.pk, 1), at=T0, reason="Wrong file")
    with pytest.raises(IntegrityError, match="do not change"), transaction.atomic():
        ImportRow.objects.filter(pk=row.pk).update(data={"q": 3})
    with pytest.raises(IntegrityError, match="do not change"), transaction.atomic():
        ImportRow.objects.create(batch=batch, row_number=2, source_key="SYN-2")
    with pytest.raises(IntegrityError, match="do not change"), transaction.atomic():
        ImportRow.objects.filter(pk=row.pk).delete()
    assert ImportRow.objects.get(pk=row.pk).data == {"q": 2}
