import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import UUID, uuid4

from psycopg import Connection, Cursor
from psycopg.rows import dict_row


def ledger_path() -> Path:
    return Path(os.getenv("PRIVACY_LEDGER_PATH") or "data/privacy/deletions.sqlite3")


def lock_account(cursor: Cursor, telegram_id: int) -> None:
    cursor.execute("SELECT pg_advisory_xact_lock(-%s::bigint)", (telegram_id,))


def lock_digest_ratings(cursor: Cursor, *, shared: bool = False) -> None:
    """Keep digest snapshots, digest sends, account deletion and rating consent ordered through their commits."""
    if shared:
        cursor.execute("SELECT pg_advisory_xact_lock_shared(76152401, 1)")
    else:
        cursor.execute("SELECT pg_advisory_xact_lock(76152401, 1)")


@contextmanager
def digest_ratings_held(connection: Connection) -> Iterator[None]:
    """Hold the shared rating lock across a digest send, which spans several transactions and a Telegram call.

    Account deletion and /rating take the lock exclusively. They wait for a send in progress, and a send
    that starts after them reads the changed consent.
    """
    connection.execute("SELECT pg_advisory_lock_shared(76152401, 1)")
    try:
        yield
    finally:
        connection.execute("SELECT pg_advisory_unlock_shared(76152401, 1)")


class LedgerMismatch(Exception):
    """The deletion ledger cannot show that it covers the restored database."""


def open_ledger(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=5)
    try:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("""
            CREATE TABLE IF NOT EXISTS deletions (
                user_id TEXT PRIMARY KEY, confirmed_at INTEGER NOT NULL DEFAULT (unixepoch())
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS course_deletions (
                course_id TEXT PRIMARY KEY, confirmed_at INTEGER NOT NULL DEFAULT (unixepoch())
            )
        """)
        # A ledger's identity lets a restored dump tell its own ledger from a new, empty one.
        db.execute("CREATE TABLE IF NOT EXISTS ledger_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO ledger_meta (key, value) VALUES ('id', ?)", (str(uuid4()),))
        db.commit()
    except BaseException:
        db.close()
        raise
    return db


def ledger_identity(path: Path) -> str:
    """Read the identity of an existing ledger without creating or changing anything."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as ledger:
        tables = {row[0] for row in ledger.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not {"deletions", "course_deletions", "ledger_meta"} <= tables:
            raise LedgerMismatch("The deletion ledger is empty or was never used by the service")
        row = ledger.execute("SELECT value FROM ledger_meta WHERE key = 'id'").fetchone()
    if row is None:
        raise LedgerMismatch("The deletion ledger has no identity")
    return row[0]


def bind_ledger(cursor: Cursor, identity: str) -> None:
    """Record the ledger in the database, so backups name the ledger that covers them."""
    cursor.execute("""
        INSERT INTO privacy_ledger_binding (singleton, ledger_id) VALUES (true, %s)
        ON CONFLICT (singleton) DO UPDATE SET ledger_id = EXCLUDED.ledger_id, bound_at = now()
        WHERE privacy_ledger_binding.ledger_id <> EXCLUDED.ledger_id
    """, (identity,))


def check_restored_ledger(cursor: Cursor, identity: str, *, allow_unbound: bool = False) -> None:
    bound = cursor.execute("SELECT ledger_id FROM privacy_ledger_binding WHERE singleton").fetchone()
    if bound is None:
        if not allow_unbound:
            raise LedgerMismatch("The dump does not name its deletion ledger. A dump made before migration "
                                 "013 needs --allow-unbound-ledger and the ledger that was in use at the time")
        return
    if bound["ledger_id"] != identity:
        raise LedgerMismatch("The deletion ledger is not the one this dump was made with. "
                             "Copy the ledger from the original server")


def ledger_status(path: Path) -> str:
    """Report whether restoration could replay the ledger. Opens it read-only and changes nothing."""
    if not path.is_file():
        return "missing"
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as ledger:
            ledger.execute("SELECT count(*) FROM deletions").fetchone()
    except sqlite3.Error:
        return "unreadable"
    return "ok"


def request_deletion(cursor: Cursor, telegram_id: int, chat_id: int) -> UUID | None:
    row = cursor.execute("""
        INSERT INTO deletion_requests (user_id, expires_at)
        SELECT id, clock_timestamp() + interval '10 minutes' FROM users
        WHERE telegram_user_id = %s AND (dm_chat_id = %s OR dm_chat_id IS NULL)
        ON CONFLICT (user_id) DO UPDATE SET token = gen_random_uuid(), expires_at = EXCLUDED.expires_at
        RETURNING token
    """, (telegram_id, chat_id)).fetchone()
    return row["token"] if row else None


def confirm_deletion(cursor: Cursor, token: UUID, telegram_id: int, chat_id: int) -> bool:
    lock_account(cursor, telegram_id)
    user = cursor.execute("""
        SELECT u.id FROM users AS u JOIN deletion_requests AS request ON request.user_id = u.id
        WHERE request.token = %s AND request.expires_at >= clock_timestamp()
            AND u.telegram_user_id = %s AND (u.dm_chat_id = %s OR u.dm_chat_id IS NULL)
        FOR UPDATE OF u, request
    """, (token, telegram_id, chat_id)).fetchone()
    if not user:
        return False
    # Commit the deletion intent outside the database snapshot before deleting the account.
    with closing(open_ledger(ledger_path())) as ledger, ledger:
        ledger.execute("INSERT OR IGNORE INTO deletions (user_id) VALUES (?)", (str(user["id"]),))
    return erase_user(cursor, user["id"])


def journal_course_deletion(course_id: UUID) -> None:
    """Record an organizer's deletion outside the database, so restoring an older backup cannot revive the course."""
    with closing(open_ledger(ledger_path())) as ledger, ledger:
        ledger.execute("INSERT OR IGNORE INTO course_deletions (course_id) VALUES (?)", (str(course_id),))


