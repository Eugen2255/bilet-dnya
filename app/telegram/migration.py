from psycopg import Cursor
from psycopg.errors import UniqueViolation


def parse_chat_migration(update: object) -> tuple[int, int] | None:
    message = update.get("message") if isinstance(update, dict) else None
    chat = message.get("chat") if isinstance(message, dict) else None
    if not isinstance(chat, dict):
        return None
    if chat.get("type") == "group":
        old_id, new_id = chat.get("id"), message.get("migrate_to_chat_id")
    elif chat.get("type") == "supergroup":
        old_id, new_id = message.get("migrate_from_chat_id"), chat.get("id")
    else:
        return None
    if (type(old_id) is int and type(new_id) is int and old_id != new_id
            and -(1 << 52) <= old_id < 0 and -(1 << 52) <= new_id < 0):
        return old_id, new_id
    return None


def migrate_chat(cursor: Cursor, old_id: int, new_id: int) -> bool:
    try:
        with cursor.connection.transaction():
            changed = cursor.execute("""
                UPDATE study_groups SET telegram_chat_id = %s
                WHERE telegram_chat_id = %s
                    AND NOT EXISTS (SELECT 1 FROM study_groups WHERE telegram_chat_id = %s)
            """, (new_id, old_id, new_id)).rowcount
    except UniqueViolation:
        # A concurrent bind can register the destination. Keep both records in that case.
        return False
    return changed == 1
