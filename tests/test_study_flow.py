import os
import unittest
from datetime import datetime, timedelta, timezone
from itertools import count
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.ai.client import ModelError
from app.ai.grading import Grader
from app.ai.jobs import handle_grade_job
from app.queue import claim_job, enqueue_delivery
from app.telegram.api import TelegramError
from app.telegram.jobs import TELEGRAM_JOB_TYPES, handle_reply_job, handle_update_job
from app.telegram.webhook import Update, store_update
from test_grading import FakeModel
from test_worker import COURSE, STUDENT


STUDENT_CHAT = 900000000002
OTHER_CHAT = 900000000001
GROUP_CHAT = -1009000000001


class FakeTelegram:
    username = "bilet_test_bot"

    def __init__(self):
        self.messages = []
        self.callbacks = []
        self.fail = False

    def send(self, payload):
        if self.fail:
            raise TelegramError()
        self.messages.append(payload)
        return len(self.messages)

    def answer_callback(self, payload):
        self.callbacks.append(payload)


@unittest.skipUnless(os.getenv("BILET_TEST_DATABASE_URL"), "Requires a seeded test PostgreSQL")
class StudyFlowTests(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(os.environ["BILET_TEST_DATABASE_URL"], autocommit=True, row_factory=dict_row)
        self.addCleanup(self.db.close)
        self.bot = FakeTelegram()
        self.sequence = count(900000002000)
        self.claimed = []
        self.previous_chat = self.db.execute(
            "SELECT dm_chat_id FROM users WHERE id = %s", (STUDENT,)
        ).fetchone()["dm_chat_id"]
        self.addCleanup(self.clean_fixture)
        self.day = self.db.execute("""
            SELECT (statement_timestamp() AT TIME ZONE timezone)::date AS day
            FROM courses WHERE id = %s
        """, (COURSE,)).fetchone()["day"]
        self.db.execute("UPDATE users SET dm_chat_id = %s WHERE id = %s", (STUDENT_CHAT, STUDENT))
        self.group_day = self.db.execute("""
            INSERT INTO group_days (course_id, day, ticket_id, state)
            SELECT course_id, %s, id, 'open' FROM tickets WHERE course_id = %s AND ordinal = 1
            RETURNING id
        """, (self.day, COURSE)).fetchone()["id"]

    def clean_fixture(self):
        self.db.execute("DELETE FROM jobs WHERE id = ANY (%s) OR key LIKE 'test-study-%%'", (self.claimed,))
        self.db.execute("""
            DELETE FROM jobs WHERE payload->>'attemptId' IN (
                SELECT id::text FROM attempts WHERE telegram_update_id BETWEEN 900000002000 AND 900000002099
            )
        """)
        self.db.execute("DELETE FROM telegram_updates WHERE update_id BETWEEN 900000002000 AND 900000002099")
        self.db.execute("DELETE FROM assignments WHERE course_id = %s AND day = %s", (COURSE, self.day))
        self.db.execute("DELETE FROM daily_portions WHERE course_id = %s AND day = %s", (COURSE, self.day))
        self.db.execute("DELETE FROM group_days WHERE course_id = %s AND day = %s", (COURSE, self.day))
        self.db.execute("UPDATE users SET dm_chat_id = %s WHERE id = %s", (self.previous_chat, STUDENT))

    def claim(self, types):
        job = claim_job(self.db, types, 60)
        if job is not None:
            self.claimed.append(job.id)
        return job

    def send_all(self):
        delivery = tuple(kind for kind in TELEGRAM_JOB_TYPES if kind != "telegram_update")
        while job := self.claim(delivery):
            handle_reply_job(self.db, job, self.bot)

    def update(self, **payload):
        update = Update(update_id=next(self.sequence), **payload)
        store_update(self.db, update)
        store_update(self.db, update)
        self.assertEqual(handle_update_job(self.db, self.claim(("telegram_update",)), self.bot), "done")
        self.assertIsNone(self.claim(("telegram_update",)))
        self.send_all()

    def message(self, chat, text, reply_id=None):
        payload = {"chat": {"type": "private", "id": chat}, "from": {"id": chat}, "text": text}
        if reply_id is not None:
            payload["reply_to_message"] = {"message_id": reply_id}
        self.update(message=payload)

    def callback(self, chat, data):
        self.update(callback_query={
            "id": "case", "from": {"id": chat}, "data": data,
            "message": {"chat": {"type": "private", "id": chat}},
        })

    def scheduled(self, kind, *, expired=False, **extra):
        expires = datetime.now(timezone.utc) + timedelta(seconds=-30 if expired else 180)
        with self.db.cursor() as cursor:
            enqueue_delivery(cursor, f"test-study-{kind}-{expired}", kind, {
                "courseId": str(COURSE), "groupDayId": str(self.group_day), "day": self.day.isoformat(),
                "chatId": GROUP_CHAT, "expiresAt": expires.isoformat(), **extra,
            })

    def test_reply_to_an_earlier_prompt_copy_is_accepted(self):
        self.message(STUDENT_CHAT, "/today")
        choice = self.bot.messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.callback(STUDENT_CHAT, choice)
        first = self.bot.messages[-1]
        first_id = len(self.bot.messages)
        self.assertTrue(first["reply_markup"]["force_reply"])
        # Reopening sends a new copy, and only its message ID is stored.
        self.callback(STUDENT_CHAT, choice)
        self.assertNotEqual(len(self.bot.messages), first_id)
        chosen = choice.removeprefix("ticket:")
        stored = self.db.execute("SELECT dm_message_id FROM assignments WHERE id = %s", (chosen,)).fetchone()
        self.assertEqual(stored["dm_message_id"], len(self.bot.messages))

        def answer(author, text, sent_at=None):
            sent_at = sent_at or datetime.now(timezone.utc)
            self.update(message={
                "chat": {"type": "private", "id": STUDENT_CHAT}, "from": {"id": STUDENT_CHAT}, "text": text,
                "reply_to_message": {"message_id": first_id, "from": author, "text": first["text"],
                                     "date": int(sent_at.timestamp())},
            })

        bot = {"id": 1, "is_bot": True, "username": FakeTelegram.username}
        # A quote of the same text by the student is not a bot prompt.
        answer({"id": STUDENT_CHAT, "is_bot": False}, "Ответ на собственную цитату")
        self.assertIn("Задание недоступно", self.bot.messages[-1]["text"])
        # A prompt for the same ticket from an earlier day does not answer today's assignment.
        answer(bot, "Вчерашний ответ", datetime.now(timezone.utc) - timedelta(days=1))
        self.assertIn("Задание недоступно", self.bot.messages[-1]["text"])
        answer(bot, "Ключ однозначно определяет строку.")
        attempt = self.db.execute("""
            SELECT p.body, a.state FROM attempts AS p JOIN assignments AS a ON a.id = p.assignment_id
            WHERE a.id = %s
        """, (chosen,)).fetchone()
        self.assertEqual(attempt, {"body": "Ключ однозначно определяет строку.", "state": "answered"})

    def test_promotion_disables_previously_issued_tickets(self):
        self.message(STUDENT_CHAT, "/today")
        choice = self.bot.messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        assignment_id = choice.removeprefix("ticket:")
        self.callback(STUDENT_CHAT, choice)
        earlier_id = len(self.bot.messages)
        prompt_text = self.bot.messages[-1]["text"]
        sent_at = int(datetime.now(timezone.utc).timestamp())
        self.callback(STUDENT_CHAT, choice)
        assignment = self.db.execute("SELECT member_id, dm_message_id FROM assignments WHERE id = %s",
                                     (assignment_id,)).fetchone()
        with self.db.cursor() as cursor:
            enqueue_delivery(cursor, "test-study-prompt-before-promotion", "telegram_prompt",
                             {"assignmentId": assignment_id})
        member = assignment["member_id"]
        self.addCleanup(self.db.execute, "UPDATE memberships SET role = 'student' WHERE id = %s", (member,))
        self.db.execute("UPDATE memberships SET role = 'teacher' WHERE id = %s", (member,))

        offset = len(self.bot.messages)
        self.send_all()
        self.callback(STUDENT_CHAT, choice)
        self.assertEqual(len(self.bot.messages), offset)
        self.assertIn("недоступен", self.bot.callbacks[-1]["text"])
        self.message(STUDENT_CHAT, "/today")
        self.assertEqual(self.bot.messages[-1]["text"], "На сегодня пока нет доступных билетов.")
        for message_id in (assignment["dm_message_id"], earlier_id):
            with self.subTest(message_id=message_id):
                self.update(message={
                    "chat": {"type": "private", "id": STUDENT_CHAT}, "from": {"id": STUDENT_CHAT},
                    "text": "Первичный ключ уникален.",
                    "reply_to_message": {"message_id": message_id, "from": {"id": 1, "is_bot": True},
                                         "text": prompt_text, "date": sent_at},
                })
                self.assertIn("Задание недоступно", self.bot.messages[-1]["text"])
        self.assertIsNone(self.db.execute("SELECT id FROM attempts WHERE assignment_id = %s",
                                          (assignment_id,)).fetchone())

    def rank_opt_in(self):
        return self.db.execute("SELECT rank_opt_in FROM memberships WHERE user_id = %s", (STUDENT,)).fetchone()["rank_opt_in"]

    def test_rating_off_also_covers_groups_the_student_left(self):
        # The student left the group with the rating on. Returning through the group link keeps the flag,
        # so a refusal sent meanwhile must clear it.
        self.db.execute("UPDATE memberships SET rank_opt_in = true, state = 'removed' WHERE user_id = %s", (STUDENT,))
        self.addCleanup(self.db.execute, "UPDATE memberships SET rank_opt_in = false, state = 'active' WHERE user_id = %s",
                        (STUDENT,))
        self.message(STUDENT_CHAT, "/rating off")
        self.assertIn("скрыт", self.bot.messages[-1]["text"])
        self.assertFalse(self.rank_opt_in())
        # Consent is given only in groups the student is in.
        self.message(STUDENT_CHAT, "/rating on")
        self.assertIn("Сначала подключитесь", self.bot.messages[-1]["text"])
        self.assertFalse(self.rank_opt_in())

    def test_private_command_with_any_bot_name_is_handled_without_a_bot_lookup(self):
        class Offline(FakeTelegram):
            @property
            def username(self):
                # A failed lookup used to postpone the command, so a later /rating off could run first.
                raise TelegramError()

        self.bot = Offline()
        self.addCleanup(self.db.execute, "UPDATE memberships SET rank_opt_in = false WHERE user_id = %s", (STUDENT,))
        self.message(STUDENT_CHAT, "/rating@another_bot on")
        self.assertIn("может появиться", self.bot.messages[-1]["text"])
        self.assertTrue(self.rank_opt_in())
        self.message(STUDENT_CHAT, "/rating@bilet_test_bot off")
        self.assertFalse(self.rank_opt_in())

    def test_a_rating_command_retried_after_a_later_one_does_not_undo_it(self):
        self.addCleanup(self.db.execute, "UPDATE memberships SET rank_opt_in = false WHERE user_id = %s", (STUDENT,))
        earlier = Update(update_id=next(self.sequence), message={
            "chat": {"type": "private", "id": STUDENT_CHAT}, "from": {"id": STUDENT_CHAT}, "text": "/rating on",
        })
        store_update(self.db, earlier)
        # The worker stops while handling /rating on, and the student sends /rating off meanwhile.
        stalled = self.claim(("telegram_update",))
        self.message(STUDENT_CHAT, "/rating off")
        self.assertIn("скрыт", self.bot.messages[-1]["text"])
        # The lease of the stalled command expires and it runs again after the later one.
        self.db.execute("UPDATE jobs SET lease_until = clock_timestamp() - interval '1 second' WHERE id = %s",
                        (stalled.id,))
        retried = self.claim(("telegram_update",))
        self.assertEqual(retried.id, stalled.id)
        self.assertEqual(handle_update_job(self.db, retried, self.bot), "done")
        self.send_all()
        self.assertIn("более поздней командой", self.bot.messages[-1]["text"])
        self.assertFalse(self.rank_opt_in())

    def test_a_later_rating_on_keeps_consent_out_of_groups_the_student_left(self):
        left = self.db.execute("""
            INSERT INTO study_groups (telegram_chat_id, title) VALUES (-1009000002099, 'Прежняя группа') RETURNING id
        """).fetchone()["id"]
        self.addCleanup(self.db.execute, "DELETE FROM study_groups WHERE id = %s", (left,))
        self.addCleanup(self.db.execute, "UPDATE memberships SET rank_opt_in = false WHERE user_id = %s", (STUDENT,))
        self.db.execute("""
            INSERT INTO memberships (group_id, user_id, role, alias, state, rank_opt_in)
            VALUES (%s, %s, 'student', 'Прежний участник', 'removed', true)
        """, (left, STUDENT))
        earlier = Update(update_id=next(self.sequence), message={
            "chat": {"type": "private", "id": STUDENT_CHAT}, "from": {"id": STUDENT_CHAT}, "text": "/rating off",
        })
        store_update(self.db, earlier)
        # /rating off stalls, /rating on runs, and then the stale refusal is skipped.
        stalled = self.claim(("telegram_update",))
        self.message(STUDENT_CHAT, "/rating on")
        self.db.execute("UPDATE jobs SET lease_until = clock_timestamp() - interval '1 second' WHERE id = %s",
                        (stalled.id,))
        self.assertEqual(handle_update_job(self.db, self.claim(("telegram_update",)), self.bot), "done")
        self.send_all()
        self.assertIn("более поздней командой", self.bot.messages[-1]["text"])
        flags = {row["state"]: row["rank_opt_in"] for row in self.db.execute(
            "SELECT state, rank_opt_in FROM memberships WHERE user_id = %s", (STUDENT,)).fetchall()}
        # The latest command gives consent in the current group only. The group the student left stays without it.
        self.assertEqual(flags, {"active": True, "removed": False})

    def test_answer_and_result_recovery(self):
        self.message(STUDENT_CHAT, "/rating on")
        self.assertIn("может появиться", self.bot.messages[-1]["text"])
        self.message(STUDENT_CHAT, "/rating off")
        self.assertIn("скрыт", self.bot.messages[-1]["text"])
        self.scheduled("deliver_morning")
        self.send_all()
        self.assertEqual(self.bot.messages[-1]["chat_id"], GROUP_CHAT)
        self.assertEqual(self.bot.messages[-1]["reply_markup"]["inline_keyboard"][0][0]["text"], "Ответить")

        self.message(STUDENT_CHAT, "/today")
        choice = self.bot.messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        assignment = self.db.execute("""
            SELECT id, member_id FROM assignments WHERE course_id = %s AND day = %s
        """, (COURSE, self.day)).fetchone()
        self.scheduled("deliver_daily_portion", chatId=STUDENT_CHAT,
                       assignmentId=str(assignment["id"]), memberId=str(assignment["member_id"]))
        self.send_all()
        self.assertEqual(self.bot.messages[-1]["chat_id"], STUDENT_CHAT)
        self.assertEqual(self.bot.messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"], choice)
        self.callback(OTHER_CHAT, choice)
        self.assertIn("недоступен", self.bot.callbacks[-1]["text"])
        self.callback(STUDENT_CHAT, choice)
        self.assertIs(self.bot.messages[-1]["reply_markup"]["force_reply"], True)
        prompt_id = self.db.execute("""
            SELECT dm_message_id FROM assignments WHERE course_id = %s AND day = %s
        """, (COURSE, self.day)).fetchone()["dm_message_id"]
        self.assertIsNotNone(prompt_id)

        self.message(OTHER_CHAT, "Попытка за другого", prompt_id)
        self.message(STUDENT_CHAT, " Первичный ключ уникален. ", prompt_id)
        self.assertIn("принят", self.bot.messages[-1]["text"])
        self.message(STUDENT_CHAT, "Второй ответ", prompt_id)
        self.assertIn("уже принят", self.bot.messages[-1]["text"])
        attempts = self.db.execute("""
            SELECT p.id, p.body FROM attempts AS p JOIN assignments AS a ON a.id = p.assignment_id
            WHERE a.course_id = %s AND a.day = %s
        """, (COURSE, self.day)).fetchall()
        self.assertEqual([row["body"] for row in attempts], ["Первичный ключ уникален."])
        self.db.execute("UPDATE jobs SET run_at = statement_timestamp() WHERE key = %s",
                        (f"deliver_grade_delay:{attempts[0]['id']}",))
        self.send_all()
        self.assertIn("задерживается", self.bot.messages[-1]["text"])

        grade = self.claim(("grade",))
        self.assertIsNone(self.claim(("grade",)))
        failed = Grader(FakeModel(ModelError("MODEL_FAILURE", retryable=False)))
        self.assertEqual(handle_grade_job(self.db, grade.id, grade.lease_until, failed), "failed")
        self.send_all()
        retry = self.bot.messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.callback(OTHER_CHAT, retry)
        self.assertIsNone(self.claim(("grade",)))
        self.callback(STUDENT_CHAT, retry)
        grade = self.claim(("grade",))
        model = Grader(FakeModel('{"coveredIds":["p2"],"missingIds":["p1","p3"],"errors":[],"feedback":"Разбор"}'))
        self.assertEqual(handle_grade_job(self.db, grade.id, grade.lease_until, model), "done")
        outcome = self.claim(("deliver_grade",))
        self.bot.fail = True
        self.assertEqual(handle_reply_job(self.db, outcome, self.bot), "delivery_unknown")
        self.bot.fail = False
        self.message(STUDENT_CHAT, "/today")
        self.assertIn("Оценка 2/5", self.bot.messages[-1]["text"])
        self.assertIn("Эталон", self.bot.messages[-1]["text"])
        self.assertEqual(self.bot.messages[-1]["chat_id"], STUDENT_CHAT)

    def test_can_request_the_ticket_again_after_the_prompt_is_deleted(self):
        self.message(STUDENT_CHAT, "/today")
        choice = self.bot.messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.callback(STUDENT_CHAT, choice)
        assignment_id = self.db.execute("""
            SELECT id FROM assignments WHERE course_id = %s AND day = %s
        """, (COURSE, self.day)).fetchone()["id"]
        original_id = len(self.bot.messages)
        original_prompt = self.bot.messages[-1]

        self.bot.fail = True
        self.callback(STUDENT_CHAT, choice)
        self.assertEqual(self.db.execute(
            "SELECT dm_message_id FROM assignments WHERE id = %s", (assignment_id,)
        ).fetchone()["dm_message_id"], original_id)

        self.bot.fail = False
        self.callback(STUDENT_CHAT, choice)
        replacement_id = len(self.bot.messages)
        self.assertGreater(replacement_id, original_id)
        self.assertEqual(self.bot.messages[-1], original_prompt)
        self.message(STUDENT_CHAT, "Ответ на повторно открытый билет", replacement_id)
        self.assertIn("принят", self.bot.messages[-1]["text"])

    @patch.dict("os.environ", {"MINI_APP_URL": "https://study.example.org/app/?theme=light"})
    def test_move_to_next_ticket_and_open_course_map_after_portion(self):
        self.db.execute("""
            INSERT INTO assignments (course_id, group_id, member_id, day, ticket_id, rubric_id, kind, state)
            SELECT c.id, c.group_id, m.id, %s, t.id, t.approved_rubric_id, 'daily', 'open'
            FROM courses AS c JOIN tickets AS t ON t.course_id = c.id
            JOIN memberships AS m ON m.group_id = c.group_id AND m.user_id = %s
            WHERE c.id = %s AND t.ordinal IN (1, 2)
        """, (self.day, STUDENT, COURSE))
        # A ticket revoked by complaints must not keep the portion from finishing.
        self.db.execute("""
            INSERT INTO assignments (course_id, group_id, member_id, day, ticket_id, rubric_id, kind, state)
            SELECT c.id, c.group_id, m.id, %s, t.id, t.approved_rubric_id, 'daily', 'revoked'
            FROM courses AS c JOIN tickets AS t ON t.course_id = c.id
            JOIN memberships AS m ON m.group_id = c.group_id AND m.user_id = %s
            WHERE c.id = %s AND t.ordinal = 3
        """, (self.day, STUDENT, COURSE))
        self.message(STUDENT_CHAT, "/today")
        first, second = [row[0]["callback_data"] for row in self.bot.messages[-1]["reply_markup"]["inline_keyboard"]]
        self.callback(STUDENT_CHAT, first)
        grader = Grader(FakeModel('{"coveredIds":["p2"],"missingIds":["p1","p3"],"errors":[],"feedback":"Разбор"}'))

        def submit():
            self.assertTrue(self.bot.messages[-1]["reply_markup"]["force_reply"])
            self.message(STUDENT_CHAT, "Тестовый ответ", len(self.bot.messages))
            job = self.claim(("grade",))
            self.assertEqual(handle_grade_job(self.db, job.id, job.lease_until, grader), "done")
            self.send_all()
            outcome = self.bot.messages[-1]
            self.assertIn("Оценка", outcome["text"])
            self.assertIn("reply_markup", outcome)
            return outcome

        first_grade = submit()
        self.assertNotIn("На сегодня всё", first_grade["text"])
        next_button = first_grade["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(next_button, {"text": "Следующий билет", "callback_data": second})
        self.callback(OTHER_CHAT, next_button["callback_data"])
        self.assertIn("недоступен", self.bot.callbacks[-1]["text"])
        self.callback(STUDENT_CHAT, next_button["callback_data"])
        self.assertIn("Билет 2", self.bot.messages[-1]["text"])

        final_grade = submit()
        self.assertIn("На сегодня всё", final_grade["text"])
        map_button = final_grade["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(map_button["text"], "Моя карта")
        self.assertEqual(parse_qs(urlsplit(map_button["web_app"]["url"]).query),
                         {"theme": ["light"], "course": [str(COURSE)]})
        # The completion reached the student, so /today recovers the grades without repeating it.
        offset = len(self.bot.messages)
        self.message(STUDENT_CHAT, "/today")
        recovered = self.bot.messages[offset:]
        self.assertEqual(sum("Оценка" in msg["text"] for msg in recovered), 2)
        self.assertEqual(sum("На сегодня всё" in msg["text"] for msg in recovered), 0)
        # When the last grade was never delivered, recovering it shows the completion once.
        self.db.execute("""
            UPDATE attempts SET delivered_at = NULL WHERE id = (
                SELECT p.id FROM attempts AS p JOIN assignments AS a ON a.id = p.assignment_id
                WHERE a.course_id = %s AND a.day = %s ORDER BY p.submitted_at DESC, p.id DESC LIMIT 1
            )
        """, (COURSE, self.day))
        offset = len(self.bot.messages)
        self.message(STUDENT_CHAT, "/today")
        self.assertEqual(sum("На сегодня всё" in msg["text"] for msg in self.bot.messages[offset:]), 1)

    def test_today_without_tickets_explains_and_recovers_only_a_recent_grade(self):
        # No group day today, so the student has no tickets. Yesterday's answer was graded an hour ago.
        self.db.execute("DELETE FROM group_days WHERE id = %s", (self.group_day,))
        yesterday = self.day - timedelta(days=1)
        self.addCleanup(self.db.execute, "DELETE FROM assignments WHERE course_id = %s AND day = %s",
                        (COURSE, yesterday))
        attempt = self.db.execute("""
            WITH assignment AS (
                INSERT INTO assignments (course_id, group_id, member_id, day, ticket_id, rubric_id, kind, state)
                SELECT c.id, c.group_id, m.id, %s, t.id, t.approved_rubric_id, 'daily', 'answered'
                FROM courses AS c JOIN tickets AS t ON t.course_id = c.id
                JOIN memberships AS m ON m.group_id = c.group_id AND m.user_id = %s
                WHERE c.id = %s AND t.ordinal = 1 RETURNING id
            )
            INSERT INTO attempts (assignment_id, telegram_update_id, body, status, result, submitted_at, graded_at)
            SELECT id, %s, 'Вчерашний ответ', 'graded', %s, now() - interval '2 hours', now() - interval '1 hour'
            FROM assignment RETURNING id
        """, (yesterday, STUDENT, COURSE, next(self.sequence),
              Jsonb({"score": 4, "coveredIds": ["p1", "p2"], "missingIds": ["p3"], "errors": [],
                     "feedback": "Разбор"}))).fetchone()["id"]

        self.message(STUDENT_CHAT, "/today")
        texts = [message["text"] for message in self.bot.messages]
        self.assertIn("На сегодня пока нет доступных билетов. Последний результат пришлю отдельным сообщением.",
                      texts)
        self.assertTrue(any("Оценка 4/5" in text for text in texts))

        # Once the appeal window has passed, the old grade stays in the Mini App.
        self.db.execute("UPDATE attempts SET submitted_at = now() - interval '3 days', "
                        "graded_at = now() - interval '3 days' WHERE id = %s", (attempt,))
        offset = len(self.bot.messages)
        self.message(STUDENT_CHAT, "/today")
        self.assertEqual([message["text"] for message in self.bot.messages[offset:]],
                         ["На сегодня пока нет доступных билетов."])

    def test_expired_post_and_group_summary(self):
        self.scheduled("deliver_morning", expired=True)
        self.send_all()
        self.assertFalse(self.bot.messages)
        self.scheduled("deliver_morning")
        self.bot.fail = True
        morning = self.claim(("deliver_morning",))
        self.assertEqual(handle_reply_job(self.db, morning, self.bot), "delivery_unknown")
        self.assertIsNone(self.claim(("deliver_morning",)))
        self.bot.fail = False
        self.db.execute("UPDATE group_days SET summary = %s WHERE id = %s",
                        (Jsonb({"active": 2, "responded": 1, "graded": 1, "meanScore": 4}), self.group_day))
        self.scheduled("deliver_digest")
        self.send_all()
        self.assertEqual(self.bot.messages[-1]["chat_id"], GROUP_CHAT)
        self.assertIn("1 из 2", self.bot.messages[-1]["text"])
        self.assertIn("4/5", self.bot.messages[-1]["text"])
