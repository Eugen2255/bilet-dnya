import argparse
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from time import sleep
from uuid import UUID

import psycopg
from dotenv import load_dotenv
from psycopg import Connection, Cursor
from psycopg.rows import dict_row

from app.privacy import lock_account
from app.telegram.api import BotAPI, TelegramError


ADMINS = {"administrator", "creator"}
RECONCILE_BATCH_SIZE = 100
MIN_CHECK_INTERVAL = 0.1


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
        RETURNING state
    """, (revoke, change.at, update_id, change.chat_id, change.user_id, change.at, update_id)).fetchone()
    return row is not None and row["state"] == "removed" and revoke


def reconcile_memberships(connection: Connection, bot: BotAPI) -> dict[str, int]:
    summary = {"checked": 0, "removed": 0, "unverified": 0}
    last = UUID(int=0)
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
                chat_id, user_id = row["telegram_chat_id"], row["telegram_user_id"]
                at = datetime.now(timezone.utc).replace(microsecond=0)
                try:
                    present = membership_status(bot.get_member(chat_id, user_id))
                except TelegramError as error:
                    if error.code == 429:
                        sleep(error.retry_after or 5)
                    present = None
                if present is None:
                    summary["unverified"] += 1
                else:
                    summary["checked"] += 1
                    # A present member keeps their state. Recording that snapshot would only advance the event
                    # watermark and make a queued leave and rejoin look stale, so the rejoin would not revoke access.
                    if present:
                        sleep(MIN_CHECK_INTERVAL)
                        continue
                    with connection.transaction():
                        lock_account(cursor, user_id)
                        # Telegram events win ties with snapshots, which have no update ID.
                        if record_membership(cursor, MembershipChange(chat_id, user_id, present, at), -1):
                            summary["removed"] += 1
                sleep(MIN_CHECK_INTERVAL)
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
        from app.operations import database_url
        try:
            database = database_url(database, args.database_name)
        except ValueError:
            parser.error("Invalid database name")
    with psycopg.connect(database, autocommit=True, connect_timeout=5) as connection:
        summary = reconcile_memberships(connection, BotAPI(token))
    print(" ".join(f"{key}={value}" for key, value in summary.items()))
    if summary["unverified"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
