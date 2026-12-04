import logging
import os
import signal
import sqlite3
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import BoundedSemaphore, Event
from time import monotonic

import psycopg
from dotenv import load_dotenv
from psycopg.types.json import Jsonb

from app.ai.client import review_client
from app.ai.digest import DIGEST_JOB_TYPE, handle_digest_note_job
from app.ai.grading import Grader
from app.ai.jobs import handle_appeal_job, handle_grade_job
from app.imports.service import (
    IMPORT_JOB_TYPE, IMPORT_LEASE_SECONDS, discard_old_upload_directories, expire_uploads, handle_import_job, storage_path,
)
from app.operations import purge_expired
from app.privacy import ledger_path, reapply_deletions, trim_ledger
from app.queue import Job, claim_job
from app.rubrics.generation import handle_index_job, handle_rubric_job
from app.rubrics.retry import REGENERATE_JOB_TYPE, handle_regenerate_job
from app.rubrics.service import INDEX_JOB_TYPE, RUBRIC_JOB_TYPE
from app.schedule import SCHEDULE_TYPES, handle_schedule_job, schedule_courses
from app.settings import settings
from app.telegram.api import BotAPI
from app.telegram.dispatch import INBOUND_TYPES, TELEGRAM_LANES, claim_telegram_job
from app.telegram.jobs import handle_reply_job, handle_update_job
from app.telegram.membership import reconcile_memberships
from app.telegram.rate_limit import GLOBAL_INTERVAL


logger = logging.getLogger(__name__)
RECONNECT_ERRORS = (psycopg.OperationalError, psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn)
MODEL_CONCURRENCY = settings.worker.model_concurrency
PREPARATION_TYPES = (IMPORT_JOB_TYPE, INDEX_JOB_TYPE, RUBRIC_JOB_TYPE, REGENERATE_JOB_TYPE)
# The first membership check waits until queued work after a restart is done.
MEMBERSHIP_FIRST_CHECK_SECONDS = 300
MEMBERSHIP_RETRY_SECONDS = 3600


def open_connection(database_url: str):
    return psycopg.connect(database_url, autocommit=True, connect_timeout=5)


def process_grade(database_url: str, job: Job, grader: Grader, slots: BoundedSemaphore) -> None:
    with slots, open_connection(database_url) as connection:
        handler = handle_appeal_job if job.type == "appeal" else handle_grade_job
        handler(connection, job.id, job.lease_until, grader)


def process_telegram(database_url: str, job: Job, bot: BotAPI, stop: Event, types: tuple[str, ...]) -> None:
    with open_connection(database_url) as connection:
        while True:
            if job.type == "telegram_update":
                handle_update_job(connection, job, bot)
            else:
                handle_reply_job(connection, job, bot, pace=True)
            if stop.is_set():
                return
            job = claim_telegram_job(connection, types)
            if job is None:
                # A burst of sends can briefly use up the next shared slot.
                if types == INBOUND_TYPES or stop.wait(GLOBAL_INTERVAL.total_seconds()):
                    return
                job = claim_telegram_job(connection, types)
                if job is None:
                    return


def process_preparation(database_url: str, job: Job, storage: Path, grader: Grader | None, slots: BoundedSemaphore) -> None:
    with open_connection(database_url) as connection:
        if job.type == DIGEST_JOB_TYPE:
            with slots:
                handle_digest_note_job(connection, job, grader.primary if grader else None)
            return
        if job.type == INDEX_JOB_TYPE:
            handle_index_job(connection, job)
            return
        suggest, model = None, None
        if grader is not None:
            model = grader.primary.model

            def complete(messages):
                with slots:
                    if job.type in (RUBRIC_JOB_TYPE, REGENERATE_JOB_TYPE):
                        return grader.primary.complete(messages, temperature=settings.model.rubric_temperature,
                                                       max_tokens=settings.model.rubric_max_tokens)
                    return grader.primary.complete(messages, max_tokens=settings.model.import_max_tokens)

            suggest = complete
        if job.type == RUBRIC_JOB_TYPE:
            handle_rubric_job(connection, job, suggest=suggest, model=model)
        elif job.type == REGENERATE_JOB_TYPE:
            handle_regenerate_job(connection, job, suggest=suggest, model=model)
        else:
            handle_import_job(connection, job, storage, suggest=suggest, model=model)


