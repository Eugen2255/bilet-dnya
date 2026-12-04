from datetime import datetime

from psycopg import Connection, Cursor
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.operations import mark_delivered, record_error
from app.privacy import digest_ratings_held, lock_account, lock_digest_ratings
from app.queue import Job
from app.telegram.api import BotAPI, TelegramError
from app.telegram.delivery import ready_delivery
from app.telegram.membership import parse_lost_rights, parse_membership_change, record_membership, warn_lost_rights
from app.telegram.migration import migrate_chat, parse_chat_migration
from app.telegram.onboarding import apply_action, parse_command, prepare_action, reply
from app.telegram.rate_limit import block_chat, pause_sends, reachable_chat, reserve_send, restore_chat
from app.telegram.study import handle_study_event, prompt_receipt_pending, show_today, study_event


TELEGRAM_JOB_TYPES = (
    "telegram_update", "telegram_reply", "telegram_callback", "telegram_prompt",
    "deliver_morning", "deliver_daily_portion", "deliver_digest", "deliver_grade", "deliver_grade_delay",
    "deliver_answer_ack",
)
MAX_TRIES = 3
# A request that never reached Telegram is safe to repeat. Retries after 5, 15, 45 and 135 seconds
# outlast a short network outage.
MAX_UNSENT_TRIES = 5
UNSENT_RETRY_SECONDS = 5


def retry_delay(error: TelegramError, tries: int) -> float | None:
    """Seconds before the next attempt of an unsent request, or None when it must not be repeated."""
    if not error.unsent or tries >= MAX_UNSENT_TRIES:
        return None
    return UNSENT_RETRY_SECONDS * 3 ** (tries - 1)


def leased_job(cursor: Cursor, job: Job, *, lock: bool = True) -> dict | None:
    query = """
        SELECT tries, result FROM jobs WHERE id = %s AND state = 'running'
            AND lease_until = %s AND lease_until > clock_timestamp()
    """
    if lock:
        query += " FOR UPDATE"
    return cursor.execute(query, (job.id, job.lease_until)).fetchone()


def finish_job(cursor: Cursor, job: Job, state: str, result: dict, *, clear_payload: bool = False) -> str:
    if "error" in result:
        record_error(cursor, job.id, "telegram", str(result["error"] or "UNAVAILABLE"))
    cursor.execute("""
        UPDATE jobs SET state = %s, lease_until = NULL, result = %s,
            payload = CASE WHEN %s THEN '{}'::jsonb ELSE payload END
        WHERE id = %s
    """, (state, Jsonb(result), clear_payload, job.id))
    return state


def defer_job(
    cursor: Cursor, job: Job, error: TelegramError, *, retry_at: datetime | None = None, delay: float | None = None,
) -> str:
    record_error(cursor, job.id, "telegram", str(error.code or "UNAVAILABLE"))
    cursor.execute("""
        UPDATE jobs SET state = 'queued', lease_until = NULL, result = NULL,
            run_at = COALESCE(%s, clock_timestamp() + make_interval(secs => %s))
        WHERE id = %s
    """, (retry_at, delay or error.retry_after or 5, job.id))
    return "queued"


def handle_update_job(connection: Connection, job: Job, bot: BotAPI) -> str:
    update_id = job.payload.get("updateId") if isinstance(job.payload, dict) else None
    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        current = leased_job(cursor, job, lock=False)
        if current is None:
            return "lease_lost"
        update = cursor.execute("""
            SELECT payload, received_at FROM telegram_updates WHERE update_id = %s AND state = 'received'
        """, (update_id,)).fetchone() if type(update_id) is int else None

    payload = update["payload"] if update else None
    migration = parse_chat_migration(payload)
    command = parse_command(payload) if update and migration is None else None
    event = study_event(payload) if migration is None and command is None and isinstance(payload, dict) else None
    membership = parse_membership_change(payload) if update and migration is None and command is None and event is None else None
    lost_rights = (parse_lost_rights(payload) if update and migration is None and command is None and event is None
                   and membership is None else None)
    action, error = None, None
    try:
        if command is not None:
            action = prepare_action(connection, bot, command)
    except TelegramError as failure:
        error = failure

    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        current = leased_job(cursor, job)
        if current is None:
            return "lease_lost"
        if actor := command or event or membership:
            lock_account(cursor, actor.user_id)
        if update is None or cursor.execute("""
            SELECT 1 FROM telegram_updates WHERE update_id = %s AND state = 'received'
        """, (update_id,)).fetchone() is None:
            return finish_job(cursor, job, "done", {"skipped": "update_unavailable"})
        if event is not None and event.kind == "rating":
            # A digest send holds this lock while it waits for send limit rows. Taking it before the chat's row,
            # as the send does, keeps /rating, the digest and a parallel send to this chat from deadlocking.
            lock_digest_ratings(cursor)
        chat_id = reachable_chat(update["payload"])
        if action is not None and action.kind == "issue_bind":
            chat_id = command.chat_id
        if chat_id:
            restore_chat(cursor, chat_id, update["received_at"])
        if error is not None and (delay := retry_delay(error, current["tries"])) is not None:
            return defer_job(cursor, job, error, delay=delay)
        if error is not None and error.transient and current["tries"] < MAX_TRIES:
            return defer_job(cursor, job, error)
        result = {}
        if migration is not None:
            result = {"chatMigrated": migrate_chat(cursor, *migration)}
        elif action is not None:
            group = apply_action(cursor, update_id, command, action)
            if group is not None:
                show_today(cursor, update_id, command.user_id, command.chat_id, group_id=group)
        elif event is not None and error is None:
            if prompt_receipt_pending(cursor, event, update["received_at"]):
                cursor.execute("""
                    UPDATE jobs SET state = 'queued', lease_until = NULL, tries = tries - 1,
                        run_at = clock_timestamp() + interval '100 milliseconds'
                    WHERE id = %s
                """, (job.id,))
                return "queued"
            handle_study_event(cursor, update_id, event, update["received_at"])
        elif membership is not None:
            record_membership(cursor, membership, update_id)
        elif lost_rights is not None:
            result = {"organizersWarned": warn_lost_rights(cursor, update_id, lost_rights)}
        if error is not None:
            target = command or event
            reply(cursor, update_id, target.chat_id, "Не удалось обработать запрос. Попробуйте снова позже.")
        cursor.execute("""
            UPDATE telegram_updates SET state = %s, payload = NULL WHERE update_id = %s
        """, ("failed" if error is not None else "processed", update_id))
        return finish_job(cursor, job, "failed" if error is not None else "done",
                          {"error": error.code} if error is not None else result)


