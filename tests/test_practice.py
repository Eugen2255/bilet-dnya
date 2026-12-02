import json
import os
import unittest
from datetime import date, datetime, time, timedelta, timezone
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.practice import (
    TicketProgress, ensure_portion, issue_repeat, plan_portion, reconsider_personal_repeat, remember_weak_attempt,
    study_day_count,
)
from app.progress import read_dashboard
from app.queue import claim_job
from app.schedule import day_window, handle_schedule_job, open_day, save_digest, schedule_courses
from app.telegram.delivery import format_digest
from test_worker import COURSE


FIRST = date(2035, 1, 1)
FRIDAY = FIRST + timedelta(days=(5 - FIRST.isoweekday()) % 7)
WEEKDAYS = [1, 2, 3, 4, 5]


class PortionTests(unittest.TestCase):
    def test_target_limit_priority_and_unavailable_forecast(self):
        tickets = [TicketProgress(UUID(int=i), i, UUID(int=i + 100), 0) for i in range(1, 61)]
        lesson = plan_portion(tickets, [], tickets[10].id, 30)
        self.assertEqual((lesson.target, len(lesson.tickets), lesson.projected_missing), (4, 4, 0))
        self.assertEqual(lesson.tickets[0].id, tickets[10].id)
        self.assertEqual(study_day_count(FRIDAY, FRIDAY + timedelta(days=7), WEEKDAYS), 5)

        blocked = TicketProgress(tickets[0].id, 1, None, 0)
        plan = plan_portion([blocked, *tickets[1:]], [tickets[-1].id, blocked.id], tickets[10].id, 1)
        self.assertEqual((plan.target, len(plan.tickets), plan.projected_missing), (120, 8, 112))
        self.assertEqual(plan.tickets[0].id, tickets[-1].id)
        self.assertNotIn(blocked, plan.tickets)

        complete = TicketProgress(tickets[0].id, 1, tickets[0].rubric_id, 2)
        self.assertEqual(plan_portion([complete], [], complete.id, 1).tickets, ())
        self.assertEqual(plan_portion([complete], [complete.id], complete.id, 1).tickets, (complete,))


