import json
import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
from time import monotonic, perf_counter, sleep
from unittest.mock import patch

import psycopg
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.ai.grading import Grader
from app.main import app
from app.operations import (
    WrongDatabase, confirm_database, database_url, metrics, purge_expired, replay_restored,
)
from app.operations import main as run_operation
from app.privacy import LedgerMismatch, bind_ledger, ledger_identity, ledger_status, open_ledger
from app.queue import claim_job, enqueue_delivery
from app.telegram.jobs import handle_reply_job, handle_update_job
from app.telegram.study import portion_markup
from app.telegram.webhook import Update, store_update
from app.worker import maintain, run
from test_grading import FakeModel
from test_miniapp import BOT_TEST_TOKEN, ORIGIN, signed_data
from test_study_flow import FakeTelegram


ADMIN = 900000011000
STUDENTS = list(range(900000011001, 900000011011))
CHAT = -1009000011000
POINTS = [{"id": f"p{i}", "text": f"Критерий {i}"} for i in range(1, 4)]
GRADE = json.dumps({"coveredIds": ["p1", "p2", "p3"], "missingIds": [], "errors": [], "feedback": "Разбор"})


@unittest.skipUnless(os.getenv("BILET_TEST_DATABASE_URL"), "Requires a dedicated PostgreSQL")
class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.url = os.environ["BILET_TEST_DATABASE_URL"]
        self.db = psycopg.connect(self.url, autocommit=True, row_factory=dict_row)
        self.addCleanup(self.db.close)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.storage = Path(temp.name) / "uploads"
        self.ledger = Path(temp.name) / "privacy" / "ledger.sqlite3"
        env = patch.dict(os.environ, {"DATABASE_URL": self.url, "IMPORT_STORAGE": str(self.storage),
                                     "PRIVACY_LEDGER_PATH": str(self.ledger), "TELEGRAM_BOT_TOKEN": BOT_TEST_TOKEN,
                                     "TELEGRAM_WEBHOOK_SECRET": "test-webhook", "MINI_APP_URL": ORIGIN + "/app/"})
        env.start()
        self.addCleanup(env.stop)
        self.now = self.db.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        self.day = self.now.date()
        self.counter = count(900000011100)
        self.bot = FakeTelegram()
        self.group = self.db.execute("INSERT INTO study_groups (telegram_chat_id) VALUES (%s) RETURNING id",
                                     (CHAT,)).fetchone()["id"]
        self.addCleanup(self.clear_fixture)
        self.members = {}
        self.users = {}

    def clear_fixture(self):
        self.db.execute("""
            DELETE FROM jobs WHERE payload->>'courseId' IN (SELECT id::text FROM courses WHERE group_id = %s)
                OR payload->>'attemptId' IN (SELECT p.id::text FROM attempts AS p JOIN assignments AS a
                                             ON a.id = p.assignment_id WHERE a.group_id = %s)
                OR key LIKE 'telegram_update:9000000111%%' OR key LIKE 'telegram_reply:9000000111%%'
                OR key LIKE 'telegram_callback:9000000111%%'
        """, (self.group, self.group))
        self.db.execute("DELETE FROM telegram_updates WHERE update_id BETWEEN 900000011100 AND 900000011199")
        self.db.execute("DELETE FROM telegram_send_limits WHERE chat_id = ANY (%s)", ([CHAT, ADMIN, *STUDENTS],))
        self.db.execute("UPDATE telegram_send_limits SET next_send_at = clock_timestamp() WHERE chat_id = 0")
        self.db.execute("DELETE FROM study_groups WHERE id = %s", (self.group,))
        self.db.execute("DELETE FROM users WHERE telegram_user_id = ANY (%s)", ([ADMIN, *STUDENTS],))
        self.db.execute("DELETE FROM privacy_ledger_binding")

    def bind_test_ledger(self):
        # The worker pairs the database with its ledger, so a dump names the ledger that covers it.
        with closing(open_ledger(self.ledger)):
            pass
        with self.db.cursor() as cursor:
            bind_ledger(cursor, ledger_identity(self.ledger))

    def member(self, chat, role="student"):
        self.users[chat] = self.db.execute("""
            INSERT INTO users (telegram_user_id, dm_chat_id) VALUES (%s, %s) RETURNING id
        """, (chat, chat)).fetchone()["id"]
        self.members[chat] = self.db.execute("""
            INSERT INTO memberships (user_id, group_id, role, alias) VALUES (%s, %s, %s, %s) RETURNING id
        """, (self.users[chat], self.group, role, f"participant-{chat}")).fetchone()["id"]

    def course(self, exam=None):
        course = self.db.execute("""
            INSERT INTO courses (group_id, title, exam_date, timezone, morning_at, evening_at, weekdays)
            VALUES (%s, 'Тестовый курс удаления', %s, 'UTC', '08:00', '20:00', '{1,2,3,4,5,6,7}') RETURNING id
        """, (self.group, exam or self.day + timedelta(days=40))).fetchone()["id"]
        ticket = self.db.execute("INSERT INTO tickets (course_id, ordinal, question) VALUES (%s, 1, 'Вопрос') RETURNING id",
                                 (course,)).fetchone()["id"]
        rubric = self.db.execute("""
            INSERT INTO rubrics (ticket_id, version, state, answer, source_status, points)
            VALUES (%s, 1, 'approved', 'Эталон', 'unsourced', %s) RETURNING id
        """, (ticket, Jsonb(POINTS))).fetchone()["id"]
        self.db.execute("UPDATE tickets SET approved_rubric_id = %s WHERE id = %s", (rubric, ticket))
        if exam is None:
            self.db.execute("UPDATE courses SET state = 'active' WHERE id = %s", (course,))
        return course, ticket, rubric

    def assignment(self, course, ticket, rubric, chat, *, graded=False):
        message = next(self.counter)
        assignment = self.db.execute("""
            INSERT INTO assignments (course_id, group_id, member_id, day, ticket_id, rubric_id, kind, state, dm_message_id)
            VALUES (%s, %s, %s, %s, %s, %s, 'daily', %s, %s) RETURNING id
        """, (course, self.group, self.members[chat], self.day, ticket, rubric, "answered" if graded else "open",
              message)).fetchone()["id"]
        if not graded:
            return message
        return self.db.execute("""
            INSERT INTO attempts (assignment_id, telegram_update_id, body, status, result, graded_at)
            VALUES (%s, %s, 'private fixture', 'graded', %s, now()) RETURNING id
        """, (assignment, next(self.counter), Jsonb({"score": 1, "feedback": "private fixture", "errors": ["text"]}))).fetchone()["id"]

    def telegram(self, **payload):
        store_update(self.db, Update(update_id=next(self.counter), **payload))
        job = claim_job(self.db, ("telegram_update",), 60)
        self.assertEqual(handle_update_job(self.db, job, self.bot), "done")
        while job := claim_job(self.db, ("telegram_reply", "telegram_callback"), 60):
            self.assertEqual(handle_reply_job(self.db, job, self.bot), "done")

    def test_delete_requires_own_confirmation_and_replays_on_restore(self):
        first, other = STUDENTS[:2]
        for chat in (first, other):
            self.member(chat)
        course, ticket, rubric = self.course()
        attempt = self.assignment(course, ticket, rubric, first, graded=True)
        self.db.execute("INSERT INTO rubric_reports (rubric_id, member_id, created_at) VALUES (%s, %s, now())",
                        (rubric, self.members[first]))
        self.db.execute("INSERT INTO group_days (course_id, day, state, summary) VALUES (%s, %s, 'summarized', %s)",
                        (course, self.day, Jsonb({"meanScore": 1, "rating": [{"memberId": str(self.members[first]), "alias": "private"}]})))
        self.telegram(message={"chat": {"type": "private", "id": first}, "from": {"id": first}, "text": "/delete_me"})
        token = self.bot.messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        for sender, word in [(other, "недоступно"), (first, "удалены")]:
            self.telegram(callback_query={"id": "confirm", "data": token, "from": {"id": sender},
                                          "message": {"chat": {"type": "private", "id": sender}}})
            self.assertIn(word, self.bot.callbacks[-1]["text"])
        self.assertIsNone(self.db.execute("SELECT id FROM attempts WHERE id = %s", (attempt,)).fetchone())
        self.assertIsNone(self.db.execute("SELECT * FROM rubric_reports WHERE rubric_id = %s", (rubric,)).fetchone())
        self.assertEqual(self.db.execute("SELECT summary FROM group_days WHERE course_id = %s", (course,)).fetchone()["summary"],
                         {"meanScore": 1, "rating": []})
        # Reintroduce the old account as an earlier snapshot would.
        self.db.execute("INSERT INTO users (id, telegram_user_id) VALUES (%s, %s)", (self.users[first], first))
        self.bind_test_ledger()
        self.assertEqual(replay_restored(self.db, self.ledger), 1)
        self.assertEqual(replay_restored(self.db, self.ledger), 0)
        self.member(first)
        self.assertEqual(replay_restored(self.db, self.ledger), 0)

    def test_restore_removes_data_that_expired_after_the_dump(self):
        self.bind_test_ledger()
        self.member(STUDENTS[0])
        expired, _, _ = self.course(exam=self.day - timedelta(days=31))
        finished, ticket, rubric = self.course(exam=self.day - timedelta(days=8))
        attempt = self.assignment(finished, ticket, rubric, STUDENTS[0], graded=True)
        # The upload folder is shared with the running service, which may still use the import.
        upload = self.db.execute("""
            INSERT INTO imports (course_id, group_id, member_id, idempotency_key, request_hash)
            VALUES (%s, %s, %s, 'restore-upload', %s) RETURNING id
        """, (expired, self.group, self.members[STUDENTS[0]], "0" * 64)).fetchone()["id"]
        folder = self.storage / str(upload)
        folder.mkdir(parents=True)
        self.assertEqual(replay_restored(self.db, self.ledger), 0)
        self.assertIsNone(self.db.execute("SELECT id FROM courses WHERE id = %s", (expired,)).fetchone())
        self.assertTrue(folder.is_dir())
        self.assertEqual(self.db.execute("SELECT body, result FROM attempts WHERE id = %s", (attempt,)).fetchone(),
                         {"body": None, "result": {"score": 1, "errorCount": 1}})

    def test_restore_withdraws_rating_consent_and_needs_the_copy_name(self):
        self.bind_test_ledger()
        self.member(STUDENTS[0])
        member = self.members[STUDENTS[0]]
        self.db.execute("UPDATE memberships SET rank_opt_in = true WHERE id = %s", (member,))
        # Without the restored copy's name the replay would run on the live database.
        with patch("sys.argv", ["operations", "replay-restored"]), patch("sys.stderr"), \
                self.assertRaises(SystemExit) as refused:
            run_operation()
        self.assertEqual(refused.exception.code, 2)
        self.assertTrue(self.db.execute("SELECT rank_opt_in FROM memberships WHERE id = %s",
                                        (member,)).fetchone()["rank_opt_in"])
        # A /rating off sent after the dump is not in the ledger, so the copy asks for consent again.
        self.assertEqual(replay_restored(self.db, self.ledger), 0)
        self.assertFalse(self.db.execute("SELECT rank_opt_in FROM memberships WHERE id = %s",
                                         (member,)).fetchone()["rank_opt_in"])

    def test_retention_skips_an_old_grade_job_held_by_a_retry(self):
        self.member(STUDENTS[0])
        course, ticket, rubric = self.course(exam=self.day - timedelta(days=8))
        attempt = self.assignment(course, ticket, rubric, STUDENTS[0], graded=True)
        self.db.execute("UPDATE attempts SET status = 'failed', result = NULL, graded_at = NULL WHERE id = %s",
                        (attempt,))
        finished = self.now - timedelta(days=8)
        job = self.db.execute("""
            INSERT INTO jobs (key, type, payload, state, run_at, finished_at)
            VALUES (%s, 'grade', %s, 'failed', %s, %s) RETURNING id
        """, (f"grade:{attempt}", Jsonb({"attemptId": str(attempt)}), finished, finished)).fetchone()["id"]
        with ThreadPoolExecutor(max_workers=1) as pool, psycopg.connect(self.url, autocommit=True) as retry:
            with retry.transaction():
                # A retry locks the grade job and then the attempt, which retention scrubs first.
                retry.execute("SELECT id FROM jobs WHERE id = %s FOR UPDATE", (job,))
                summary = pool.submit(purge_expired, self.db, self.storage).result(timeout=5)
                retry.execute("UPDATE attempts SET status = 'submitted' WHERE id = %s AND body IS NOT NULL", (attempt,))
        self.assertGreaterEqual(summary["scrubbed_answers"], 1)
        # The held job waits for the next pass.
        self.assertIsNotNone(self.db.execute("SELECT id FROM jobs WHERE id = %s", (job,)).fetchone())
        purge_expired(self.db, self.storage)
        self.assertIsNone(self.db.execute("SELECT id FROM jobs WHERE id = %s", (job,)).fetchone())

    def test_restore_marks_only_pending_grades_and_appeals_for_silent_completion(self):
        jobs = {
            "grade": ("grade", "queued"),
            "appeal": ("appeal", "running"),
            "finished": ("grade", "done"),
            "delivery": ("deliver_grade", "queued"),
        }
        keys = [f"restored_test:{key}" for key in jobs]
        self.addCleanup(self.db.execute, "DELETE FROM jobs WHERE key = ANY (%s)", (keys,))
        self.bind_test_ledger()
        for name, (kind, state) in jobs.items():
            self.db.execute("""
                INSERT INTO jobs (key, type, state, lease_until, payload)
                VALUES (%s, %s, %s, %s, %s)
            """, (f"restored_test:{name}", kind, state, self.now if state == "running" else None,
                  Jsonb({"attemptId": name})))

        for _ in range(2):
            self.assertEqual(replay_restored(self.db, self.ledger), 0)
        rows = {row["key"].split(":")[1]: (row["state"], row["payload"]) for row in self.db.execute(
            "SELECT key, state, payload FROM jobs WHERE key = ANY (%s)", (keys,)).fetchall()}
        self.assertEqual(rows, {
            "grade": ("queued", {"attemptId": "grade", "suppressDelivery": True}),
            "appeal": ("running", {"attemptId": "appeal", "suppressDelivery": True}),
            "finished": ("done", {"attemptId": "finished"}),
            "delivery": ("done", {}),
        })

    def test_retention_and_explicit_course_delete(self):
        chat = STUDENTS[0]
        self.member(chat)
        self.member(ADMIN, "organizer")
        course, ticket, rubric = self.course(exam=self.day - timedelta(days=6))
        attempt = self.assignment(course, ticket, rubric, chat, graded=True)
        self.assertEqual(purge_expired(self.db, self.storage, as_of=self.now)["scrubbed_answers"], 0)
        self.assertEqual(purge_expired(self.db, self.storage, as_of=self.now + timedelta(days=1))["scrubbed_answers"], 1)
        self.assertEqual(self.db.execute("SELECT body, result FROM attempts WHERE id = %s", (attempt,)).fetchone(),
                         {"body": None, "result": {"score": 1, "errorCount": 1}})
        self.assertEqual(purge_expired(self.db, self.storage, as_of=self.now + timedelta(days=24))["removed_courses"], 1)
        selected, selected_ticket, selected_rubric = self.course()
        self.assignment(selected, selected_ticket, selected_rubric, chat)
        menu_assignment = self.db.execute("SELECT id FROM assignments WHERE course_id = %s",
                                          (selected,)).fetchone()["id"]
        with self.db.cursor() as cursor:
            enqueue_delivery(cursor, "telegram_reply:900000011199:today", "telegram_reply", {
                "chat_id": chat, "text": "Выберите билет.",
                "reply_markup": portion_markup([{"id": menu_assignment, "ordinal": 1, "question": "Вопрос"}]),
                "courseIds": [str(selected)],
            })
            enqueue_delivery(cursor, "telegram_reply:900000011198:reply", "telegram_reply",
                             {"chat_id": chat, "text": "Другой ответ"})
        for user, status in [(chat, 403), (ADMIN, 200)]:
            with TestClient(app, base_url=ORIGIN) as client:
                login = client.post("/v1/auth/telegram", headers={"Origin": ORIGIN},
                                    json={"initData": signed_data(user, datetime.now(timezone.utc))})
                self.assertEqual(login.status_code, 200)
                headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrfToken"]}
                if user == ADMIN:
                    bad = client.request("DELETE", f"/v1/courses/{selected}", json={"confirmTitle": "Wrong"}, headers=headers)
                    self.assertEqual(bad.status_code, 400)
                deleted = client.request("DELETE", f"/v1/courses/{selected}",
                                         json={"confirmTitle": "Тестовый курс удаления"}, headers=headers)
                self.assertEqual(deleted.status_code, status, deleted.text)
        # The queued /today menu of the deleted course is not sent. Other replies stay queued.
        self.assertEqual([row["key"] for row in self.db.execute("""
            SELECT key FROM jobs WHERE key IN ('telegram_reply:900000011199:today', 'telegram_reply:900000011198:reply')
        """).fetchall()], ["telegram_reply:900000011198:reply"])
        # A backup taken before the deletion brings the course back. Replaying the ledger removes it again.
        self.db.execute("INSERT INTO courses (id, group_id, title) VALUES (%s, %s, 'Тестовый курс удаления')",
                        (selected, self.group))
        self.bind_test_ledger()
        self.assertEqual(replay_restored(self.db, self.ledger), 1)
        self.assertIsNone(self.db.execute("SELECT id FROM courses WHERE id = %s", (selected,)).fetchone())
        self.assertEqual(replay_restored(self.db, self.ledger), 0)

    def test_restore_refuses_a_ledger_that_does_not_cover_the_dump(self):
        key = "restored_test:ledger_check"
        self.addCleanup(self.db.execute, "DELETE FROM jobs WHERE key = %s", (key,))
        self.db.execute("INSERT INTO jobs (key, type, payload) VALUES (%s, 'deliver_grade', '{}')", (key,))
        # The worker's maintenance pairs the live database with its ledger.
        with closing(open_ledger(self.ledger)):
            pass
        self.db.execute("DELETE FROM privacy_ledger_binding")
        maintain(self.db, self.storage)
        identity = ledger_identity(self.ledger)
        self.assertEqual(self.db.execute("SELECT ledger_id FROM privacy_ledger_binding").fetchone()["ledger_id"],
                         identity)
        # A new server: init-ledger made an empty ledger, or a copy left a zero-length file.
        fresh = self.ledger.with_name("fresh.sqlite3")
        with closing(open_ledger(fresh)):
            pass
        empty = self.ledger.with_name("empty.sqlite3")
        empty.write_bytes(b"")
        for ledger in (fresh, empty):
            with self.subTest(ledger=ledger.name), self.assertRaises(LedgerMismatch):
                replay_restored(self.db, ledger)
        self.assertEqual(empty.read_bytes(), b"")
        # A dump made before the binding existed needs an explicit choice.
        self.db.execute("DELETE FROM privacy_ledger_binding")
        with self.assertRaises(LedgerMismatch):
            replay_restored(self.db, self.ledger)
        # Nothing changed before the refusal.
        self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE key = %s", (key,)).fetchone()["state"],
                         "queued")
        self.assertEqual(replay_restored(self.db, self.ledger, allow_unbound_ledger=True), 0)
        self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE key = %s", (key,)).fetchone()["state"], "done")
        # The accepted ledger is recorded, so the final run at cutover needs no flag.
        self.assertEqual(replay_restored(self.db, self.ledger), 0)
        with self.assertRaises(ValueError):
            database_url("postgresql://db/bilet", "bilet; DROP")

    def test_restore_connects_only_to_the_named_database(self):
        # A dbname query parameter overrides the URI path, so the name must replace it as a parameter.
        for url in ("postgresql://u:p@db:5432/bilet?sslmode=disable", "postgresql://u:p@db:5432/bilet?dbname=bilet"):
            with self.subTest(url=url):
                restored = conninfo_to_dict(database_url(url, "bilet_restore"))
                self.assertEqual((restored["dbname"], restored["host"], restored["user"]), ("bilet_restore", "db", "u"))
        self.assertEqual(conninfo_to_dict(database_url("postgresql://db/bilet?sslmode=disable", "x"))["sslmode"],
                         "disable")
        with self.assertRaises(ValueError):
            database_url("not a connection string", "bilet_restore")
        current = self.db.execute("SELECT current_database() AS name").fetchone()["name"]
        confirm_database(self.db, current)
        with self.assertRaises(WrongDatabase):
            confirm_database(self.db, current + "_restore")

    def test_course_is_kept_when_the_deletion_cannot_be_journaled(self):
        self.member(ADMIN, "organizer")
        course, _, _ = self.course()
        with TestClient(app, base_url=ORIGIN) as client, \
                patch("app.miniapp.routes.journal_course_deletion", side_effect=OSError("read-only volume")):
            login = client.post("/v1/auth/telegram", headers={"Origin": ORIGIN},
                                json={"initData": signed_data(ADMIN, datetime.now(timezone.utc))})
            headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrfToken"]}
            refused = client.request("DELETE", f"/v1/courses/{course}",
                                     json={"confirmTitle": "Тестовый курс удаления"}, headers=headers)
        self.assertEqual(refused.status_code, 503, refused.text)
        self.assertIsNotNone(self.db.execute("SELECT id FROM courses WHERE id = %s", (course,)).fetchone())

    def test_damaged_ledger_does_not_stop_retention(self):
        expired, _, _ = self.course(exam=self.day - timedelta(days=31))
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.write_bytes(b"not a SQLite database" * 100)
        self.assertEqual(ledger_status(self.ledger), "unreadable")
        with self.assertLogs("app.worker", level="ERROR") as logs:
            maintain(self.db, self.storage)
        self.assertIn("Deletion ledger unavailable", logs.output[0])
        self.assertIsNone(self.db.execute("SELECT id FROM courses WHERE id = %s", (expired,)).fetchone())
        # Restoration still refuses to run without a readable ledger.
        with self.assertRaises(sqlite3.DatabaseError):
            replay_restored(self.db, self.ledger)

    def test_ten_parallel_webhook_answers_record_visible_latencies(self):
        course, ticket, rubric = self.course()
        updates = []
        for chat in STUDENTS:
            self.member(chat)
            prompt = self.assignment(course, ticket, rubric, chat)
            updates.append({"update_id": next(self.counter), "message": {
                "chat": {"id": chat, "type": "private"}, "from": {"id": chat}, "text": "Синтетический ответ",
                "reply_to_message": {"message_id": prompt},
            }})
        stop = Event()
        model = Grader(FakeModel(GRADE))
        worker = Thread(target=run, args=(self.url, model, stop, self.bot), daemon=True)
        worker.start()
        try:
            gate = Barrier(len(updates))
            with TestClient(app, base_url=ORIGIN) as client, ThreadPoolExecutor(max_workers=len(updates)) as pool:
                def post(update):
                    gate.wait(timeout=5)
                    return client.post("/telegram/webhook", json=update,
                                       headers={"X-Telegram-Bot-Api-Secret-Token": "test-webhook"}).status_code

                self.assertEqual(list(pool.map(post, updates)), [200] * 10)
            until = monotonic() + 20
            while monotonic() < until:
                with self.db.cursor() as cursor:
                    sample = metrics(cursor)["delivery"]
                if sample["delivered"] == 10 and sample["acknowledged"] == 10:
                    break
                sleep(0.1)
            self.assertEqual((sample["submitted"], sample["acknowledged"], sample["delivered"]), (10, 10, 10), sample)
            with TestClient(app, base_url=ORIGIN) as client, ThreadPoolExecutor(max_workers=10) as pool:
                login = client.post("/v1/auth/telegram", headers={"Origin": ORIGIN},
                                    json={"initData": signed_data(STUDENTS[0], datetime.now(timezone.utc))})
                self.assertEqual(login.status_code, 200, login.text)
                gate = Barrier(10)

                def read_map(_):
                    gate.wait(timeout=5)
                    started = perf_counter()
                    response = client.get(f"/v1/courses/{course}/dashboard")
                    elapsed_ms = round((perf_counter() - started) * 1000)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["tickets"][0]["lastScore"], 5)
                    return elapsed_ms

                # For 10 observations, the nearest-rank 95th percentile is the maximum.
                map_p95 = max(pool.map(read_map, range(10)))
            print(f"Synthetic 10-answer P95: acknowledgement {sample['acknowledgement_p95_ms']} ms, "
                  f"grade delivery {sample['grade_delivery_p95_ms']} ms, dashboard {map_p95} ms")
        finally:
            stop.set()
            worker.join(timeout=6)
        self.assertFalse(worker.is_alive())

    def test_answer_is_acknowledged_while_a_broadcast_send_is_blocked(self):
        student = STUDENTS[0]
        self.member(student)
        course, ticket, rubric = self.course()
        prompt = self.assignment(course, ticket, rubric, student)
        group_day = self.db.execute("""
            INSERT INTO group_days (course_id, day, state, summary)
            VALUES (%s, %s, 'summarized', %s) RETURNING id
        """, (course, self.day, Jsonb({"responded": 0, "active": 1, "meanScore": None}))).fetchone()["id"]
        with self.db.cursor() as cursor:
            enqueue_delivery(cursor, "test-delayed-broadcast", "deliver_digest", {
                "courseId": str(course), "groupDayId": str(group_day), "chatId": CHAT,
                "day": self.day.isoformat(), "expiresAt": (self.now + timedelta(minutes=10)).isoformat(),
            })

        broadcast_started, release_broadcast, acknowledgement = Event(), Event(), Event()
        send = self.bot.send

        def slow_broadcast(payload):
            if payload["chat_id"] == CHAT:
                broadcast_started.set()
                release_broadcast.wait(timeout=12)
            message_id = send(payload)
            if payload["chat_id"] == student and payload["text"] == "Ответ принят, проверяем.":
                acknowledgement.set()
            return message_id

        self.bot.send = slow_broadcast
        stop = Event()
        worker = Thread(target=run, args=(self.url, None, stop, self.bot), daemon=True)
        worker.start()
        try:
            self.assertTrue(broadcast_started.wait(timeout=5))
            store_update(self.db, Update(update_id=next(self.counter), message={
                "chat": {"id": student, "type": "private"}, "from": {"id": student},
                "text": "Синтетический ответ", "reply_to_message": {"message_id": prompt},
            }))
            self.assertTrue(acknowledgement.wait(timeout=5), "Acknowledgement waited for the blocked broadcast")
        finally:
            stop.set()
            release_broadcast.set()
            worker.join(timeout=6)
        self.assertFalse(worker.is_alive())

    def test_answer_waits_for_an_inflight_prompt_receipt(self):
        self.check_answer_waits_for_an_inflight_prompt_receipt(replacement=False)

    def test_answer_waits_for_an_inflight_replacement_prompt_receipt(self):
        self.check_answer_waits_for_an_inflight_prompt_receipt(replacement=True)

    def check_answer_waits_for_an_inflight_prompt_receipt(self, *, replacement):
        student = STUDENTS[0]
        self.member(student)
        course, ticket, rubric = self.course()
        self.assignment(course, ticket, rubric, student)
        assignment = self.db.execute("""
            UPDATE assignments SET dm_message_id = CASE WHEN %s THEN dm_message_id END
            WHERE course_id = %s RETURNING id
        """, (replacement, course)).fetchone()["id"]
        prompt_key = f"telegram_prompt:{assignment}"
        self.addCleanup(self.db.execute, "DELETE FROM jobs WHERE key = %s", (prompt_key,))
        with self.db.cursor() as cursor:
            enqueue_delivery(cursor, prompt_key, "telegram_prompt", {"assignmentId": str(assignment)})

        prompt_shown, release_prompt, acknowledgement = Event(), Event(), Event()
        send = self.bot.send
        prompt_message_id = 745

        def delayed_prompt_receipt(payload):
            if payload.get("reply_markup", {}).get("force_reply"):
                prompt_shown.set()
                release_prompt.wait(timeout=12)
                return prompt_message_id
            message_id = send(payload)
            if payload["text"] == "Ответ принят, проверяем.":
                acknowledgement.set()
            return message_id

        self.bot.send = delayed_prompt_receipt
        stop = Event()
        worker = Thread(target=run, args=(self.url, None, stop, self.bot), daemon=True)
        worker.start()
        try:
            self.assertTrue(prompt_shown.wait(timeout=5))
            update_id = next(self.counter)
            store_update(self.db, Update(update_id=update_id, message={
                "chat": {"type": "private", "id": student}, "from": {"id": student},
                "text": "Ответ на новый билет", "reply_to_message": {"message_id": prompt_message_id},
            }))
            until = monotonic() + 5
            deferred = False
            while monotonic() < until:
                row = self.db.execute("""
                    SELECT j.run_at > u.received_at AS deferred FROM jobs AS j
                    JOIN telegram_updates AS u ON u.update_id = %s WHERE j.key = %s
                """, (update_id, f"telegram_update:{update_id}")).fetchone()
                if row["deferred"]:
                    deferred = True
                    break
                sleep(0.05)
            self.assertTrue(deferred, "Unmatched reply was processed before the prompt receipt")
            release_prompt.set()
            self.assertTrue(acknowledgement.wait(timeout=5), "The deferred reply was not accepted")
        finally:
            stop.set()
            release_prompt.set()
            worker.join(timeout=6)
        self.assertFalse(worker.is_alive())