def handle_reply_job(connection: Connection, job: Job, bot: BotAPI, *, pace: bool = False) -> str:
    if job.type == "deliver_digest":
        # The rating is read from consent before the send. Deletion and /rating off must not commit in between.
        with digest_ratings_held(connection):
            return send_reply(connection, job, bot, pace=pace)
    return send_reply(connection, job, bot, pace=pace)


def send_reply(connection: Connection, job: Job, bot: BotAPI, *, pace: bool) -> str:
    username = ""
    if job.type == "deliver_morning":
        try:
            username = bot.username
        except TelegramError as failure:
            with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
                current = leased_job(cursor, job)
                if current is None:
                    return "lease_lost"
                if current["result"] == {"sending": True}:
                    return finish_job(cursor, job, "delivery_unknown", {}, clear_payload=True)
                if (delay := retry_delay(failure, current["tries"])) is not None:
                    return defer_job(cursor, job, failure, delay=delay)
                if failure.transient and current["tries"] < MAX_TRIES:
                    return defer_job(cursor, job, failure)
                return finish_job(cursor, job, "failed", {"error": failure.code}, clear_payload=True)
    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        current = leased_job(cursor, job)
        if current is None:
            return "lease_lost"
        if current["result"] == {"sending": True}:
            return finish_job(cursor, job, "delivery_unknown", {}, clear_payload=True)
        outbound = ready_delivery(cursor, job, username)
        if outbound is None:
            return finish_job(cursor, job, "done", {"skipped": "delivery_unavailable"}, clear_payload=True)
        chat_id = outbound.payload.get("chat_id") if job.type != "telegram_callback" else None
        if chat_id:
            blocked, retry_at = reserve_send(cursor, chat_id, pace=pace)
            if blocked:
                return finish_job(cursor, job, "done", {"skipped": "chat_unreachable"}, clear_payload=True)
            if retry_at is not None:
                # Waiting for a send slot did not make a Telegram request.
                cursor.execute("""
                    UPDATE jobs SET state = 'queued', lease_until = NULL, run_at = %s, tries = tries - 1
                    WHERE id = %s
                """, (retry_at, job.id))
                return "queued"
        send_started_at = cursor.execute("""
            UPDATE jobs SET result = %s WHERE id = %s RETURNING clock_timestamp() AS started_at
        """, (Jsonb({"sending": True}), job.id)).fetchone()["started_at"]

    message_id, error = None, None
    try:
        if job.type == "telegram_callback":
            bot.answer_callback(outbound.payload)
        else:
            message_id = bot.send(outbound.payload)
    except TelegramError as failure:
        error = failure

    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        current = leased_job(cursor, job)
        if current is None:
            return "lease_lost"
        if error is None:
            if outbound.attempt_id is not None and outbound.receipt is not None:
                mark_delivered(cursor, outbound.attempt_id, outbound.receipt)
            if outbound.prompt_id is not None:
                cursor.execute("""
                    UPDATE assignments SET dm_message_id = %s WHERE id = %s AND state = 'open'
                        AND dm_message_id IS NOT DISTINCT FROM %s
                """, (message_id, outbound.prompt_id, outbound.previous_prompt_message_id))
            result = {"messageId": message_id} if message_id is not None else {}
            return finish_job(cursor, job, "done", result, clear_payload=True)
        if error.code == 429:
            retry_at = pause_sends(cursor, error.retry_after or 5) if chat_id else None
            if current["tries"] < MAX_TRIES:
                return defer_job(cursor, job, error, retry_at=retry_at)
        if (delay := retry_delay(error, current["tries"])) is not None:
            return defer_job(cursor, job, error, delay=delay)
        if error.migrate_to is not None and chat_id and current["tries"] < MAX_TRIES:
            # The group became a supergroup. Move the binding unless the new chat is bound to another group,
            # point a fixed reply at the new chat and send again. Group posts read the bound chat at send time.
            migrate_chat(cursor, chat_id, error.migrate_to)
            cursor.execute("""
                UPDATE jobs SET payload = jsonb_set(payload, '{chat_id}', to_jsonb(%s::bigint))
                WHERE id = %s AND payload->>'chat_id' = %s
            """, (error.migrate_to, job.id, str(chat_id)))
            return defer_job(cursor, job, error, delay=1)
        if error.code == 403 and chat_id:
            block_chat(cursor, chat_id, send_started_at)
        # Without a response Telegram may have sent the message, unless the request never left.
        state = "delivery_unknown" if error.code != 429 and error.transient and not error.unsent else "failed"
        return finish_job(cursor, job, state, {"error": error.code}, clear_payload=True)
