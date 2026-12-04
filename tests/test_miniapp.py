import hashlib
import hmac
import json
import os
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

import psycopg
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.imports.service import handle_import_job
from app.main import app
from app.miniapp.courses import first_publication
from app.miniapp.errors import ApiError
from app.miniapp.security import verify_init_data, web_origin
from app.queue import claim_job
from app.rubrics.generation import handle_index_job, handle_rubric_job
from app.telegram.jobs import handle_update_job
from app.telegram.study import StudyEvent, accept_answer
from app.telegram.webhook import Update, store_update


BOT_TEST_TOKEN = "123:test-token"
ORIGIN = "https://study.example.invalid"
ADMIN, STUDENT, OUTSIDER = 900000009001, 900000009002, 900000009003
CHAT = -1009000009001


def signed_data(user_id: int, at: datetime) -> str:
    fields = {
        "query_id": "course-project-test",
        "user": json.dumps({"id": user_id, "first_name": "Тест"}, ensure_ascii=False),
        "auth_date": str(int(at.timestamp())),
        "signature": "telegram-test-signature-field",
    }
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    key = hmac.digest(b"WebAppData", BOT_TEST_TOKEN.encode(), "sha256")
    fields["hash"] = hmac.new(key, check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class InitDataTests(unittest.TestCase):
    def test_fresh_tampered_duplicate_and_expired_data(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        data = signed_data(STUDENT, now)
        self.assertEqual(verify_init_data(data, BOT_TEST_TOKEN, now), STUDENT)
        for invalid in (data.replace(str(STUDENT), str(OUTSIDER)), data + "&auth_date=1", data + "&unknown=value"):
            with self.subTest(invalid=invalid[-30:]), self.assertRaises(ApiError) as error:
                verify_init_data(invalid, BOT_TEST_TOKEN, now)
            self.assertEqual(error.exception.code, "AUTH_INVALID")
        for time in (now - timedelta(minutes=6), now + timedelta(seconds=1)):
            with self.assertRaises(ApiError) as error:
                verify_init_data(signed_data(STUDENT, time), BOT_TEST_TOKEN, now)
            self.assertEqual(error.exception.code, "AUTH_EXPIRED")


class FirstPublicationTests(unittest.TestCase):
    def test_first_publication_uses_local_weekdays_and_adjusted_dst_time(self):
        course = {
            "timezone": "America/New_York", "exam_date": date(2026, 3, 17), "weekdays": [7],
            "morning_at": time(2, 30), "evening_at": time(20),
        }
        sunday = datetime(2026, 3, 8, 7, tzinfo=timezone.utc)
        self.assertEqual(first_publication(course, sunday), sunday)
        self.assertEqual(first_publication(course, sunday + timedelta(seconds=1)),
                         datetime(2026, 3, 15, 6, 30, tzinfo=timezone.utc))
        course["exam_date"] = date(2026, 3, 15)
        self.assertIsNone(first_publication(course, sunday + timedelta(seconds=1)))
        # Both times fall into the skipped DST hour, so the only remaining Sunday has no window.
        skipped = {**course, "exam_date": date(2027, 3, 15), "morning_at": time(2, 10), "evening_at": time(2, 50)}
        self.assertIsNone(first_publication(skipped, datetime(2027, 3, 10, tzinfo=timezone.utc)))


@unittest.skipUnless(os.getenv("BILET_TEST_DATABASE_URL"), "Requires a dedicated test PostgreSQL")
class MiniAppTests(unittest.TestCase):
    def setUp(self):
        self.url = os.environ["BILET_TEST_DATABASE_URL"]
        self.db = psycopg.connect(self.url, autocommit=True, row_factory=dict_row)
        self.addCleanup(self.db.close)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.storage = Path(temp.name)
        env = patch.dict(os.environ, {
            "DATABASE_URL": self.url, "TELEGRAM_BOT_TOKEN": BOT_TEST_TOKEN,
            "TELEGRAM_BOT_USERNAME": "bilet_test_bot", "MINI_APP_URL": ORIGIN + "/app/",
            "IMPORT_STORAGE": temp.name,
        })
        env.start()
        self.addCleanup(env.stop)
        self.group = self.db.execute("""
            INSERT INTO study_groups (telegram_chat_id, title) VALUES (%s, 'Группа БД') RETURNING id
        """, (CHAT,)).fetchone()["id"]
        self.addCleanup(self.remove_fixture)
        self.people = {}
        self.jobs = []
        for telegram_id, role in [(ADMIN, "organizer"), (STUDENT, "student")]:
            user = self.db.execute("""
                INSERT INTO users (telegram_user_id, dm_chat_id) VALUES (%s, %s) RETURNING id
            """, (telegram_id, telegram_id)).fetchone()["id"]
            self.people[telegram_id] = self.db.execute("""
                INSERT INTO memberships (group_id, user_id, role, alias)
                VALUES (%s, %s, %s, %s) RETURNING id
            """, (self.group, user, role, "Настя" if role == "student" else "Организатор")).fetchone()["id"]

    def remove_fixture(self):
        self.db.execute("""
            DELETE FROM jobs WHERE id = ANY (%s) OR key LIKE 'telegram_reply:900000009100:%%'
                OR payload->>'attemptId' IN (
                    SELECT p.id::text FROM attempts AS p JOIN assignments AS a ON p.assignment_id = a.id
                    WHERE a.group_id = %s
                )
        """, (self.jobs, self.group))
        self.db.execute("DELETE FROM telegram_updates WHERE update_id = 900000009100")
        self.db.execute("DELETE FROM study_groups WHERE id = %s", (self.group,))
        self.db.execute("DELETE FROM users WHERE telegram_user_id = ANY (%s)", ([ADMIN, STUDENT, OUTSIDER],))

    def client(self):
        client = TestClient(app, base_url=ORIGIN)
        self.addCleanup(client.close)
        return client

    def login(self, telegram_id: int):
        client = self.client()
        response = client.post("/v1/auth/telegram", headers={"Origin": ORIGIN},
                               json={"initData": signed_data(telegram_id, datetime.now(timezone.utc))})
        self.assertEqual(response.status_code, 200, response.text)
        parts = response.headers["set-cookie"].lower()
        for flag in ["secure", "httponly", "samesite=lax", "max-age=28800"]:
            self.assertIn(flag, parts)
        return client, {"Origin": ORIGIN, "X-CSRF-Token": response.json()["csrfToken"]}

    def check_error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()["error"]["code"], code, response.text)

    def claim(self, kind):
        job = claim_job(self.db, (kind,), 60)
        self.assertIsNotNone(job)
        self.jobs.append(job.id)
        return job

    def test_api_rate_limit_is_per_user_and_resets_after_the_window(self):
        miniapp = SimpleNamespace(requests_per_window=2, logins_per_window=2, window_seconds=60)
        with patch("app.miniapp.security.settings", SimpleNamespace(miniapp=miniapp)):
            first, _ = self.login(STUDENT)
            second, _ = self.login(STUDENT)
            organizer, _ = self.login(ADMIN)
            for client in (first, second):
                self.assertEqual(client.get("/v1/groups").status_code, 200)

            blocked = first.get("/v1/groups")
            self.check_error(blocked, 429, "RATE_LIMITED")
            error = blocked.json()["error"]
            self.assertTrue(error["retryable"])
            self.assertGreaterEqual(error["retryAfter"], 1)
            self.assertLessEqual(error["retryAfter"], 60)
            self.assertEqual(blocked.headers["Retry-After"], str(error["retryAfter"]))
            self.assertEqual(organizer.get("/v1/groups").status_code, 200)

            login = first.post("/v1/auth/telegram", headers={"Origin": ORIGIN},
                               json={"initData": signed_data(STUDENT, datetime.now(timezone.utc))})
            self.check_error(login, 429, "RATE_LIMITED")
            self.assertNotIn("Set-Cookie", login.headers)
            self.db.execute("""
                UPDATE web_rate_limits SET expires_at = clock_timestamp() - interval '1 second'
                WHERE user_id = (SELECT id FROM users WHERE telegram_user_id = %s)
            """, (STUDENT,))
            recovered, _ = self.login(STUDENT)
            self.assertEqual(recovered.get("/v1/groups").status_code, 200)

    def test_session_token_header_works_without_the_cookie(self):
        owner = self.client()
        # A default port in MINI_APP_URL matches the Origin a browser sends, which omits it.
        with patch.dict(os.environ, {"MINI_APP_URL": ORIGIN + ":443/app/"}):
            login = owner.post("/v1/auth/telegram", headers={"Origin": ORIGIN},
                               json={"initData": signed_data(ADMIN, datetime.now(timezone.utc))})
        self.assertEqual(login.status_code, 200, login.text)
        token, csrf = login.json()["sessionToken"], login.json()["csrfToken"]
        # Telegram Web runs the Mini App in a cross-site iframe, where the browser drops the cookie.
        iframe = self.client()
        self.check_error(iframe.get("/v1/groups"), 401, "AUTH_EXPIRED")
        bearer = {"Authorization": "Bearer " + token}
        self.assertEqual(iframe.get("/v1/groups", headers=bearer).json()["items"][0]["role"], "organizer")
        self.check_error(iframe.get("/v1/groups", headers={"Authorization": "Basic " + token}), 401, "AUTH_EXPIRED")
        # Basic credentials of a protecting proxy are not ours and leave the cookie session working.
        self.assertEqual(owner.get("/v1/groups", headers={"Authorization": "Basic dXNlcjpwYXNz"}).status_code, 200)
        self.check_error(iframe.post(f"/v1/groups/{self.group}/courses", headers={**bearer, "Origin": ORIGIN},
                                     json={"title": "Базы данных"}), 403, "FORBIDDEN")
        created = iframe.post(f"/v1/groups/{self.group}/courses",
                              headers={**bearer, "Origin": ORIGIN, "X-CSRF-Token": csrf}, json={"title": "Базы данных"})
        self.assertEqual(created.status_code, 201, created.text)

    def test_typed_question_appends_and_generates_without_import_review(self):
        organizer, write = self.login(ADMIN)
        student, student_write = self.login(STUDENT)
        course = organizer.post(f"/v1/groups/{self.group}/courses", headers=write, json={"title": "Базы данных"}).json()
        course_id = course["id"]
        path = f"/v1/courses/{course_id}/tickets"
        old = self.db.execute("""
            INSERT INTO tickets (course_id, ordinal, question) VALUES (%s, 1, 'Старый вопрос')
            RETURNING id
        """, (course_id,)).fetchone()["id"]
        question = {"question": "Что такое внешние ключи?"}
        headers = {**write, "Idempotency-Key": "new-typed-question"}
        self.check_error(student.post(path, headers={**student_write, "Idempotency-Key": "student-key"},
                                      json=question), 403, "FORBIDDEN")
        accepted = organizer.post(path, headers=headers, json=question)
        self.assertEqual(accepted.status_code, 202)
        result = accepted.json()
        self.assertEqual(organizer.post(path, headers=headers, json=question).json(), result)
        self.check_error(organizer.post(path, headers=headers, json={"question": "Другой вопрос?"}),
                         409, "STATE_CONFLICT")
        self.check_error(organizer.post(path, headers={**write, "Idempotency-Key": "other-request"},
                                        json={"question": "Другой вопрос?"}), 409, "STATE_CONFLICT")
        import_path = "/v1/imports/" + result["importId"]
        self.assertEqual(organizer.get(import_path).json()["status"], "generating")

        def draft(messages):
            self.assertEqual(json.loads(messages[1]["content"])["question"], question["question"])
            self.assertEqual(json.loads(messages[1]["content"])["fragments"], [])
            return json.dumps({"answer": "Ссылка на допустимую запись.", "points": [
                {"text": text, "citation": None}
                for text in ("Ссылаются на запись", "Проверяют целостность", "Могут быть составными")
            ]})

        self.assertEqual(handle_rubric_job(self.db, self.claim("generate_rubric"), suggest=draft, model="qwen-test"),
                         "done")
        self.assertEqual(organizer.get(import_path).json()["status"], "ready")
        items = organizer.get(path).json()["items"]
        self.assertEqual([item["id"] for item in items], [str(old), result["ticketId"]])
        self.assertEqual(items[-1]["rubric"]["answer"], "Ссылка на допустимую запись.")
        self.assertEqual(len(items[-1]["rubric"]["points"]), 3)
        self.assertEqual(items[-1]["status"], "draft")

    def test_miniapp_backend_workflow_and_permissions(self):
        anonymous = self.client()
        self.assertIn("Билет дня", anonymous.get("/app/").text)
        self.assertEqual(anonymous.get("/app/app.js").status_code, 200)
        self.check_error(anonymous.get("/v1/groups"), 401, "AUTH_EXPIRED")
        self.check_error(anonymous.post("/v1/auth/telegram", headers={"Origin": ORIGIN},
            json={"initData": signed_data(ADMIN, datetime.now(timezone.utc) - timedelta(minutes=6))}), 401, "AUTH_EXPIRED")

        organizer, write = self.login(ADMIN)
        student, student_write = self.login(STUDENT)
        outsider, outsider_write = self.login(OUTSIDER)
        group_path = "/v1/groups/" + str(self.group)
        self.assertEqual(outsider.get("/v1/groups").json(), {"items": []})
        groups = organizer.get("/v1/groups")
        self.assertEqual(groups.json()["items"][0]["role"], "organizer")
        self.assertEqual(groups.headers["Cache-Control"], "no-store")
        self.check_error(student.post(group_path + "/courses", headers=student_write, json={"title": "БД"}), 403, "FORBIDDEN")
        self.check_error(outsider.post(group_path + "/courses", headers=outsider_write, json={"title": "БД"}), 404, "NOT_FOUND")
        self.check_error(organizer.post(group_path + "/courses", headers={"Origin": ORIGIN}, json={"title": "БД"}), 403, "FORBIDDEN")
        self.check_error(organizer.post(group_path + "/courses", headers={**write, "Origin": "https://other.invalid"},
                                        json={"title": "БД"}), 403, "FORBIDDEN")

        response = organizer.post(group_path + "/courses", headers=write, json={"title": "Базы данных"})
        self.assertEqual(response.status_code, 201, response.text)
        course = response.json()
        course_path = "/v1/courses/" + course["id"]
        self.assertEqual(organizer.get(course_path).json()["status"], "draft")
        self.check_error(student.get(course_path), 404, "NOT_FOUND")
        self.check_error(outsider.get(course_path + "/dashboard"), 404, "NOT_FOUND")
        self.check_error(organizer.patch(course_path, headers=write, json={"morningAt": "23:59", "eveningAt": "08:00"}),
                         400, "INVALID_INPUT")
        tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
        settings = {
            "examDate": (tomorrow + timedelta(days=1)).isoformat(), "timezone": "UTC",
            "morningAt": "09:00", "eveningAt": "20:00", "weekdays": [tomorrow.isoweekday()],
        }
        self.assertEqual(organizer.patch(course_path, headers=write, json=settings).status_code, 200)
        activation = {**write, "Idempotency-Key": "activate-tg03"}
        self.check_error(organizer.post(course_path + "/activate", headers=activation, json={}), 409, "STATE_CONFLICT")

        files = [("questionText", (None, "Что такое ключ?")), ("files[]", ("source.txt", b"Source notes", "text/plain"))]
        import_headers = {**write, "Idempotency-Key": "upload-tg03"}
        response = organizer.post(course_path + "/imports", headers=import_headers, files=files)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(organizer.post(course_path + "/imports", headers=import_headers, files=files).json(), response.json())
        import_path = "/v1/imports/" + response.json()["importId"]
        self.assertEqual(handle_import_job(self.db, self.claim("parse_import"), self.storage), "done")
        review = organizer.get(import_path).json()
        self.assertEqual(review["status"], "review")
        self.assertEqual(review["questions"][0]["text"], "Что такое ключ?")
        self.check_error(student.get(import_path), 403, "FORBIDDEN")
        confirm = organizer.post(import_path + "/confirm", headers={**write, "Idempotency-Key": "confirm-tg03"},
                                 json={"questions": review["questions"]})
        self.assertEqual(confirm.status_code, 202, confirm.text)
        self.assertEqual(handle_index_job(self.db, self.claim("index_import")), "done")
        self.assertEqual(handle_rubric_job(self.db, self.claim("generate_rubric")), "done")
        self.assertEqual(organizer.get(import_path).json()["status"], "ready")

        item = organizer.get(course_path + "/tickets").json()["items"][0]
        rubric_path = "/v1/tickets/" + item["id"] + "/rubric"
        rubric = {
            "baseVersion": item["version"], "answer": "Свойства ключа.", "approve": True, "acknowledgeUnsourced": True,
            "points": [{"id": f"p{i}", "text": label, "citation": None}
                       for i, label in enumerate(("Идентифицирует", "Уникален", "Нет NULL"), 1)],
        }
        self.check_error(student.put(rubric_path, headers=student_write, json=rubric), 403, "FORBIDDEN")
        self.assertEqual(organizer.put(rubric_path, headers=write, json=rubric).json()["status"], "approved")
        self.check_error(organizer.put(rubric_path, headers=write, json=rubric), 409, "STATE_CONFLICT")
        self.check_error(organizer.post(course_path + "/activate", headers=activation, json={}), 409, "LOAD_ACK_REQUIRED")
        # An acknowledgement of a smaller shortfall, shown before a schedule edit, does not start the course.
        stale = organizer.post(course_path + "/activate", headers={**write, "Idempotency-Key": "stale-load"},
                               json={"acknowledgeLoad": True, "acknowledgedMissing": 0})
        self.check_error(stale, 409, "LOAD_ACK_REQUIRED")
        self.assertEqual(stale.json()["error"]["projectedMissing"], 1)
        # A course without a publishable teaching date is not activated. The error comes before the workload
        # question, so the organizer is not asked to acknowledge a launch that cannot happen.
        with patch("app.miniapp.courses.first_publication", return_value=None):
            for acknowledge in (False, True):
                self.check_error(organizer.post(course_path + "/activate",
                                                headers={**write, "Idempotency-Key": f"no-date-{acknowledge}"},
                                                json={"acknowledgeLoad": acknowledge}), 400, "INVALID_INPUT")
        self.assertEqual(self.db.execute("SELECT state FROM courses WHERE id = %s", (course["id"],)).fetchone()["state"],
                         "draft")
        active = organizer.post(course_path + "/activate", headers=activation,
                                json={"acknowledgeLoad": True, "acknowledgedMissing": 1})
        first = datetime.combine(tomorrow, time(9), timezone.utc)
        self.assertEqual(active.json(), {"status": "active", "dailyTarget": 2, "approvedRubrics": 1,
                                         "firstPublicationAt": first.isoformat(), "timezone": "UTC"}, active.text)
        self.assertEqual(organizer.post(course_path + "/activate", headers=activation,
                                        json={"acknowledgeLoad": True}).json(), active.json())
        self.assertEqual(organizer.post(course_path + "/pause", headers=write).json()["status"], "paused")
        # Resuming also needs a morning the scheduler will publish, as activation does.
        with patch("app.miniapp.courses.first_publication", return_value=None):
            self.check_error(organizer.post(course_path + "/resume", headers=write), 400, "INVALID_INPUT")
        self.assertEqual(organizer.post(course_path + "/resume", headers=write).json()["status"], "active")

        assignment = self.db.execute("""
            INSERT INTO assignments (course_id, group_id, member_id, ticket_id, day, rubric_id, kind, state)
            SELECT course_id, %s, %s, id, current_date, approved_rubric_id, 'daily','answered'
            FROM tickets WHERE id = %s RETURNING id
        """, (self.group, self.people[STUDENT], UUID(item["id"]))).fetchone()["id"]
        result = Jsonb({"score": 5, "coveredIds": ["p1", "p2", "p3"], "missingIds": [], "errors": [], "feedback": "Верно."})
        attempt = self.db.execute("""
            INSERT INTO attempts (assignment_id, telegram_update_id, body, status, graded_at, result)
            VALUES (%s, 900000009101, 'Ответ ученика', 'graded', clock_timestamp(), %s) RETURNING id
        """, (assignment, result)).fetchone()["id"]
        cards = student.get(course_path + "/dashboard").json()
        self.assertEqual(cards["tickets"][0]["passes"], 1)
        self.assertNotIn("group", cards)
        self.assertEqual(organizer.get(course_path + "/dashboard").json()["group"]["responded"], 1)
        self.assertEqual(student.get(f"/v1/attempts/{attempt}").json()["covered"], ["Идентифицирует", "Уникален", "Нет NULL"])
        self.check_error(organizer.get(f"/v1/attempts/{attempt}"), 404, "NOT_FOUND")

    def test_next_course_can_start_when_previous_exam_has_begun(self):
        today = datetime.now(timezone.utc).date()
        exam_date = today + timedelta(days=30)
        organizer, write = self.login(ADMIN)
        student, _ = self.login(STUDENT)
        outsider, _ = self.login(OUTSIDER)

        def ready_course(title):
            course = self.db.execute("""
                INSERT INTO courses (group_id, title, exam_date, timezone, morning_at, evening_at, weekdays)
                VALUES (%s, %s, %s, 'UTC', '09:00', '20:00', '{1,2,3,4,5,6,7}') RETURNING id
            """, (self.group, title, exam_date)).fetchone()["id"]
            ticket = self.db.execute("""
                INSERT INTO tickets (course_id, ordinal, question, state)
                VALUES (%s, 1, 'Что такое ключ?', 'approved') RETURNING id
            """, (course,)).fetchone()["id"]
            rubric = self.db.execute("""
                INSERT INTO rubrics (ticket_id, version, state, answer, source_status, points)
                VALUES (%s, 1, 'approved', 'Идентификатор.', 'unsourced', %s) RETURNING id
            """, (ticket, Jsonb([{"id": f"p{i}", "text": f"Критерий {i}"} for i in range(1, 4)]))).fetchone()["id"]
            self.db.execute("UPDATE tickets SET approved_rubric_id = %s WHERE id = %s", (rubric, ticket))
            return course, ticket, rubric

        old, ticket, rubric = ready_course("Первый курс")
        new, _, _ = ready_course("Следующий курс")
        old_path = f"/v1/courses/{old}"
        new_path = f"/v1/courses/{new}"
        self.assertEqual(organizer.post(old_path + "/activate", headers={**write, "Idempotency-Key": "first-course"},
                                        json={}).status_code, 200)
        self.assertEqual(organizer.post(old_path + "/pause", headers=write).json(), {"status": "paused"})
        activation = {**write, "Idempotency-Key": "next-course"}
        self.check_error(organizer.post(new_path + "/activate", headers=activation, json={}), 409, "STATE_CONFLICT")

        assignment_day = today - timedelta(days=1)
        assignment = self.db.execute("""
            INSERT INTO assignments (course_id, group_id, member_id, ticket_id, day, rubric_id, kind, state, dm_message_id)
            VALUES (%s, %s, %s, %s, %s, %s, 'daily', 'open', 19) RETURNING id
        """, (old, self.group, self.people[STUDENT], ticket, assignment_day, rubric)).fetchone()["id"]
        self.db.execute("""
            INSERT INTO repeats (course_id, group_id, ticket_id, due_day, step) VALUES (%s, %s, %s, %s, 1)
        """, (old, self.group, ticket, assignment_day))
        self.db.execute("UPDATE courses SET exam_date = %s WHERE id = %s", (today, old))

        response = organizer.post(new_path + "/activate", headers=activation, json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "active")
        self.assertEqual(organizer.get(old_path).json()["status"], "closed")
        self.assertEqual(self.db.execute("SELECT state FROM repeats WHERE course_id = %s", (old,)).fetchone()["state"],
                         "closed")
        group = student.get("/v1/groups").json()["items"][0]
        self.assertEqual(group["activeCourseId"], str(new))
        self.assertEqual([(item["id"], item["status"]) for item in group["courses"]],
                         [(str(new), "active"), (str(old), "closed")])
        self.check_error(outsider.get(old_path + "/dashboard"), 404, "NOT_FOUND")

        with self.db.transaction(), self.db.cursor() as cursor:
            event = StudyEvent("answer", STUDENT, STUDENT, text="Ответ принят до экзамена.", message_id=19)
            accept_answer(cursor, 900000009102, event, datetime.combine(assignment_day, time(23, 59), timezone.utc))
            attempt = cursor.execute("""
                UPDATE attempts SET status = 'graded', result = '{"score": 4}', graded_at = clock_timestamp()
                WHERE assignment_id = %s AND status = 'submitted' RETURNING id
            """, (assignment,)).fetchone()
            self.assertIsNotNone(attempt)
        self.assertEqual(student.get(old_path + "/dashboard").json()["tickets"][0]["lastScore"], 4)
        self.assertEqual(student.get(f"/v1/attempts/{attempt['id']}").json()["score"], 4)

    def test_teacher_invite_is_bound_to_connected_member(self):
        organizer, write = self.login(ADMIN)
        response = organizer.post(f"/v1/groups/{self.group}/teacher-invites",
                                  headers=write, json={"memberId": str(self.people[STUDENT])})
        self.assertEqual(response.status_code, 201, response.text)
        secret = parse_qs(urlsplit(response.json()["startUrl"]).query)["start"][0]

        class TestBot:
            def get_member(self, chat_id, user_id):
                return {"status": "member"}

        store_update(self.db, Update(update_id=900000009100, message={
            "chat": {"id": STUDENT, "type": "private"}, "from": {"id": STUDENT}, "text": "/start " + secret,
        }))
        self.assertEqual(handle_update_job(self.db, self.claim("telegram_update"), TestBot()), "done")
        student, _ = self.login(STUDENT)
        self.assertEqual(student.get("/v1/groups").json()["items"][0]["role"], "teacher")
        self.assertEqual(self.db.execute("""
            SELECT count(*) AS count FROM action_tokens
            WHERE group_id = %s AND kind = 'teacher' AND consumed_at IS NOT NULL
        """, (self.group,)).fetchone()["count"], 1)


    def test_teacher_invite_rechecks_an_organizer_revoked_during_the_bot_name_lookup(self):
        organizer, write = self.login(ADMIN)

        def revoke_during_lookup():
            # getMe can take seconds, and a leave event can revoke the organizer meanwhile.
            self.db.execute("UPDATE memberships SET state = 'removed' WHERE id = %s", (self.people[ADMIN],))
            return "bilet_test_bot"

        with patch("app.miniapp.routes.get_bot_name", side_effect=revoke_during_lookup):
            response = organizer.post(f"/v1/groups/{self.group}/teacher-invites",
                                      headers=write, json={"memberId": str(self.people[STUDENT])})
        self.check_error(response, 403, "FORBIDDEN")
        self.assertEqual(self.db.execute("""
            SELECT count(*) AS count FROM action_tokens WHERE group_id = %s AND kind = 'teacher'
        """, (self.group,)).fetchone()["count"], 0)


class OriginTests(unittest.TestCase):
    def test_configured_address_is_compared_as_a_browser_origin(self):
        self.assertEqual(web_origin("https://Example.org:443/app/"), "https://example.org")
        self.assertEqual(web_origin("http://localhost:80/"), "http://localhost")
        self.assertEqual(web_origin("https://example.org:8443/app/"), "https://example.org:8443")
        self.assertEqual(web_origin("http://[::1]:8000/"), "http://[::1]:8000")
        for broken in ("ftp://example.org/", "https://example.org:99999/", "https:///app/", ""):
            self.assertIsNone(web_origin(broken), broken)