def process_membership_check(database_url: str, bot: BotAPI, stop: Event) -> dict[str, int]:
    # Without administrator rights the bot gets no chat_member updates, so a member who leaves keeps access.
    with open_connection(database_url) as connection:
        summary = reconcile_memberships(connection, bot, stop=stop)
    logger.info("Membership check checked=%d removed=%d unverified=%d unreachable=%d",
                summary["checked"], summary["removed"], summary["unverified"], summary["unreachable"])
    return summary


def check_task(future: Future, name: str) -> None:
    if error := future.exception():
        logger.error("%s handler failed (%s). Lease will expire.", name, type(error).__name__)


def run_step(name: str, step, *args, **kwargs) -> bool:
    """Run one main-loop step. Connection and migration errors still reach the reconnect handler."""
    try:
        step(*args, **kwargs)
    except RECONNECT_ERRORS:
        raise
    except Exception as error:
        # A data problem in one step must not stop grading and delivery for every group.
        logger.error("%s failed (%s)", name, type(error).__name__)
        return False
    return True


def maintain(connection, uploads: Path) -> None:
    # Live retention does not depend on the ledger, which matters only when a backup is restored.
    # A damaged ledger must not stop answer scrubbing and course removal. Restoration still requires it.
    try:
        erased = reapply_deletions(connection, ledger_path())
    except (sqlite3.Error, OSError, ValueError) as error:
        logger.error("Deletion ledger unavailable (%s). Retention continues.", type(error).__name__)
        erased = None
    summary = purge_expired(connection, uploads)
    if erased is not None:
        trim_ledger(ledger_path())
    logger.info("Maintenance erased=%s scrubbed_answers=%d removed_courses=%d", erased,
                summary["scrubbed_answers"], summary["removed_courses"])


def fail_schedule_job(connection, job: Job) -> None:
    # Without this, the expired lease would replay the same failure every 30 seconds.
    connection.execute("""
        UPDATE jobs SET state = 'failed', lease_until = NULL, result = %s
        WHERE id = %s AND state = 'running' AND lease_until = %s
    """, (Jsonb({"error": "SCHEDULE_JOB_FAILED"}), job.id, job.lease_until))