@unittest.skipUnless(os.getenv("BILET_TEST_DATABASE_URL"), "Requires a seeded test PostgreSQL")
class PracticeIntegrationTests(unittest.TestCase):
    def test_repeat_chain_late_user_snapshot_and_exam(self):
        with psycopg.connect(os.environ["BILET_TEST_DATABASE_URL"], autocommit=True, row_factory=dict_row) as db:
            with db.transaction(force_rollback=True), db.cursor() as cursor:
                exam = FRIDAY + timedelta(days=28)
                cursor.execute("""
                    UPDATE courses SET exam_date = %s, timezone = 'UTC', weekdays = %s::smallint[]
                    WHERE id = %s
                """, (exam, WEEKDAYS, COURSE))
                course = cursor.execute("""
                    SELECT c.*, g.telegram_chat_id FROM courses AS c JOIN study_groups AS g ON g.id = c.group_id
                    WHERE c.id = %s
                """, (COURSE,)).fetchone()
                existing = cursor.execute("""
                    SELECT id FROM memberships WHERE group_id = %s AND role = 'student'
                """, (course["group_id"],)).fetchone()["id"]
                middle = [self.add_student(cursor, course, i) for i in (61, 62)]
                cutoff = datetime.combine(FRIDAY, time(20), timezone.utc)
                result = open_day(cursor, course, FRIDAY, cutoff)
                self.assertEqual(result["assignments"], 3)

                late = self.add_student(cursor, course, 63)
                common = cursor.execute("SELECT ticket_id FROM group_days WHERE course_id = %s AND day = %s",
                                        (COURSE, FRIDAY)).fetchone()["ticket_id"]
                plan = ensure_portion(cursor, course, late, FRIDAY, common)
                self.assertEqual(plan, ensure_portion(cursor, course, late, FRIDAY, common))
                self.assertEqual((plan["daily_target"], plan["assigned_count"]), (1, 1))
                for member, uid in zip([existing, *middle, late], range(900000003001, 900000003005), strict=True):
                    is_late = member == late
                    answered_at = cutoff + timedelta(seconds=1 if is_late else -1)
                    attempt = cursor.execute("""
                        INSERT INTO attempts (assignment_id, telegram_update_id, body, status, result,
                            submitted_at, graded_at)
                        SELECT id, %s, 'Личный текст', 'graded', %s, %s, %s FROM assignments
                        WHERE course_id = %s AND member_id = %s AND day = %s RETURNING id
                    """, (uid, Jsonb({"score": 5 if is_late else 2, "missingIds": ["p1"], "errors": ["Личный фрагмент"]}),
                          answered_at, answered_at, COURSE, member, FRIDAY)).fetchone()["id"]
                    if member == existing:
                        remember_weak_attempt(cursor, attempt)
                        remember_weak_attempt(cursor, attempt)
                cursor.execute("UPDATE memberships SET rank_opt_in = true WHERE id = %s", (middle[0],))

                save_digest(cursor, course, FRIDAY, cutoff, None)
                day = cursor.execute("SELECT summary FROM group_days WHERE course_id = %s AND day = %s",
                                     (COURSE, FRIDAY)).fetchone()
                summary = day["summary"]
                self.assertEqual((summary["active"], summary["responded"], summary["meanScore"]), (4, 3, 2))
                self.assertEqual(summary["weakTickets"], [{"id": str(common), "count": 3, "mean": 2.0}])
                self.assertEqual(summary["topics"][0]["factualErrorCount"], 3)
                self.assertNotIn("Личный", json.dumps(summary["topics"], ensure_ascii=False))
                self.assertEqual([r["memberId"] for r in summary["rating"]], [str(middle[0])])
                self.assertIn("Тест-61", format_digest(summary, {str(middle[0])}))
                self.assertNotIn("Тест-61", format_digest(summary, set()))
                self.assertEqual(save_digest(cursor, course, FRIDAY, cutoff + timedelta(minutes=1), None),
                                 {"skipped": "already_summarized"})

                late_map = read_dashboard(cursor, COURSE, late, cutoff + timedelta(minutes=1))
                self.assertEqual((late_map["tickets"][0]["passes"], late_map["tickets"][0]["lastScore"]), (1, 5))
                self.assertNotIn("group", late_map)
                self.assertIsNone(read_dashboard(cursor, COURSE, UUID(int=0), cutoff))
                organizer = cursor.execute("""
                    SELECT id FROM memberships WHERE group_id = %s AND role = 'organizer' AND state = 'active'
                """, (course["group_id"],)).fetchone()["id"]
                # On a later date the editor still sees the weak ticket from each student's latest answer.
                later = read_dashboard(cursor, COURSE, organizer, cutoff + timedelta(days=3))
                self.assertEqual(later["group"]["responded"], 0)
                self.assertEqual(later["group"]["weakTickets"], [{"id": str(common), "count": 4, "mean": 2.75}])
                previous = cursor.execute("SELECT summary FROM group_days WHERE course_id = %s AND day = %s",
                                          (COURSE, FRIDAY)).fetchone()["summary"]
                self.assertEqual(previous, summary)

                monday = FRIDAY + timedelta(days=3)
                tuesday = monday + timedelta(days=1)
                pending = cursor.execute("""
                    SELECT due_day, step FROM repeats WHERE course_id = %s AND state = 'pending'
                """, (COURSE,)).fetchall()
                self.assertEqual(pending, [{"due_day": monday, "step": 1}] * 2)
                open_day(cursor, course, tuesday, cutoff + timedelta(days=4))
                second = cursor.execute("""
                    SELECT due_day, step FROM repeats WHERE course_id = %s AND state = 'pending'
                """, (COURSE,)).fetchall()
                self.assertEqual(second, [{"due_day": tuesday + timedelta(days=7), "step": 2}] * 2)
                repeated = cursor.execute("""
                    SELECT a.kind, d.ticket_id FROM assignments AS a JOIN group_days AS d
                        ON a.course_id = d.course_id AND a.day = d.day
                    WHERE a.course_id = %s AND a.member_id = %s AND a.day = %s AND a.ticket_id = %s
                """, (COURSE, existing, tuesday, common)).fetchone()
                self.assertEqual(repeated, {"kind": "repeat", "ticket_id": common})
                self.assertIsNone(day_window(course, exam, ZoneInfo("UTC")))
                self.assertIsNone(ensure_portion(cursor, course, existing, exam, common))
                zone = ZoneInfo("Asia/Novosibirsk")
                cursor.execute("UPDATE courses SET timezone = %s WHERE id = %s", (zone.key, COURSE))
                exam_start = datetime.combine(exam, time.min, zone)
                schedule_courses(db, exam_start - timedelta(seconds=1))
                self.assertEqual(cursor.execute("SELECT state FROM courses WHERE id = %s", (COURSE,)).fetchone()["state"],
                                 "active")
                schedule_courses(db, exam_start)
                self.assertEqual(cursor.execute("SELECT state FROM courses WHERE id = %s", (COURSE,)).fetchone()["state"],
                                 "closed")
                self.assertEqual(cursor.execute("""
                    SELECT count(*) AS count FROM repeats WHERE course_id = %s AND state = 'pending'
                """, (COURSE,)).fetchone()["count"], 0)
                self.assertEqual(read_dashboard(cursor, COURSE, late, exam_start)["tickets"][0]["lastScore"], 5)
                last_day = exam - timedelta(days=1)
                digest_key = f"digest:{COURSE}:{last_day}"
                digest_id = cursor.execute("""
                    UPDATE jobs SET run_at = clock_timestamp() WHERE key = %s RETURNING id
                """, (digest_key,)).fetchone()["id"]
                digest = claim_job(db, ("digest",), 30)
                self.assertIsNotNone(digest)
                self.assertEqual(digest.id, digest_id)
                self.assertEqual(handle_schedule_job(db, digest, exam_start), "done")
                day = cursor.execute("""
                    SELECT id, summary FROM group_days WHERE course_id = %s AND day = %s
                """, (COURSE, last_day)).fetchone()
                self.assertIsNotNone(day["summary"])
                self.assertIsNone(cursor.execute("""
                    SELECT 1 FROM jobs WHERE type = 'deliver_digest' AND payload->>'groupDayId' = %s
                """, (str(day["id"]),)).fetchone())

    def test_rubric_approved_during_planning_keeps_the_ticket_with_the_locked_version(self):
        url = os.environ["BILET_TEST_DATABASE_URL"]
        ticket, locked = UUID("50000000-0000-4000-8000-000000000003"), UUID("60000000-0000-4000-8000-000000000003")
        with psycopg.connect(url, autocommit=True, row_factory=dict_row) as db, \
                psycopg.connect(url, autocommit=True, row_factory=dict_row) as editor:
            # Fail instead of hanging if the approval ever waits for the planner's transaction.
            editor.execute("SET lock_timeout = '5s'")

            def approve_new_version():
                newer = editor.execute("""
                    INSERT INTO rubrics (ticket_id, version, state, answer, source_status, points)
                    SELECT ticket_id, 2, 'approved', answer, source_status, points FROM rubrics WHERE id = %s
                    RETURNING id
                """, (locked,)).fetchone()["id"]
                editor.execute("UPDATE tickets SET approved_rubric_id = %s WHERE id = %s", (newer, ticket))

            class RacingCursor:
                """Commits an approval right after the planner locks the approved versions."""

                def __init__(self, cursor):
                    self.cursor, self.pending = cursor, True

                def execute(self, query, params=None):
                    result = self.cursor.execute(query, params)
                    if self.pending and "FOR SHARE OF r" in query:
                        self.pending = False
                        approve_new_version()
                    return result

            try:
                with db.transaction(force_rollback=True), db.cursor() as cursor:
                    cursor.execute("""
                        UPDATE courses SET exam_date = %s, timezone = 'UTC', weekdays = %s::smallint[] WHERE id = %s
                    """, (FRIDAY + timedelta(days=28), WEEKDAYS, COURSE))
                    course = cursor.execute("SELECT * FROM courses WHERE id = %s", (COURSE,)).fetchone()
                    student = self.add_student(cursor, course, 71)
                    plan = ensure_portion(RacingCursor(cursor), course, student, FRIDAY, ticket)
                    issued = cursor.execute("""
                        SELECT rubric_id FROM assignments WHERE member_id = %s AND ticket_id = %s AND day = %s
                    """, (student, ticket, FRIDAY)).fetchone()
                    self.assertGreater(plan["assigned_count"], 0)
                    self.assertEqual(issued, {"rubric_id": locked})
            finally:
                # The approval was committed by another connection, so restore the seed course explicitly.
                editor.execute("UPDATE tickets SET approved_rubric_id = %s WHERE id = %s", (locked, ticket))
                editor.execute("DELETE FROM rubrics WHERE ticket_id = %s AND version = 2", (ticket,))

    def test_successful_appeal_moves_the_first_repeat_to_the_remaining_weak_answer(self):
        monday, tuesday = FRIDAY + timedelta(days=3), FRIDAY + timedelta(days=4)
        ticket, rubric = UUID("50000000-0000-4000-8000-000000000001"), UUID("60000000-0000-4000-8000-000000000001")
        with psycopg.connect(os.environ["BILET_TEST_DATABASE_URL"], autocommit=True, row_factory=dict_row) as db:
            with db.transaction(force_rollback=True), db.cursor() as cursor:
                cursor.execute("""
                    UPDATE courses SET exam_date = %s, timezone = 'UTC', weekdays = %s::smallint[] WHERE id = %s
                """, (FRIDAY + timedelta(days=28), WEEKDAYS, COURSE))
                course = cursor.execute("SELECT * FROM courses WHERE id = %s", (COURSE,)).fetchone()
                student = self.add_student(cursor, course, 72)
                attempts = {}
                for offset, day in enumerate((monday, tuesday)):
                    attempts[day] = cursor.execute("""
                        WITH assignment AS (
                            INSERT INTO assignments (course_id, group_id, member_id, day, ticket_id, rubric_id, kind, state)
                            VALUES (%s, %s, %s, %s, %s, %s, 'daily', 'answered') RETURNING id
                        )
                        INSERT INTO attempts (assignment_id, telegram_update_id, body, status, result, graded_at)
                        SELECT id, %s, 'Слабый ответ', 'graded', %s, %s FROM assignment RETURNING id
                    """, (COURSE, course["group_id"], student, day, ticket, rubric, 900000003101 + offset,
                          Jsonb({"score": 2}), datetime.combine(day, time(12), timezone.utc))).fetchone()["id"]
                    remember_weak_attempt(cursor, attempts[day])

                def repeat():
                    return cursor.execute("""
                        SELECT due_day, origin_attempt_id, state FROM repeats
                        WHERE member_id = %s AND ticket_id = %s AND step = 1
                    """, (student, ticket)).fetchone()

                self.assertEqual(repeat(), {"due_day": monday + timedelta(days=2),
                                            "origin_attempt_id": attempts[monday], "state": "pending"})
                # An appeal raises Monday's grade. Tuesday's weak answer now supports the repeat, due on Thursday.
                reconsider_personal_repeat(cursor, attempts[monday], 2, 4)
                self.assertEqual(repeat(), {"due_day": tuesday + timedelta(days=2),
                                            "origin_attempt_id": attempts[tuesday], "state": "pending"})

    def test_appeal_picks_the_earliest_weak_answer_and_keeps_the_second_repeat_date(self):
        monday = FRIDAY + timedelta(days=3)
        tuesday, wednesday = monday + timedelta(days=1), monday + timedelta(days=2)
        ticket, rubric = UUID("50000000-0000-4000-8000-000000000001"), UUID("60000000-0000-4000-8000-000000000001")
        with psycopg.connect(os.environ["BILET_TEST_DATABASE_URL"], autocommit=True, row_factory=dict_row) as db:
            with db.transaction(force_rollback=True), db.cursor() as cursor:
                cursor.execute("""
                    UPDATE courses SET exam_date = %s, timezone = 'UTC', weekdays = %s::smallint[] WHERE id = %s
                """, (monday + timedelta(days=14), WEEKDAYS, COURSE))
                course = cursor.execute("SELECT * FROM courses WHERE id = %s", (COURSE,)).fetchone()
                student = self.add_student(cursor, course, 73)
                attempts = {}
                # Tuesday's answer is graded after Wednesday's, for example after a model outage.
                for number, (day, graded) in enumerate([(monday, monday), (wednesday, wednesday),
                                                       (tuesday, wednesday + timedelta(hours=6))]):
                    attempts[day] = cursor.execute("""
                        WITH assignment AS (
                            INSERT INTO assignments (course_id, group_id, member_id, day, ticket_id, rubric_id, kind, state)
                            VALUES (%s, %s, %s, %s, %s, %s, 'daily', 'answered') RETURNING id
                        )
                        INSERT INTO attempts (assignment_id, telegram_update_id, body, status, result, graded_at)
                        SELECT id, %s, 'Слабый ответ', 'graded', %s, %s FROM assignment RETURNING id
                    """, (COURSE, course["group_id"], student, day, ticket, rubric, 900000003111 + number,
                          Jsonb({"score": 2}), datetime.combine(graded, time(12), timezone.utc))).fetchone()["id"]
                    remember_weak_attempt(cursor, attempts[day])

                def repeats():
                    return cursor.execute("""
                        SELECT step, due_day, origin_attempt_id, state FROM repeats
                        WHERE member_id = %s AND ticket_id = %s ORDER BY step
                    """, (student, ticket)).fetchall()

                first = cursor.execute("SELECT id FROM repeats WHERE member_id = %s AND step = 1",
                                       (student,)).fetchone()["id"]
                issue_repeat(cursor, course, first, wednesday)
                second_due = repeats()[1]["due_day"]
                # A late appeal raises Monday's grade after the first repeat was issued.
                reconsider_personal_repeat(cursor, attempts[monday], 2, 4)
                self.assertEqual(repeats()[1], {"step": 2, "due_day": second_due,
                                                "origin_attempt_id": attempts[tuesday], "state": "pending"})

                # With the exam on Friday, Wednesday's answer has no first repeat date left. The earliest weak
                # answer, Tuesday's, still supports Thursday although it was graded last.
                cursor.execute("UPDATE courses SET exam_date = %s WHERE id = %s", (monday + timedelta(days=4), COURSE))
                cursor.execute("DELETE FROM repeats WHERE member_id = %s AND step = 2", (student,))
                cursor.execute("UPDATE repeats SET state = 'pending', origin_attempt_id = %s WHERE id = %s",
                               (attempts[monday], first))
                reconsider_personal_repeat(cursor, attempts[monday], 2, 4)
                self.assertEqual(repeats(), [{"step": 1, "due_day": tuesday + timedelta(days=2),
                                              "origin_attempt_id": attempts[tuesday], "state": "pending"}])

    @staticmethod
    def add_student(cursor, course, number):
        user = cursor.execute("INSERT INTO users (telegram_user_id) VALUES (%s) RETURNING id",
                              (900000000000 + number,)).fetchone()["id"]
        return cursor.execute("""
            INSERT INTO memberships (group_id, user_id, role, alias)
            VALUES (%s, %s, 'student', %s) RETURNING id
        """, (course["group_id"], user, f"Тест-{number}")).fetchone()["id"]
