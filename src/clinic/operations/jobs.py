"""Leased background jobs in PostgreSQL: one worker, bounded retries, no lost or doubled run.

- ``enqueue`` writes a job row, normally inside the command that needs it (it commits or rolls
  back with the command; data model, posting step 8).
- ``claim`` takes the oldest due job with ``FOR UPDATE SKIP LOCKED``, so two workers never
  claim the same row; a running job whose lease has expired (a crashed worker) is due again.
  Each claim raises ``attempts`` and issues a new ``lease_token``.
- ``complete`` and ``fail`` succeed only for the holder of the current token (a fencing
  token): a worker that lost its lease cannot overwrite the new holder's outcome.
- A failure is retried after a back-off until ``max_attempts``, then the job is dead and stays
  listed for a person; nothing is silently dropped.

Handlers are an explicit mapping from job kind to function (no signals or event bus). A
handler must be safe to run again after a crash: it either finishes within its own
transaction or checks what is already done.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any, Final

from django.db import transaction
from django.db.models import Q

from clinic.identity.models import User
from clinic.operations.models import Job
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode

DEFAULT_LEASE: Final = timedelta(minutes=5)
BACKOFF: Final = timedelta(minutes=1)

Handler = Callable[[Job], Mapping[str, Any]]


def enqueue(
    kind: str,
    payload: Mapping[str, Any] | None = None,
    *,
    at: datetime | None = None,
    run_after: datetime | None = None,
    created_by: User | None = None,
    restricted: bool = False,
    max_attempts: int = 3,
) -> Job:
    moment = at or clock.now()
    return Job.objects.create(
        kind=kind,
        payload=dict(payload or {}),
        run_after=run_after or moment,
        created_at=moment,
        created_by=created_by,
        restricted=restricted,
        max_attempts=max_attempts,
    )


def claim(
    worker: str, *, at: datetime | None = None, lease: timedelta = DEFAULT_LEASE
) -> Job | None:
    """Claim one due job for ``worker`` (committed before returning), or ``None``.

    A job whose worker crashed during its last permitted attempt is marked dead on the way, and
    the search goes on to the next due job (review R10).
    """
    moment = at or clock.now()
    with transaction.atomic():
        while True:
            due = (
                Job.objects.select_for_update(skip_locked=True)
                .filter(
                    Q(status="queued", run_after__lte=moment)
                    | Q(status="running", lease_expires_at__lte=moment)
                )
                .order_by("run_after", "created_at", "id")
                .first()
            )
            if due is None:
                return None
            if due.attempts < due.max_attempts:
                break
            due.status = "dead"
            due.lease_token = None
            due.lease_expires_at = None
            due.finished_at = moment
            due.last_error = due.last_error or "Lease expired on the last attempt."
            due.save()
        due.status = "running"
        due.attempts += 1
        due.lease_owner = worker[:64]
        due.lease_token = uuid.uuid4()
        due.lease_expires_at = moment + lease
        due.save()
    return due


def _held(job: Job) -> Job:
    current = Job.objects.select_for_update().get(pk=job.pk)
    if current.status != "running" or current.lease_token != job.lease_token:
        raise ClinicError(
            ErrorCode.VERSION_CONFLICT,
            "This job's lease was taken over; its outcome belongs to the new holder.",
        )
    return current


def complete(job: Job, result: Mapping[str, Any], *, at: datetime | None = None) -> Job:
    with transaction.atomic():
        current = _held(job)
        current.status = "done"
        current.result = dict(result)
        current.finished_at = at or clock.now()
        current.lease_token = None
        current.lease_expires_at = None
        current.save()
    return current


def fail(job: Job, error: str, *, at: datetime | None = None) -> Job:
    moment = at or clock.now()
    with transaction.atomic():
        current = _held(job)
        current.last_error = " ".join(error.split())[:300]
        current.lease_token = None
        current.lease_expires_at = None
        if current.attempts >= current.max_attempts:
            current.status = "dead"
            current.finished_at = moment
        else:
            current.status = "queued"
            current.run_after = moment + BACKOFF * current.attempts
        current.save()
    return current


def run_one(
    worker: str, handlers: Mapping[str, Handler], *, at: datetime | None = None
) -> Job | None:
    """Claim and run one due job; returns the job as finished, or ``None`` if none was due."""
    job = claim(worker, at=at)
    if job is None:
        return None
    handler = handlers.get(job.kind)
    if handler is None:
        return _fail_if_held(job, f"No handler for job kind {job.kind}.", at)
    try:
        # The handler's writes and the completion commit together: if the lease was lost
        # meanwhile, both roll back and the new holder's run counts.
        with transaction.atomic():
            result = handler(job)
            return complete(job, result, at=at)
    except ClinicError as error:
        if error.code is ErrorCode.VERSION_CONFLICT and not _still_held(job):
            return None
        return _fail_if_held(job, f"{error.code.value}: {error.message}", at)
    except Exception as error:
        return _fail_if_held(job, type(error).__name__, at)


def _fail_if_held(job: Job, error: str, at: datetime | None) -> Job | None:
    """Record the failure, unless the lease was lost meanwhile (then the new holder decides)."""
    try:
        return fail(job, error, at=at)
    except ClinicError as conflict:
        if conflict.code is ErrorCode.VERSION_CONFLICT:
            return None
        raise


def _still_held(job: Job) -> bool:
    return Job.objects.filter(pk=job.pk, status="running", lease_token=job.lease_token).exists()
