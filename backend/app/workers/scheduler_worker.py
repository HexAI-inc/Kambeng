"""Consolidated background scheduler worker.

Runs as a dedicated process (see docker-compose `worker` service). All
scheduled jobs live here — the API process must NOT schedule jobs, otherwise
every API replica would run them too (which is how recurring charges ended up
double-processed).

Architecture:
  - APScheduler cron triggers only *enqueue* job ids onto an asyncio.Queue.
  - A pool of consumer tasks pulls from the queue and executes jobs with
    per-job timeout, retries, and backoff.
  - A job with `alert_after_seconds` that has not finished for that long is
    reported to the admins by email.
  - A job already queued or running is not enqueued again (dedup), so a slow
    run can never stack duplicate executions.
"""

import asyncio
import importlib
import logging
import pkgutil
import signal
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

logger = logging.getLogger(__name__)

QUEUE_MAXSIZE = 100
CONSUMER_COUNT = 3  # jobs that overlap run concurrently instead of blocking
ALERT_REPEAT_SECONDS = 6 * 3600


def _load_all_models() -> None:
    """Import every model module so SQLAlchemy can resolve string-named
    relationships (e.g. Campaign -> "RecurringDonation") in this standalone
    process, where the API routes that normally import them never load."""
    import app.models

    for module in pkgutil.iter_modules(app.models.__path__):
        importlib.import_module(f"app.models.{module.name}")


@dataclass
class Job:
    id: str
    name: str
    func: Callable[[], Awaitable[None]]
    trigger: CronTrigger
    timeout_seconds: int = 1800
    max_attempts: int = 3
    retry_backoff_seconds: int = 60
    misfire_grace_time: int = 3600
    # Email the admins when the job has not finished for this long.
    alert_after_seconds: int | None = None


def build_job_registry() -> list[Job]:
    # Imported here, after _load_all_models(), so mapper configuration succeeds.
    from app.services.campaign_audit import run_daily_campaign_audit
    from app.services.fee_changes import send_fee_notices
    from app.services.kyc_reminder_service import send_pending_kyc_reminders
    from app.services.marketing_service import process_marketing_sequences
    from app.services.pending_donations import check_pending_donations
    from app.services.payout_service import settle_unanswered_payouts
    from app.services.recurring_charge_service import process_recurring_charges
    from app.services.spending import send_receipt_reminders

    return [
        Job(
            id="process_recurring_charges",
            name="Process Recurring Donations",
            func=process_recurring_charges,
            trigger=CronTrigger(hour=2, minute=0, timezone="UTC"),
        ),
        Job(
            id="process_marketing_sequences",
            name="Send Marketing Nurture Sequence Emails",
            func=process_marketing_sequences,
            trigger=CronTrigger(hour=10, minute=0, timezone="UTC"),
        ),
        Job(
            id="send_pending_kyc_reminders",
            name="Send Pending KYC Reminders",
            func=send_pending_kyc_reminders,
            trigger=CronTrigger(hour=8, minute=0, timezone="UTC"),
        ),
        Job(
            id="run_daily_campaign_audit",
            name="Audit Campaign Totals And Alert Admins",
            func=run_daily_campaign_audit,
            trigger=CronTrigger(hour=6, minute=0, timezone="UTC"),
        ),
        Job(
            id="send_receipt_reminders",
            name="Nudge Organizers To Post Spending Receipts",
            func=send_receipt_reminders,
            trigger=CronTrigger(hour=9, minute=0, timezone="UTC"),
        ),
        Job(
            id="check_pending_donations",
            name="Find Paid Donations That Are Still Open",
            func=check_pending_donations,
            trigger=CronTrigger(minute="*/5", timezone="UTC"),
            timeout_seconds=240,
            max_attempts=1,  # the next run is five minutes away
            alert_after_seconds=14 * 60,  # three runs missed
        ),
        Job(
            id="send_fee_notices",
            name="Email Users About Fee Changes",
            func=send_fee_notices,
            trigger=CronTrigger(minute="*/5", timezone="UTC"),
        ),
        Job(
            id="settle_unanswered_payouts",
            name="Check Payouts The Gateway Never Answered",
            func=settle_unanswered_payouts,
            trigger=CronTrigger(minute="*/10", timezone="UTC"),
        ),
    ]


