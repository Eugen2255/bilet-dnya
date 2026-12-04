import argparse
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Event
from time import sleep
from uuid import UUID

import psycopg
from dotenv import load_dotenv
from psycopg import Connection, Cursor
from psycopg.rows import dict_row

from app.privacy import lock_account
from app.queue import enqueue_delivery
from app.telegram.api import BotAPI, TelegramError


ADMINS = {"administrator", "creator"}
RECONCILE_BATCH_SIZE = 100
MIN_CHECK_INTERVAL = 0.1
# Telegram answers getChatMember with 403 Forbidden when the bot was removed from the group. Repeating the check
# does not help, so such members are reported apart from the unverified. Other errors, including a 400 after the
# group became a supergroup, stay unverified.
FORBIDDEN = 403
LOST_RIGHTS = ("Бот больше не администратор группы «{title}». Без этих прав Telegram не сообщает боту, "
               "что участник вышел из группы, и бывшие участники сохраняют доступ к курсу. "
               "Верните боту права администратора.")


@dataclass(frozen=True)
class MembershipChange:
    chat_id: int
    user_id: int
    present: bool
    at: datetime
    rejoined: bool = False


def membership_status(member: dict) -> bool | None:
    status = member.get("status")
    if status in ("administrator", "creator", "member"):
        return True
    if status in ("left", "kicked"):
        return False
    if status == "restricted" and type(member.get("is_member")) is bool:
        return member["is_member"]
    return None