def run(
    database_url: str, grader: Grader | None, stop: Event, bot: BotAPI | None = None, *, reviewer: Grader | None = None,
) -> None:
    if reviewer is None and grader is not None:
        reviewer = Grader(grader.primary, grader.fallback)
    graders = {kind: model for kind, model in (("grade", grader), ("appeal", reviewer)) if model is not None}
    pending = set()
    telegram_pending: dict[tuple[str, ...], Future] = {}
    import_pending = None
    membership_pending = None
    uploads = storage_path()
    cleanup_at = 0.0
    maintenance_at = 0.0
    schedule_at = 0.0
    membership_at = monotonic() + MEMBERSHIP_FIRST_CHECK_SECONDS
    slots = BoundedSemaphore(MODEL_CONCURRENCY)
    with (ThreadPoolExecutor(max_workers=MODEL_CONCURRENCY) as pool,
          ThreadPoolExecutor(max_workers=1) as import_pool,
          ThreadPoolExecutor(max_workers=1) as membership_pool,
          ThreadPoolExecutor(max_workers=len(TELEGRAM_LANES)) as telegram_pool):
        while not stop.is_set():
            try:
                with open_connection(database_url) as connection:
                    while not stop.is_set():
                        for future in list(pending):
                            if future.done():
                                pending.remove(future)
                                check_task(future, "Grade")
                        for lane, future in list(telegram_pending.items()):
                            if future.done():
                                del telegram_pending[lane]
                                check_task(future, "Telegram")
                        if import_pending is not None and import_pending.done():
                            check_task(import_pending, "Preparation")
                            import_pending = None
                        if membership_pending is not None and membership_pending.done():
                            if membership_pending.exception() is not None:
                                # A database or Telegram outage should not postpone the check for a whole day.
                                membership_at = min(membership_at, monotonic() + 600)
                            elif membership_pending.result()["unverified"]:
                                # Telegram did not confirm some members, for example after a timeout or a 429.
                                # Groups the bot was removed from are not retried: the answer would not change.
                                membership_at = min(membership_at, monotonic() + MEMBERSHIP_RETRY_SECONDS)
                            check_task(membership_pending, "Membership check")
                            membership_pending = None

                        now = monotonic()
                        if now >= schedule_at:
                            run_step("Scheduling", schedule_courses, connection, datetime.now(timezone.utc))
                            schedule_at = now + settings.worker.schedule_interval_seconds
                        if now >= maintenance_at:
                            maintained = run_step("Maintenance", maintain, connection, uploads)
                            maintenance_at = now + (settings.worker.maintenance_interval_seconds if maintained else 60)
                        if monotonic() >= cleanup_at:
                            run_step("Upload cleanup", expire_uploads, connection, uploads)
                            cleanup_at = monotonic() + settings.worker.cleanup_interval_seconds
                        # Keep timetable jobs responsive while model calls run in the pool.
                        for _ in range(20):
                            job = claim_job(connection, SCHEDULE_TYPES, 30)
                            if job is None:
                                break
                            if not run_step("Schedule job", handle_schedule_job, connection, job,
                                            datetime.now(timezone.utc), digest_model=grader is not None):
                                fail_schedule_job(connection, job)

                        if graders:
                            while len(pending) < MODEL_CONCURRENCY:
                                job = claim_job(connection, tuple(graders), 90)
                                if job is None:
                                    break
                                pending.add(pool.submit(process_grade, database_url, job, graders[job.type], slots))
                        if import_pending is None and (not pending or not settings.worker.prioritize_grading):
                            job = (claim_job(connection, (DIGEST_JOB_TYPE,), 30)
                                   or claim_job(connection, PREPARATION_TYPES, IMPORT_LEASE_SECONDS))
                            if job is not None:
                                import_pending = import_pool.submit(
                                    process_preparation, database_url, job, uploads, grader, slots,
                                )
                        if bot is not None and membership_pending is None and monotonic() >= membership_at:
                            membership_pending = membership_pool.submit(process_membership_check, database_url, bot, stop)
                            membership_at = monotonic() + settings.worker.membership_interval_seconds
                        if bot is not None:
                            for lane in TELEGRAM_LANES:
                                if lane in telegram_pending:
                                    continue
                                job = claim_telegram_job(connection, lane)
                                if job is not None:
                                    telegram_pending[lane] = telegram_pool.submit(
                                        process_telegram, database_url, job, bot, stop, lane,
                                    )
                        stop.wait(settings.worker.active_poll_seconds if telegram_pending or pending
                                  else settings.worker.idle_poll_seconds)
            except RECONNECT_ERRORS as exc:
                logger.warning("Database or worker migration unavailable (%s)", type(exc).__name__)
                if monotonic() >= cleanup_at:
                    discard_old_upload_directories(uploads)
                    cleanup_at = monotonic() + settings.worker.cleanup_interval_seconds
                stop.wait(settings.worker.reconnect_interval_seconds)


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise SystemExit("Set DATABASE_URL")
    grader = reviewer = None
    if os.getenv("MODEL_PRIMARY_URL") or os.getenv("MODEL_PRIMARY_ID"):
        try:
            grader = Grader.from_env()
            if review := review_client(grader.primary):
                reviewer = Grader(review, grader.fallback)
            else:
                logger.warning("MODEL_REVIEW_URL and MODEL_REVIEW_ID are unset. "
                               "Appeals repeat the primary grading request.")
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
    else:
        logger.info("Model is unconfigured. Imports use rules and rubric drafts can be filled manually.")

    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    run(database_url, grader, stop, BotAPI(token) if token else None, reviewer=reviewer)


if __name__ == "__main__":
    main()