async def alert_job_late(job: Job, minutes: int) -> None:
    """Email the admins that a job has not finished for a while."""
    from sqlalchemy import select

    from app.db.database import AsyncSessionLocal
    from app.models.user import User
    from app.services.email_service import send_email

    logger.error("Job is late", extra={"action": "job_late", "job_id": job.id, "minutes": minutes})
    async with AsyncSessionLocal() as db:
        admins = (
            await db.execute(select(User.email).where(User.role == "ADMIN", User.is_active.is_(True), User.email.isnot(None)))
        ).scalars().all()
    body = (
        f"<p>The job \"{job.name}\" has not finished for {minutes} minutes. It normally finishes every few minutes.</p>"
        f"<p>Check the worker's log and whether the payment gateway answers. "
        f"This message repeats every {ALERT_REPEAT_SECONDS // 3600} hours until the job finishes again.</p>"
    )
    for email in admins:
        await asyncio.to_thread(send_email, email, f"Kambeng: \"{job.name}\" is not finishing", body)


@dataclass
class JobRunner:
    jobs: dict[str, Job]
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=QUEUE_MAXSIZE))
    _in_flight: set = field(default_factory=set)  # job ids queued or running
    _started: float = field(default_factory=time.monotonic)
    _finished: dict = field(default_factory=dict)  # job id -> when it last finished
    _alerted: dict = field(default_factory=dict)  # job id -> when admins were last told
    _alerts: set = field(default_factory=set)  # running alert tasks

    def _alert_if_late(self, job: Job) -> None:
        """Looks at the clock on every tick, so it also notices a job that hangs
        or never gets its turn."""
        if job.alert_after_seconds is None:
            return
        now = time.monotonic()
        late = now - self._finished.get(job.id, self._started)
        if late < job.alert_after_seconds or now - self._alerted.get(job.id, float("-inf")) < ALERT_REPEAT_SECONDS:
            return
        self._alerted[job.id] = now
        task = asyncio.create_task(alert_job_late(job, round(late / 60)))
        self._alerts.add(task)
        task.add_done_callback(self._alerts.discard)

    async def enqueue(self, job_id: str) -> None:
        """Called by APScheduler at each cron tick. Never blocks the scheduler.
        A coroutine, because APScheduler runs plain functions in another thread
        and neither the queue nor the alert may be touched from there."""
        self._alert_if_late(self.jobs[job_id])
        if job_id in self._in_flight:
            logger.warning(
                "Job already queued or running; skipping duplicate enqueue",
                extra={"action": "job_enqueue_skipped", "job_id": job_id},
            )
            return
        try:
            self.queue.put_nowait(job_id)
            self._in_flight.add(job_id)
            logger.info("Job enqueued", extra={"action": "job_enqueued", "job_id": job_id})
        except asyncio.QueueFull:
            logger.error("Job queue full; dropping job", extra={"action": "job_queue_full", "job_id": job_id})

    async def consume(self, consumer_id: int) -> None:
        while True:
            job_id = await self.queue.get()
            job = self.jobs[job_id]
            try:
                await self._run_with_retries(job, consumer_id)
            finally:
                self._in_flight.discard(job_id)
                self.queue.task_done()

    async def _run_with_retries(self, job: Job, consumer_id: int) -> None:
        for attempt in range(1, job.max_attempts + 1):
            try:
                async with asyncio.timeout(job.timeout_seconds):
                    await job.func()
                self._finished[job.id] = time.monotonic()
                self._alerted.pop(job.id, None)
                logger.info(
                    "Job completed",
                    extra={"action": "job_completed", "job_id": job.id, "attempt": attempt, "consumer": consumer_id},
                )
                return
            except asyncio.CancelledError:
                raise  # shutting down; don't swallow
            except Exception:
                logger.exception(
                    "Job attempt failed",
                    extra={"action": "job_attempt_failed", "job_id": job.id, "attempt": attempt},
                )
                if attempt < job.max_attempts:
                    await asyncio.sleep(job.retry_backoff_seconds * attempt)
        logger.error(
            "Job failed after all attempts",
            extra={"action": "job_failed", "job_id": job.id, "attempts": job.max_attempts},
        )


async def run_scheduler_worker() -> None:
    _load_all_models()

    registry = build_job_registry()
    runner = JobRunner(jobs={job.id: job for job in registry})

    scheduler = AsyncIOScheduler(timezone="UTC")
    for job in registry:
        scheduler.add_job(
            runner.enqueue,
            job.trigger,
            args=[job.id],
            id=job.id,
            name=job.name,
            replace_existing=True,
            misfire_grace_time=job.misfire_grace_time,
        )
    scheduler.start()

    consumers = [asyncio.create_task(runner.consume(i)) for i in range(CONSUMER_COUNT)]
    logger.info(
        "Scheduler worker started",
        extra={"action": "scheduler_worker_startup", "jobs": [job.id for job in registry]},
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)
        for task in consumers:
            task.cancel()
        await asyncio.gather(*consumers, return_exceptions=True)
        logger.info("Scheduler worker shut down", extra={"action": "scheduler_worker_shutdown"})


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(run_scheduler_worker())