def parse_membership_change(update: object) -> MembershipChange | None:
    change = update.get("chat_member") if isinstance(update, dict) else None
    if not isinstance(change, dict):
        return None
    chat, member, date = change.get("chat"), change.get("new_chat_member"), change.get("date")
    if not isinstance(chat, dict) or not isinstance(member, dict) or type(date) is not int:
        return None
    user = member.get("user")
    if not isinstance(user, dict) or user.get("is_bot") or chat.get("type") not in ("group", "supergroup"):
        return None
    chat_id, user_id = chat.get("id"), user.get("id")
    if (type(chat_id) is not int or not -(2**63) <= chat_id < 0
            or type(user_id) is not int or not 0 < user_id < 2**63):
        return None
    present = membership_status(member)
    if present is None:
        return None
    try:
        at = datetime.fromtimestamp(date, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    previous = change.get("old_chat_member")
    rejoined = present and isinstance(previous, dict) and membership_status(previous) is False
    return MembershipChange(chat_id, user_id, present, at, rejoined)


def parse_lost_rights(update: object) -> int | None:
    """Return the group chat where the bot has just lost administrator rights.

    Telegram sends chat_member updates, which revoke access of members who leave, only to administrators.
    """
    change = update.get("my_chat_member") if isinstance(update, dict) else None
    if not isinstance(change, dict):
        return None
    chat, old, new = change.get("chat"), change.get("old_chat_member"), change.get("new_chat_member")
    if (not isinstance(chat, dict) or chat.get("type") not in ("group", "supergroup")
            or type(chat.get("id")) is not int or not isinstance(old, dict) or not isinstance(new, dict)):
        return None
    if old.get("status") in ADMINS and new.get("status") not in ADMINS:
        return chat["id"]
    return None


def warn_lost_rights(cursor: Cursor, update_id: int, chat_id: int) -> int:
    """Ask the group's organizers to restore the bot's rights. Return how many were notified."""
    organizers = cursor.execute("""
        SELECT m.id, u.dm_chat_id, g.title FROM study_groups AS g
        JOIN memberships AS m ON m.group_id = g.id JOIN users AS u ON u.id = m.user_id
        WHERE g.telegram_chat_id = %s AND m.role = 'organizer' AND m.state = 'active'
            AND u.dm_chat_id IS NOT NULL
        ORDER BY m.id
    """, (chat_id,)).fetchall()
    for row in organizers:
        enqueue_delivery(cursor, f"telegram_reply:{update_id}:rights-{row['id']}", "telegram_reply", {
            "chat_id": row["dm_chat_id"], "text": LOST_RIGHTS.format(title=row["title"] or "Учебная группа"),
        })
    return len(organizers)


def record_membership(cursor: Cursor, change: MembershipChange, update_id: int) -> bool:
    """Update a linked member; a Telegram join alone does not grant app access."""
    revoke = not change.present or change.rejoined
    row = cursor.execute("""
        UPDATE memberships AS m
        SET state = CASE WHEN %s AND m.state = 'active' THEN 'removed' ELSE m.state END,
            telegram_member_at = %s, telegram_member_update_id = %s
        FROM study_groups AS g, users AS u
        WHERE m.group_id = g.id AND m.user_id = u.id
            AND g.telegram_chat_id = %s AND u.telegram_user_id = %s
            AND (m.telegram_member_at IS NULL OR
                (m.telegram_member_at, m.telegram_member_update_id) < (%s, %s))
        RETURNING m.id, m.state
    """, (revoke, change.at, update_id, change.chat_id, change.user_id, change.at, update_id)).fetchone()
    removed = row is not None and row["state"] == "removed" and revoke
    if removed:
        # A member who returns joins as a student. Open teacher invitations must not restore the role.
        void_teacher_invitations(cursor, row["id"])
    return removed


def void_teacher_invitations(cursor: Cursor, member_id: UUID) -> None:
    # Expired links are left to retention cleanup, which deletes them, so the two never lock the same rows.
    cursor.execute("""
        UPDATE action_tokens SET consumed_at = clock_timestamp()
        WHERE member_id = %s AND kind = 'teacher' AND consumed_at IS NULL AND expires_at > clock_timestamp()
    """, (member_id,))


def reconcile_memberships(connection: Connection, bot: BotAPI, *, stop: Event | None = None) -> dict[str, int]:
    """Revoke access of linked members who are no longer in their Telegram group.

    The worker runs it daily and stops it early through stop. Restoration runs it before switching databases.
    Members of groups the bot can no longer query keep their access and are counted as unreachable.
    """
    summary = {"checked": 0, "removed": 0, "unverified": 0, "unreachable": 0}
    last = UUID(int=0)

    def pause(seconds: float) -> bool:
        # Returns True when the worker is shutting down.
        if stop is None:
            sleep(seconds)
            return False
        return stop.wait(seconds)

    with connection.cursor(row_factory=dict_row) as cursor:
        while True:
            batch = cursor.execute("""
                SELECT m.id, g.telegram_chat_id, u.telegram_user_id
                FROM memberships AS m
                JOIN study_groups AS g ON g.id = m.group_id
                JOIN users AS u ON u.id = m.user_id
                WHERE m.state = 'active' AND m.id > %s
                ORDER BY m.id LIMIT %s
            """, (last, RECONCILE_BATCH_SIZE)).fetchall()
            if not batch:
                return summary
            for row in batch:
                if stop is not None and stop.is_set():
                    return summary
                chat_id, user_id = row["telegram_chat_id"], row["telegram_user_id"]
                at = datetime.now(timezone.utc).replace(microsecond=0)
                unreachable = False
                try:
                    present = membership_status(bot.get_member(chat_id, user_id))
                except TelegramError as error:
                    if error.code == 429 and pause(error.retry_after or 5):
                        return summary
                    present, unreachable = None, error.code == FORBIDDEN
                if present is None:
                    summary["unreachable" if unreachable else "unverified"] += 1
                else:
                    summary["checked"] += 1
                    # A present member keeps their state. Recording that snapshot would only advance the event
                    # watermark and make a queued leave and rejoin look stale, so the rejoin would not revoke access.
                    if not present:
                        with connection.transaction():
                            lock_account(cursor, user_id)
                            # Telegram events win ties with snapshots, which have no update ID.
                            if record_membership(cursor, MembershipChange(chat_id, user_id, present, at), -1):
                                summary["removed"] += 1
                if pause(MIN_CHECK_INTERVAL):
                    return summary
            last = batch[-1]["id"]


def main() -> None:
    parser = argparse.ArgumentParser(description="Revoke access of members who left their Telegram groups")
    # A restored dump can still grant access to members who left after it was made.
    parser.add_argument("--database-name", help="Check a restored database before switching to it")
    args = parser.parse_args()
    load_dotenv()
    database = os.getenv("DATABASE_URL")
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not database or not token:
        raise SystemExit("Set DATABASE_URL and TELEGRAM_BOT_TOKEN")
    if args.database_name:
        # Imported here: the bot imports this module, and the operations module pulls in import parsing.
        from app.operations import WrongDatabase, confirm_database, database_url
        try:
            database = database_url(database, args.database_name)
        except ValueError:
            parser.error("Invalid database name")
    with psycopg.connect(database, autocommit=True, connect_timeout=5) as connection:
        if args.database_name:
            try:
                confirm_database(connection, args.database_name)
            except WrongDatabase as error:
                raise SystemExit(str(error)) from None
        summary = reconcile_memberships(connection, BotAPI(token))
    print(" ".join(f"{key}={value}" for key, value in summary.items()))
    if summary["unreachable"]:
        print(f"{summary['unreachable']} members were not checked: the bot has no access to their groups. "
              "They keep access until the bot is returned to the group.", file=sys.stderr)
    if summary["unverified"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
