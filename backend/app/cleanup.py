"""TTL purge of job artifacts (design Section 5.6). The ARQ cron wrapper lives in `app.worker`.

For each job directory older than JOB_TTL_MINUTES (by `meta.json` `created_at`, else directory mtime):
1. Atomically set Redis status `expired` unless the job is `processing` (`JobsStore.try_expire`).
   Processing jobs are skipped; a missing key (orphan directory) does not create one.
2. Rename the directory into trash/ and remove it (`Storage.trash_and_delete`).
Then remove trash/ leftovers from earlier failed deletes.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.jobs_store import ExpireOutcome, JobsStore, utcnow
from app.storage import Storage

log = logging.getLogger("app.cleanup")

TRASH_MIN_AGE_SECONDS = 10 * 60


@dataclass(slots=True)
class PurgeReport:
    purged: int = 0
    skipped_active: int = 0
    failed: int = 0
    trash_removed: int = 0
    duration_ms: int = 0


async def purge_expired(
    storage: Storage, store: JobsStore, ttl_minutes: int, *, now: datetime | None = None
) -> PurgeReport:
    started = time.monotonic()
    now = now or utcnow()
    cutoff = now - timedelta(minutes=ttl_minutes)
    report = PurgeReport()

    for job_id in storage.iter_job_ids():
        reference = storage.job_reference_time(job_id)
        if reference is None or reference > cutoff:
            continue
        outcome = await store.try_expire(job_id)
        if outcome is ExpireOutcome.ACTIVE:
            report.skipped_active += 1
            log.info("purge skipped a processing job", extra={"job_id": job_id})
            continue
        try:
            await asyncio.to_thread(storage.trash_and_delete, job_id)
        except OSError:
            report.failed += 1
            log.warning("purge could not delete a job directory", exc_info=True, extra={"job_id": job_id})
            continue
        report.purged += 1

    report.trash_removed = await asyncio.to_thread(storage.purge_trash, TRASH_MIN_AGE_SECONDS, now)
    report.duration_ms = int((time.monotonic() - started) * 1000)
    log.info(
        "purge finished: purged=%d skipped_active=%d failed=%d trash_removed=%d",
        report.purged,
        report.skipped_active,
        report.failed,
        report.trash_removed,
        extra={"duration_ms": report.duration_ms},
    )
    return report
