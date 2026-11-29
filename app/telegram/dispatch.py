from psycopg import Connection
from psycopg.rows import dict_row

from app.queue import Job, claim_job
from app.settings import settings
from app.telegram.jobs import TELEGRAM_JOB_TYPES


INBOUND_TYPES = ("telegram_update",)
BROADCAST_TYPES = ("deliver_morning", "deliver_daily_portion", "deliver_digest")
INTERACTIVE_TYPES = tuple(kind for kind in TELEGRAM_JOB_TYPES if kind not in (*INBOUND_TYPES, *BROADCAST_TYPES))
TELEGRAM_LANES = (INBOUND_TYPES, INTERACTIVE_TYPES, BROADCAST_TYPES)
ACK_TYPES = ("deliver_answer_ack", "telegram_callback") if settings.telegram.prioritize_acknowledgements else ()
LEASE_SECONDS = 90


def claim_telegram_job(connection: Connection, types: tuple[str, ...]) -> Job | None:
    if types == INBOUND_TYPES:
        return claim_job(connection, types, LEASE_SECONDS)

    with connection.cursor(row_factory=dict_row) as cursor:
        cooldown = cursor.execute("""
            SELECT next_send_at > statement_timestamp() AS paused FROM telegram_send_limits WHERE chat_id = 0
        """).fetchone()["paused"]
        if cooldown:
            if types == INTERACTIVE_TYPES:
                return claim_job(connection, ("telegram_callback",), LEASE_SECONDS)
            return None

        # Leave the next shared send slot for a claimable acknowledgement.
        if ACK_TYPES and types == BROADCAST_TYPES and cursor.execute("""
            SELECT EXISTS (
                SELECT FROM jobs WHERE type = 'deliver_answer_ack' AND (
                    (state = 'queued' AND run_at <= statement_timestamp())
                    OR (state = 'running' AND lease_until <= statement_timestamp())
                )
            ) AS waiting
        """).fetchone()["waiting"]:
            return None

    return claim_job(connection, types, LEASE_SECONDS, priority=ACK_TYPES if types == INTERACTIVE_TYPES else ())
