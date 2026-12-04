import os
import unittest
from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import patch
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.miniapp.courses import activate, save_schedule, set_paused
from app.miniapp.errors import ApiError
from app.privacy import erase_user
from app.progress import snapshot
from app.queue import claim_job
from app.schedule import handle_schedule_job, local_time_utc, save_digest, schedule_courses
from app.worker import run_step


COURSE = UUID("40000000-0000-4000-8000-000000000001")
GROUP = UUID("10000000-0000-4000-8000-000000000001")
ORGANIZER = UUID("20000000-0000-4000-8000-000000000001")
STUDENT = UUID("20000000-0000-4000-8000-000000000002")
DAY = date(2035, 1, 20)
MORNING = datetime(2035, 1, 20, 2, tzinfo=timezone.utc)
EVENING = datetime(2035, 1, 20, 13, tzinfo=timezone.utc)


class ScheduleTimeTests(unittest.TestCase):
    def test_dst_gap_and_fold(self):
        zone = ZoneInfo("America/New_York")
        self.assertEqual(
            local_time_utc(date(2026, 3, 8), time(2, 30), zone),
            datetime(2026, 3, 8, 7, tzinfo=timezone.utc),
        )
        self.assertEqual(
            local_time_utc(date(2026, 11, 1), time(1, 30), zone),
            datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc),
        )


class MainLoopStepTests(unittest.TestCase):
    def test_step_failure_is_contained_and_reconnect_errors_propagate(self):
        def broken():
            raise psycopg.errors.CheckViolation("bad row")

        def offline():
            raise psycopg.OperationalError("offline")

        with self.assertLogs("app.worker", level="ERROR") as logs:
            self.assertFalse(run_step("Scheduling", broken))
        self.assertIn("Scheduling failed (CheckViolation)", logs.output[0])
        with self.assertRaises(psycopg.OperationalError):
            run_step("Scheduling", offline)
        self.assertTrue(run_step("Scheduling", lambda: None))

    def test_one_off_database_conflicts_retry_the_schedule_job(self):
        # psycopg raises these as OperationalError subclasses. They reach the reconnect handler, so the schedule
        # job keeps its lease and runs again when it expires instead of being marked failed.
        for error in (psycopg.errors.DeadlockDetected, psycopg.errors.SerializationFailure,
                      psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled):
            def conflict():
                raise error("conflict")

            with self.subTest(error.__name__), self.assertRaises(error):
                run_step("Schedule job", conflict)