def erase_user(cursor: Cursor, user_id: UUID) -> bool:
    actor = cursor.execute("SELECT telegram_user_id FROM users WHERE id = %s", (user_id,)).fetchone()
    if not actor:
        return False
    lock_account(cursor, actor["telegram_user_id"])
    # Before any send limit row: a digest send holds this lock while it waits for those rows.
    lock_digest_ratings(cursor)
    user = cursor.execute("""
        SELECT telegram_user_id, dm_chat_id FROM users WHERE id = %s FOR UPDATE
    """, (user_id,)).fetchone()
    if not user:
        return False
    telegram_id = str(user["telegram_user_id"])
    cursor.execute("""
        UPDATE telegram_updates SET payload = NULL, state = 'processed'
        WHERE payload #>> '{message,from,id}' = %s OR payload #>> '{callback_query,from,id}' = %s
            OR payload #>> '{my_chat_member,from,id}' = %s
            OR (payload #>> '{my_chat_member,chat,type}' = 'private' AND payload #>> '{my_chat_member,chat,id}' = %s)
            OR payload #>> '{chat_member,new_chat_member,user,id}' = %s
    """, (telegram_id, telegram_id, telegram_id, str(user["dm_chat_id"] or telegram_id), telegram_id))
    cursor.execute("""
        UPDATE telegram_updates SET payload = payload #- '{chat_member,from}'
        WHERE payload #>> '{chat_member,from,id}' = %s
    """, (telegram_id,))
    cursor.execute("""
        WITH owned AS (
            SELECT a.id AS assignment_id, p.id AS attempt_id
            FROM memberships AS m JOIN assignments AS a ON a.member_id = m.id
            LEFT JOIN attempts AS p ON p.assignment_id = a.id WHERE m.user_id = %s
        )
        DELETE FROM jobs WHERE id IN (SELECT j.id FROM jobs AS j WHERE j.payload->>'chat_id' IN (%s, %s)
            OR j.payload->>'chatId' IN (%s, %s)
            OR j.payload->>'memberId' IN (SELECT id::text FROM memberships WHERE user_id = %s)
            OR j.payload->>'assignmentId' IN (SELECT assignment_id::text FROM owned)
            OR j.payload->>'attemptId' IN (SELECT attempt_id::text FROM owned)
            FOR UPDATE OF j SKIP LOCKED)
    """, (user_id, telegram_id, str(user["dm_chat_id"] or telegram_id),
          telegram_id, str(user["dm_chat_id"] or telegram_id), user_id))
    cursor.execute("DELETE FROM telegram_send_limits WHERE chat_id IN (%s, %s)",
                   (user["telegram_user_id"], user["dm_chat_id"]))
    cursor.execute("""
        UPDATE group_days AS day SET summary = jsonb_set(day.summary, '{rating}', (
            SELECT COALESCE(jsonb_agg(ranked.entry ORDER BY ranked.position), '[]'::jsonb)
            FROM jsonb_array_elements(day.summary->'rating') WITH ORDINALITY AS ranked(entry, position)
            WHERE NOT EXISTS (
                SELECT FROM memberships AS m WHERE m.user_id = %s AND m.id::text = ranked.entry->>'memberId'
            )
        ))
        WHERE EXISTS (
            SELECT FROM courses AS c JOIN memberships AS m ON m.group_id = c.group_id
            WHERE c.id = day.course_id AND m.user_id = %s
        ) AND jsonb_typeof(day.summary->'rating') = 'array'
    """, (user_id, user_id))
    cursor.execute("DELETE FROM users WHERE id = %s", (user_id,))
    return True


def reapply_deletions(
    connection: Connection, path: Path, *, required: bool = False, allow_unbound: bool = False,
) -> int:
    if not path.is_file():
        if required:
            raise FileNotFoundError("The current deletion ledger is required for restoration")
        return 0
    # Imported here: app.operations imports this module.
    from app.imports.service import discard_uploads, storage_path
    from app.operations import delete_courses

    if required:
        # Check before the first change: an empty or foreign ledger would let deleted data return.
        identity = ledger_identity(path)
        with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
            check_restored_ledger(cursor, identity, allow_unbound=allow_unbound)
    with closing(open_ledger(path)) as ledger:
        identity = ledger.execute("SELECT value FROM ledger_meta WHERE key = 'id'").fetchone()[0]
        ids = [UUID(row[0]) for row in ledger.execute("SELECT user_id FROM deletions")]
        course_ids = [UUID(row[0]) for row in ledger.execute("SELECT course_id FROM course_deletions")]
    erased = 0
    for user_id in ids:
        with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
            erased += erase_user(cursor, user_id)
    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        present = [row["id"] for row in cursor.execute("""
            SELECT id FROM courses WHERE id = ANY (%s) ORDER BY id FOR UPDATE
        """, (course_ids,)).fetchall()]
        imports = delete_courses(cursor, present)
        bind_ledger(cursor, identity)
    for import_id in imports:
        discard_uploads(storage_path(), import_id)
    return erased + len(present)


def trim_ledger(path: Path) -> None:
    # Entries must outlive the oldest backup, which is kept for seven days.
    if path.is_file():
        with closing(open_ledger(path)) as ledger, ledger:
            ledger.execute("DELETE FROM deletions WHERE confirmed_at < unixepoch() - 7 * 86400")
            ledger.execute("DELETE FROM course_deletions WHERE confirmed_at < unixepoch() - 7 * 86400")