@unittest.skipUnless(os.getenv("BILET_TEST_DATABASE_URL"), "Requires a seeded test PostgreSQL")
class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.url = os.environ["BILET_TEST_DATABASE_URL"]
        self.db = psycopg.connect(self.url, autocommit=True, row_factory=dict_row)
        self.addCleanup(self.db.close)
        self.previous_chat = self.db.execute("SELECT dm_chat_id FROM users WHERE id = %s", (STUDENT,)).fetchone()["dm_chat_id"]
        self.addCleanup(self.clean_fixture)

    def clean_fixture(self):
        self.db.execute("DELETE FROM jobs WHERE payload->>'courseId' = %s", (str(COURSE),))
        self.db.execute("DELETE FROM group_days WHERE course_id = %s AND day IN (%s, %s)",
                        (COURSE, DAY, DAY + timedelta(days=1)))
        self.db.execute("DELETE FROM assignments WHERE course_id = %s AND day = %s", (COURSE, DAY))
        self.db.execute("DELETE FROM daily_portions WHERE course_id = %s AND day = %s", (COURSE, DAY))
        self.db.execute("DELETE FROM users WHERE telegram_user_id = 900000000025")
        self.db.execute("UPDATE users SET dm_chat_id = %s WHERE id = %s", (self.previous_chat, STUDENT))

    def make_due(self, kind, day=DAY):
        return self.db.execute("""
            UPDATE jobs SET run_at = clock_timestamp() - interval '1 minute'
            WHERE key = %s RETURNING id
        """, (f"{kind}:{COURSE}:{day}",)).fetchone()["id"]

    def test_morning_skipped_while_paused_reschedules_to_later_today(self):
        with self.db.transaction(force_rollback=True):
            schedule_courses(self.db, MORNING - timedelta(minutes=1))
            self.assertEqual(set_paused(self.db, ORGANIZER, COURSE, True), {"status": "paused"})
            morning_id = self.make_due("morning")
            job = claim_job(self.db, ("morning",), 30)
            self.assertEqual(job.id, morning_id)
            self.db.execute("UPDATE jobs SET run_at = %s WHERE id = %s", (MORNING, morning_id))
            self.assertEqual(handle_schedule_job(self.db, job, MORNING), "done")
            skipped = self.db.execute("SELECT result FROM jobs WHERE id = %s", (morning_id,)).fetchone()
            self.assertEqual(skipped["result"], {"skipped": "course_unavailable"})

            save_schedule(self.db, ORGANIZER, COURSE, {"morningAt": "10:00"})
            self.assertEqual(set_paused(self.db, ORGANIZER, COURSE, False), {"status": "active"})
            resumed = MORNING + timedelta(minutes=30)
            self.db.execute("UPDATE courses SET schedule_from = %s WHERE id = %s", (resumed, COURSE))
            schedule_courses(self.db, resumed)
            moved = MORNING + timedelta(hours=1)
            current = self.db.execute("""
                SELECT state, run_at, tries, result FROM jobs WHERE id = %s
            """, (morning_id,)).fetchone()
            self.assertEqual(current, {"state": "queued", "run_at": moved, "tries": 0, "result": None})

            self.make_due("morning")
            job = claim_job(self.db, ("morning",), 30)
            self.assertEqual(job.id, morning_id)
            self.assertEqual(handle_schedule_job(self.db, job, moved), "done")
            save_schedule(self.db, ORGANIZER, COURSE, {"morningAt": "11:00"})
            schedule_courses(self.db, moved + timedelta(minutes=30))
            result = self.db.execute("SELECT state, result FROM jobs WHERE id = %s", (morning_id,)).fetchone()
            self.assertEqual(result["state"], "done")
            self.assertIn("groupDayId", result["result"])
            deliveries = self.db.execute("""
                SELECT key FROM jobs WHERE type = 'deliver_morning' AND payload->>'courseId' = %s
                    AND payload->>'day' = %s
            """, (str(COURSE), DAY.isoformat())).fetchall()
            self.assertEqual(len(deliveries), 1)

    def test_morning_skipped_on_a_removed_weekday_reopens_when_the_day_returns(self):
        with self.db.transaction(force_rollback=True):
            schedule_courses(self.db, MORNING - timedelta(minutes=1))
            save_schedule(self.db, ORGANIZER, COURSE,
                          {"weekdays": [day for day in range(1, 8) if day != DAY.isoweekday()]})
            morning_id = self.make_due("morning")
            job = claim_job(self.db, ("morning",), 30)
            self.assertEqual(job.id, morning_id)
            self.db.execute("UPDATE jobs SET run_at = %s WHERE id = %s", (MORNING, morning_id))
            self.assertEqual(handle_schedule_job(self.db, job, MORNING), "done")
            skipped = self.db.execute("SELECT result FROM jobs WHERE id = %s", (morning_id,)).fetchone()
            self.assertEqual(skipped["result"], {"skipped": "non_study_day"})

            # The organizer restores the day with a later start before the evening.
            save_schedule(self.db, ORGANIZER, COURSE, {"weekdays": list(range(1, 8)), "morningAt": "11:00"})
            schedule_courses(self.db, MORNING + timedelta(hours=1))
            moved = MORNING + timedelta(hours=2)
            current = self.db.execute("SELECT state, run_at, tries FROM jobs WHERE id = %s", (morning_id,)).fetchone()
            self.assertEqual(current, {"state": "queued", "run_at": moved, "tries": 0})

            self.make_due("morning")
            job = claim_job(self.db, ("morning",), 30)
            self.assertEqual(handle_schedule_job(self.db, job, moved), "done")
            opened = self.db.execute("SELECT result FROM jobs WHERE id = %s", (morning_id,)).fetchone()["result"]
            self.assertIn("groupDayId", opened)

    def test_morning_moved_before_the_start_reopens_when_moved_back_after_it(self):
        with self.db.transaction(force_rollback=True):
            schedule_courses(self.db, MORNING - timedelta(hours=1))
            # The course started at 08:30 local time, before the 09:00 publication.
            self.db.execute("UPDATE courses SET schedule_from = %s WHERE id = %s",
                            (MORNING - timedelta(minutes=30), COURSE))
            save_schedule(self.db, ORGANIZER, COURSE, {"morningAt": "08:00"})
            morning_id = self.make_due("morning")
            job = claim_job(self.db, ("morning",), 30)
            self.assertEqual(job.id, morning_id)
            # The job keeps the 09:00 time it was queued for.
            self.db.execute("UPDATE jobs SET run_at = %s WHERE id = %s", (MORNING, morning_id))
            self.assertEqual(handle_schedule_job(self.db, job, MORNING), "done")
            skipped = self.db.execute("SELECT result FROM jobs WHERE id = %s", (morning_id,)).fetchone()
            self.assertEqual(skipped["result"], {"skipped": "started_after_morning"})

            save_schedule(self.db, ORGANIZER, COURSE, {"morningAt": "11:00"})
            schedule_courses(self.db, MORNING + timedelta(minutes=10))
            moved = MORNING + timedelta(hours=2)
            current = self.db.execute("SELECT state, run_at, tries FROM jobs WHERE id = %s", (morning_id,)).fetchone()
            self.assertEqual(current, {"state": "queued", "run_at": moved, "tries": 0})

            self.make_due("morning")
            job = claim_job(self.db, ("morning",), 30)
            self.assertEqual(handle_schedule_job(self.db, job, moved), "done")
            opened = self.db.execute("SELECT result FROM jobs WHERE id = %s", (morning_id,)).fetchone()["result"]
            self.assertIn("groupDayId", opened)

    def test_day_restored_after_its_evening_reopens_the_skipped_snapshot(self):
        with self.db.transaction(force_rollback=True):
            schedule_courses(self.db, MORNING - timedelta(hours=1))
            self.db.execute("UPDATE courses SET schedule_from = %s WHERE id = %s",
                            (MORNING - timedelta(minutes=30), COURSE))
            save_schedule(self.db, ORGANIZER, COURSE, {"morningAt": "08:00"})
            for kind, at in (("morning", MORNING), ("digest", EVENING)):
                job_id = self.make_due(kind)
                job = claim_job(self.db, (kind,), 30)
                self.assertEqual(job.id, job_id)
                self.db.execute("UPDATE jobs SET run_at = %s WHERE id = %s", (at, job_id))
                self.assertEqual(handle_schedule_job(self.db, job, at), "done")
                skipped = self.db.execute("SELECT result FROM jobs WHERE id = %s", (job_id,)).fetchone()
                self.assertEqual(skipped["result"], {"skipped": "started_after_morning"})

            # After the 20:00 snapshot was skipped, the organizer moves the day to 20:30-21:30.
            save_schedule(self.db, ORGANIZER, COURSE, {"morningAt": "20:30", "eveningAt": "21:30"})
            schedule_courses(self.db, EVENING + timedelta(minutes=10))
            jobs = {row["type"]: (row["state"], row["run_at"]) for row in self.db.execute("""
                SELECT type, state, run_at FROM jobs WHERE key IN (%s, %s)
            """, (f"morning:{COURSE}:{DAY}", f"digest:{COURSE}:{DAY}")).fetchall()}
            self.assertEqual(jobs, {"morning": ("queued", EVENING + timedelta(minutes=30)),
                                    "digest": ("queued", EVENING + timedelta(minutes=90))})

    def run_scheduled(self, kind, at):
        job_id = self.make_due(kind)
        job = claim_job(self.db, (kind,), 30)
        self.assertEqual(job.id, job_id)
        self.db.execute("UPDATE jobs SET run_at = %s WHERE id = %s", (at, job_id))
        self.assertEqual(handle_schedule_job(self.db, job, at), "done")
        return self.db.execute("SELECT result FROM jobs WHERE id = %s", (job_id,)).fetchone()["result"]

    def digest_job(self):
        return self.db.execute("SELECT state, run_at FROM jobs WHERE key = %s",
                               (f"digest:{COURSE}:{DAY}",)).fetchone()

    def test_restored_weekday_reopens_the_snapshot_only_with_its_day(self):
        other_days = [day for day in range(1, 8) if day != DAY.isoweekday()]
        with self.db.transaction(force_rollback=True):
            schedule_courses(self.db, MORNING - timedelta(hours=1))
            save_schedule(self.db, ORGANIZER, COURSE, {"weekdays": other_days})
            for kind, at in (("morning", MORNING), ("digest", EVENING)):
                self.assertEqual(self.run_scheduled(kind, at), {"skipped": "non_study_day"})
            # The day returns with its past morning: no post goes out, so no snapshot is published for it.
            save_schedule(self.db, ORGANIZER, COURSE, {"weekdays": list(range(1, 8)), "eveningAt": "21:00"})
            schedule_courses(self.db, EVENING + timedelta(minutes=10))
            self.assertEqual(self.digest_job()["state"], "done")

        with self.db.transaction(force_rollback=True):
            schedule_courses(self.db, MORNING - timedelta(hours=1))
            self.assertIn("groupDayId", self.run_scheduled("morning", MORNING))
            save_schedule(self.db, ORGANIZER, COURSE, {"weekdays": other_days})
            self.assertEqual(self.run_scheduled("digest", EVENING), {"skipped": "non_study_day"})
            # The day was opened, so its snapshot returns with the day.
            save_schedule(self.db, ORGANIZER, COURSE, {"weekdays": list(range(1, 8)), "eveningAt": "21:00"})
            schedule_courses(self.db, EVENING + timedelta(minutes=10))
            self.assertEqual(self.digest_job(), {"state": "queued", "run_at": EVENING + timedelta(hours=1)})

    def test_snapshot_of_an_opened_day_returns_after_its_evening(self):
        other_days = [day for day in range(1, 8) if day != DAY.isoweekday()]
        with self.db.transaction(force_rollback=True):
            schedule_courses(self.db, MORNING - timedelta(hours=1))
            self.assertIn("groupDayId", self.run_scheduled("morning", MORNING))
            save_schedule(self.db, ORGANIZER, COURSE, {"weekdays": other_days})
            self.assertEqual(self.run_scheduled("digest", EVENING), {"skipped": "non_study_day"})
            # The organizer restores the day after its 20:00 snapshot. The day was opened, so the snapshot
            # still runs and is published before midnight.
            save_schedule(self.db, ORGANIZER, COURSE, {"weekdays": list(range(1, 8))})
            restored = EVENING + timedelta(minutes=30)
            schedule_courses(self.db, restored)
            self.assertEqual(self.digest_job(), {"state": "queued", "run_at": EVENING})
            self.assertIn("groupDayId", self.run_scheduled("digest", restored))
            self.assertIsNotNone(self.db.execute("""
                SELECT summary FROM group_days WHERE course_id = %s AND day = %s
            """, (COURSE, DAY)).fetchone()["summary"])
            self.assertIsNotNone(self.db.execute("""
                SELECT id FROM jobs WHERE type = 'deliver_digest' AND payload->>'courseId' = %s AND payload->>'day' = %s
            """, (str(COURSE), DAY.isoformat())).fetchone())
            # The saved snapshot is not reopened again.
            schedule_courses(self.db, restored + timedelta(minutes=1))
            self.assertEqual(self.digest_job()["state"], "done")

    def test_snapshot_of_a_day_opened_before_a_pause_returns_after_the_resume(self):
        other_days = [day for day in range(1, 8) if day != DAY.isoweekday()]
        with self.db.transaction(force_rollback=True):
            schedule_courses(self.db, MORNING - timedelta(hours=1))
            self.assertIn("groupDayId", self.run_scheduled("morning", MORNING))
            # The course was paused after the morning and resumed at noon, then the day was removed.
            self.db.execute("UPDATE courses SET schedule_from = %s WHERE id = %s", (MORNING + timedelta(hours=3), COURSE))
            save_schedule(self.db, ORGANIZER, COURSE, {"weekdays": other_days})
            self.assertEqual(self.run_scheduled("digest", EVENING), {"skipped": "non_study_day"})
            save_schedule(self.db, ORGANIZER, COURSE, {"weekdays": list(range(1, 8)), "eveningAt": "21:00"})
            schedule_courses(self.db, EVENING + timedelta(minutes=10))
            self.assertEqual(self.digest_job(), {"state": "queued", "run_at": EVENING + timedelta(hours=1)})

    def test_activation_counts_the_workload_from_the_recorded_start(self):
        # A fixed-offset zone puts the current local time near noon, far from a date change during the test.
        hour = self.db.execute("SELECT extract(hour FROM now() AT TIME ZONE 'UTC')::int AS hour").fetchone()["hour"]
        zone = f"Etc/GMT{hour - 12:+d}"
        today = self.db.execute("SELECT (now() AT TIME ZONE %s)::date AS day", (zone,)).fetchone()["day"]
        midnight = datetime.combine(today, time.min, ZoneInfo(zone))

        class BeforeMidnight(datetime):
            # The request reads the calendar just before today's 00:00 morning. The course starts after it.
            @classmethod
            def now(cls, tz=None):
                at = midnight - timedelta(minutes=1)
                return at if tz is None else at.astimezone(tz)

        with self.db.transaction(force_rollback=True):
            self.db.execute("UPDATE courses SET state = 'closed' WHERE id = %s", (COURSE,))
            course = self.db.execute("""
                INSERT INTO courses (group_id, title, exam_date, timezone, morning_at, evening_at, weekdays)
                VALUES (%s, 'Курс на два дня', %s, %s, '00:00', '23:00', ARRAY[1,2,3,4,5,6,7]::smallint[])
                RETURNING id
            """, (GROUP, today + timedelta(days=2), zone)).fetchone()["id"]
            ticket = self.db.execute("""
                INSERT INTO tickets (course_id, ordinal, question) VALUES (%s, 1, 'Вопрос?') RETURNING id
            """, (course,)).fetchone()["id"]
            rubric = self.db.execute("""
                INSERT INTO rubrics (ticket_id, version, state, answer, source_status, points)
                VALUES (%s, 1, 'approved', 'Ответ', 'unsourced', %s) RETURNING id
            """, (ticket, Jsonb([{"id": f"p{i}", "text": f"Пункт {i}", "citation": None} for i in range(1, 4)]))
            ).fetchone()["id"]
            self.db.execute("UPDATE tickets SET approved_rubric_id = %s, state = 'approved' WHERE id = %s",
                            (rubric, ticket))
            with patch("app.miniapp.courses.datetime", BeforeMidnight):
                # Counted from the request time, today and tomorrow give both passes. Only tomorrow is left.
                with self.assertRaises(ApiError) as caught:
                    activate(self.db, ORGANIZER, course, "late-start", False)
                self.assertEqual((caught.exception.code, caught.exception.details["projectedMissing"]),
                                 ("LOAD_ACK_REQUIRED", 1))
                state = self.db.execute("SELECT state FROM courses WHERE id = %s", (course,)).fetchone()["state"]
                self.assertEqual(state, "draft")
                result = activate(self.db, ORGANIZER, course, "late-start-ack", True, 1)
            self.assertEqual((result["dailyTarget"], result["firstPublicationAt"]),
                             (2, (midnight + timedelta(days=1)).astimezone(timezone.utc).isoformat()))

    def test_resume_on_the_last_teaching_day_after_the_morning_post(self):
        def frozen(at):
            class Frozen(datetime):
                @classmethod
                def now(cls, tz=None):
                    return at if tz is None else at.astimezone(tz)

            return patch("app.miniapp.courses.datetime", Frozen)

        noon = MORNING + timedelta(hours=3)
        with self.db.transaction(force_rollback=True):
            # DAY is the last teaching day: the exam is the next day.
            self.db.execute("UPDATE courses SET exam_date = %s WHERE id = %s", (DAY + timedelta(days=1), COURSE))
            with frozen(noon):
                self.assertEqual(set_paused(self.db, ORGANIZER, COURSE, True), {"status": "paused"})
                # The day was never opened, so there is nothing left to resume.
                with self.assertRaises(ApiError):
                    set_paused(self.db, ORGANIZER, COURSE, False)
            self.db.execute("INSERT INTO group_days (course_id, day, state) VALUES (%s, %s, 'open')", (COURSE, DAY))
            with frozen(EVENING + timedelta(minutes=1)), self.assertRaises(ApiError):
                set_paused(self.db, ORGANIZER, COURSE, False)
            # The morning post went out and the evening snapshot is still ahead.
            with frozen(noon):
                self.assertEqual(set_paused(self.db, ORGANIZER, COURSE, False), {"status": "active"})

    def test_digest_while_paused_saves_snapshot_without_publication(self):
        with self.db.transaction(force_rollback=True):
            schedule_courses(self.db, MORNING - timedelta(minutes=1))
            self.assertEqual(set_paused(self.db, ORGANIZER, COURSE, True), {"status": "paused"})
            digest_id = self.make_due("digest")
            job = claim_job(self.db, ("digest",), 30)
            self.assertEqual(job.id, digest_id)
            self.assertEqual(handle_schedule_job(self.db, job, EVENING + timedelta(minutes=5)), "done")
            summary = self.db.execute("""
                SELECT summary FROM group_days WHERE course_id = %s AND day = %s
            """, (COURSE, DAY)).fetchone()["summary"]
            self.assertEqual((summary["responded"], summary["meanScore"]), (0, None))
            self.assertIsNone(self.db.execute("""
                SELECT 1 FROM jobs WHERE type = 'deliver_digest' AND payload->>'courseId' = %s
            """, (str(COURSE),)).fetchone())

    def test_user_erasure_waits_for_snapshot_and_scrubs_persisted_rating(self):
        day = DAY + timedelta(days=3)
        cutoff = EVENING + timedelta(days=3)
        course = self.db.execute("SELECT * FROM courses WHERE id = %s", (COURSE,)).fetchone()
        user = self.db.execute("""
            INSERT INTO users (telegram_user_id) VALUES (900000000096) RETURNING id
        """).fetchone()["id"]
        self.addCleanup(self.db.execute, "DELETE FROM users WHERE id = %s", (user,))
        self.addCleanup(self.db.execute, "DELETE FROM group_days WHERE course_id = %s AND day = %s", (COURSE, day))
        member = self.db.execute("""
            INSERT INTO memberships (group_id, user_id, role, alias, rank_opt_in)
            VALUES (%s, %s, 'student', 'Удаляемый участник', true) RETURNING id
        """, (GROUP, user)).fetchone()["id"]
        assignment = self.db.execute("""
            INSERT INTO assignments (course_id, group_id, member_id, day, ticket_id, rubric_id, kind, state)
            SELECT course_id, %s, %s, %s, id, approved_rubric_id, 'daily', 'answered'
            FROM tickets WHERE course_id = %s AND approved_rubric_id IS NOT NULL ORDER BY ordinal LIMIT 1
            RETURNING id
        """, (GROUP, member, day, COURSE)).fetchone()["id"]
        self.db.execute("""
            INSERT INTO attempts (assignment_id, telegram_update_id, body, status, result, submitted_at, graded_at)
            VALUES (%s, 900000000096, 'Пример', 'graded', '{"score": 4}', %s, %s)
        """, (assignment, cutoff - timedelta(minutes=1), cutoff))

        with psycopg.connect(self.url, autocommit=True, row_factory=dict_row) as other:
            def snapshot_during_erasure(cursor, course, day, cutoff):
                summary = snapshot(cursor, course, day, cutoff)
                self.assertIn(str(member), {entry["memberId"] for entry in summary["rating"]})
                # This attempt happens after the rating was read and before group_days is written.
                with self.assertRaises(psycopg.errors.LockNotAvailable), other.transaction(), other.cursor() as erasing:
                    erasing.execute("SET LOCAL lock_timeout = '100ms'")
                    erase_user(erasing, user)
                return summary

            with (
                self.db.transaction(),
                self.db.cursor() as cursor,
                patch("app.schedule.snapshot", snapshot_during_erasure),
            ):
                save_digest(cursor, course, day, cutoff, expires=None)
            with other.transaction(), other.cursor() as cursor:
                self.assertTrue(erase_user(cursor, user))

        summary = self.db.execute("""
            SELECT summary FROM group_days WHERE course_id = %s AND day = %s
        """, (COURSE, day)).fetchone()["summary"]
        self.assertNotIn(str(member), {entry["memberId"] for entry in summary["rating"]})

    def test_daily_run_leases_delivery_and_cutoff(self):
        extra_user = self.db.execute("""
            INSERT INTO users (telegram_user_id) VALUES (900000000025) RETURNING id
        """).fetchone()["id"]
        self.db.execute("""
            INSERT INTO memberships (group_id, user_id, role, alias) VALUES (%s, %s, 'student', 'Тест')
        """, (GROUP, extra_user))
        self.db.execute("UPDATE users SET dm_chat_id = 900000000002 WHERE id = %s", (STUDENT,))
        schedule_courses(self.db, MORNING - timedelta(minutes=1))
        schedule_courses(self.db, MORNING - timedelta(minutes=1))
        jobs = self.db.execute("SELECT type, run_at FROM jobs WHERE payload->>'day' = %s", (DAY.isoformat(),)).fetchall()
        self.assertEqual({row["type"]: row["run_at"] for row in jobs}, {"morning": MORNING, "digest": EVENING})
        self.assertEqual(len(jobs), 2)

        morning_id = self.make_due("morning")
        with psycopg.connect(self.url, autocommit=True) as other:
            with self.db.transaction():
                self.db.execute("SELECT id FROM jobs WHERE id = %s FOR UPDATE", (morning_id,))
                self.assertIsNone(claim_job(other, ("morning",), 30))
            original = claim_job(other, ("morning",), 30)
            self.assertEqual(original.id, morning_id)
        self.db.execute("UPDATE jobs SET lease_until = clock_timestamp() - interval '1 second' WHERE id = %s", (morning_id,))
        recovered = claim_job(self.db, ("morning",), 30)
        self.assertEqual(recovered.id, original.id)
        self.assertEqual(handle_schedule_job(self.db, original, MORNING), "lease_lost")
        self.assertEqual(handle_schedule_job(self.db, recovered, MORNING), "done")
        self.assertIsNone(claim_job(self.db, ("morning",), 30))

        assignments = self.db.execute("""
            SELECT id FROM assignments WHERE course_id = %s AND day = %s ORDER BY id
        """, (COURSE, DAY)).fetchall()
        self.assertEqual(len(assignments), 2)
        # Both answers arrive before the cutoff. The second is graded after it, so it counts as a response only.
        for i, assignment in enumerate(assignments):
            self.db.execute("""
                INSERT INTO attempts (assignment_id, telegram_update_id, body, status, result, submitted_at, graded_at)
                VALUES (%s, %s, 'Пример', 'graded', jsonb_build_object('score', %s::int), %s, %s)
            """, (assignment["id"], 900000000030 + i, 4 - i * 3, EVENING - timedelta(minutes=1),
                  EVENING + timedelta(seconds=i)))

        self.make_due("digest")
        digest = claim_job(self.db, ("digest",), 30)
        self.assertEqual(handle_schedule_job(self.db, digest, EVENING + timedelta(minutes=5)), "done")
        summary = self.db.execute("""
            SELECT summary FROM group_days WHERE course_id = %s AND day = %s
        """, (COURSE, DAY)).fetchone()["summary"]
        self.assertEqual(summary, {
            "asOf": EVENING.isoformat(), "active": 2, "responded": 2, "graded": 1, "meanScore": 4.0,
            "weakTickets": [], "topics": [], "rating": [],
        })
        deliveries = self.db.execute("""
            SELECT type, payload FROM jobs WHERE payload->>'courseId' = %s AND type LIKE 'deliver%%'
        """, (str(COURSE),)).fetchall()
        self.assertCountEqual([row["type"] for row in deliveries],
                              ["deliver_morning", "deliver_daily_portion", "deliver_digest"])
        self.assertTrue(all("expiresAt" in row["payload"] for row in deliveries))

        next_day = DAY + timedelta(days=1)
        self.make_due("morning", next_day)
        late = claim_job(self.db, ("morning",), 30)
        self.assertEqual(handle_schedule_job(self.db, late, EVENING + timedelta(days=1)), "done")
        skipped = self.db.execute("SELECT result FROM jobs WHERE id = %s", (late.id,)).fetchone()["result"]
        self.assertEqual(skipped, {"skipped": "expired"})
        self.assertIsNone(self.db.execute("""
            SELECT id FROM group_days WHERE course_id = %s AND day = %s
        """, (COURSE, next_day)).fetchone())
        self.make_due("digest", next_day)
        missed_digest = claim_job(self.db, ("digest",), 30)
        self.assertEqual(handle_schedule_job(self.db, missed_digest, EVENING + timedelta(days=2)), "done")
        missed_day = self.db.execute("""
            SELECT summary FROM group_days WHERE course_id = %s AND day = %s
        """, (COURSE, next_day)).fetchone()
        self.assertEqual(missed_day["summary"]["responded"], 0)
        self.assertIsNone(self.db.execute("""
            SELECT 1 FROM jobs WHERE type = 'deliver_digest' AND payload->>'day' = %s
        """, (next_day.isoformat(),)).fetchone())
