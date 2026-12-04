import os
import unittest
from datetime import datetime, timedelta, timezone
from itertools import count
from threading import Event
from unittest.mock import patch

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.miniapp.courses import require_member
from app.miniapp.errors import ApiError
from app.queue import claim_job
from app.telegram.__main__ import main as register_webhook
from app.telegram.api import TelegramError
from app.telegram.delivery import open_assignment, scheduled_message
from app.telegram.jobs import handle_update_job
from app.telegram.membership import main as check_memberships, reconcile_memberships
from app.telegram.onboarding import issue_start_url, token_hash
from app.telegram.webhook import Update, store_update


GROUP = -1009000012011
OWNER = 900001201111
STUDENT = 900001201112
OUTSIDER = 900001201113


class FakeMembershipBot:
    def __init__(self):
        self.members = {
            (GROUP, OWNER): {"status": "administrator"},
            (GROUP, STUDENT): {"status": "member"},
        }

    def get_member(self, chat_id, user_id):
        member = self.members.get((chat_id, user_id))
        if member is None:
            raise TelegramError(403)
        return member


class WebhookSubscriptionTests(unittest.TestCase):
    def test_subscribes_to_group_member_updates(self):
        url = "https://bilet.test/telegram/webhook"
        with (patch("sys.argv", ["telegram", url]), patch("app.telegram.__main__.load_dotenv"),
              patch.dict(os.environ, TELEGRAM_BOT_TOKEN="test", TELEGRAM_WEBHOOK_SECRET="test"),
              patch("app.telegram.__main__.BotAPI") as bot):
            bot.return_value.call.return_value = True
            register_webhook()
        method, data = bot.return_value.call.call_args.args
        self.assertEqual(method, "setWebhook")
        self.assertIn("chat_member", data["allowed_updates"])
        self.assertNotIn("drop_pending_updates", data)


@unittest.skipUnless(os.getenv("BILET_TEST_DATABASE_URL"), "Requires test PostgreSQL")
class TelegramMembershipTests(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(os.environ["BILET_TEST_DATABASE_URL"], autocommit=True, row_factory=dict_row)
        self.addCleanup(self.db.close)
        self.enterContext(self.db.transaction(force_rollback=True))
        self.bot = FakeMembershipBot()
        self.sequence = count(900000012100)
        self.now = datetime.now(timezone.utc)
        self.group = self.db.execute("""
            INSERT INTO study_groups (telegram_chat_id, title) VALUES (%s, 'Тестовая группа') RETURNING id
        """, (GROUP,)).fetchone()["id"]
        for user_id, role in ((OWNER, "organizer"), (STUDENT, "student")):
            user = self.db.execute("""
                INSERT INTO users (telegram_user_id, dm_chat_id) VALUES (%s, %s) RETURNING id
            """, (user_id, user_id)).fetchone()["id"]
            member = self.db.execute("""
                INSERT INTO memberships (group_id, user_id, role, alias, rank_opt_in)
                VALUES (%s, %s, %s, %s, true) RETURNING id
            """, (self.group, user, role, role)).fetchone()["id"]
            if user_id == STUDENT:
                self.user, self.member = user, member

    def update(self, payload, *, update_id=None):
        update_id = next(self.sequence) if update_id is None else update_id
        store_update(self.db, Update(update_id=update_id, **payload))
        job = claim_job(self.db, ("telegram_update",), 60)
        self.assertIsNotNone(job)
        self.assertEqual(job.payload["updateId"], update_id)
        self.assertEqual(handle_update_job(self.db, job, self.bot), "done")

    def membership_event(self, status, *, at=None, user_id=STUDENT, update_id=None, previous=None, **member_fields):
        self.update({"chat_member": {
            "chat": {"type": "supergroup", "id": GROUP},
            "from": {"id": OWNER},
            "date": int((at or self.now).timestamp()),
            "old_chat_member": {"status": previous, "user": {"id": user_id}} if previous else None,
            "new_chat_member": {"status": status, "user": {"id": user_id}, **member_fields},
        }}, update_id=update_id)

    def state(self):
        return self.db.execute("SELECT state FROM memberships WHERE id = %s", (self.member,)).fetchone()["state"]

    def assignment(self):
        day = self.now.date()
        course = self.db.execute("""
            INSERT INTO courses (group_id, title, exam_date, timezone, morning_at, evening_at, weekdays)
            VALUES (%s, 'Тестовый курс', %s, 'UTC', '09:00', '20:00', ARRAY[1,2,3,4,5,6,7]::smallint[])
            RETURNING id
        """, (self.group, day + timedelta(days=7))).fetchone()["id"]
        ticket = self.db.execute("""
            INSERT INTO tickets (course_id, ordinal, question)
            VALUES (%s, 1, 'Пример вопроса?') RETURNING id
        """, (course,)).fetchone()["id"]
        points = Jsonb([{"id": f"p{i}", "text": f"Критерий {i}", "citation": None} for i in range(1, 4)])
        rubric = self.db.execute("""
            INSERT INTO rubrics (ticket_id, version, state, answer, points, source_status)
            VALUES (%s, 1, 'approved', 'Учебный ответ', %s, 'unsourced') RETURNING id
        """, (ticket, points)).fetchone()["id"]
        self.db.execute("UPDATE tickets SET approved_rubric_id = %s, state = 'approved' WHERE id = %s",
                        (rubric, ticket))
        self.db.execute("UPDATE courses SET state = 'active' WHERE id = %s", (course,))
        return self.db.execute("""
            INSERT INTO assignments (course_id, group_id, member_id, ticket_id, day, kind, rubric_id, state, dm_message_id)
            VALUES (%s, %s, %s, %s, %s, 'daily', %s, 'open', 42) RETURNING id
        """, (course, self.group, self.member, ticket, day, rubric)).fetchone()["id"]

    def verified_join(self):
        with self.db.cursor() as cursor:
            link = issue_start_url(cursor, self.group, "example_bot", self.now + timedelta(minutes=5), "join")
        token = link.split("start=", 1)[1]
        self.update({"message": {
            "chat": {"id": STUDENT, "type": "private"}, "from": {"id": STUDENT},
            "text": f"/start {token}",
        }})

    def test_chat_migration_preserves_course_and_redirects_existing_publication(self):
        old_id = -9000012011
        self.db.execute("UPDATE study_groups SET telegram_chat_id = %s WHERE id = %s", (old_id, self.group))
        assignment = self.assignment()
        issued = self.db.execute("SELECT course_id, day, ticket_id FROM assignments WHERE id = %s",
                                 (assignment,)).fetchone()
        group_day = self.db.execute("""
            INSERT INTO group_days (course_id, day, ticket_id, state)
            VALUES (%s, %s, %s, 'open') RETURNING id
        """, (issued["course_id"], issued["day"], issued["ticket_id"])).fetchone()["id"]
        payload = {"courseId": str(issued["course_id"]), "groupDayId": str(group_day),
                   "day": issued["day"].isoformat(), "chatId": old_id,
                   "expiresAt": (self.now + timedelta(hours=1)).isoformat()}

        self.update({"message": {"chat": {"id": old_id, "type": "group"}, "migrate_to_chat_id": GROUP}})
        self.update({"message": {"chat": {"id": GROUP, "type": "supergroup"}, "migrate_from_chat_id": old_id}})

        binding = self.db.execute("SELECT id FROM study_groups WHERE telegram_chat_id = %s", (GROUP,)).fetchone()
        self.assertEqual(binding["id"], self.group)
        self.assertEqual(require_member(self.db, self.user, self.group)["id"], self.member)
        with self.db.cursor() as cursor:
            self.assertEqual(open_assignment(cursor, assignment)["course_id"], issued["course_id"])
            message = scheduled_message(cursor, "deliver_morning", payload, "example_bot")
        self.assertEqual(message.payload["chat_id"], GROUP)

    def test_chat_migration_from_supergroup_update_alone(self):
        old_id = -9000012011
        self.db.execute("UPDATE study_groups SET telegram_chat_id = %s WHERE id = %s", (old_id, self.group))
        self.update({"message": {"chat": {"id": GROUP, "type": "supergroup"}, "migrate_from_chat_id": old_id}})
        self.assertEqual(self.db.execute("SELECT telegram_chat_id FROM study_groups WHERE id = %s",
                                         (self.group,)).fetchone()["telegram_chat_id"], GROUP)

    def test_chat_migration_does_not_overwrite_an_existing_destination(self):
        old_id = -9000012011
        self.db.execute("INSERT INTO study_groups (telegram_chat_id, title) VALUES (%s, 'Обычная группа')",
                        (old_id,))
        self.update({"message": {"chat": {"id": old_id, "type": "group"}, "migrate_to_chat_id": GROUP}})
        self.assertEqual(self.db.execute("SELECT telegram_chat_id FROM study_groups WHERE id = %s",
                                         (self.group,)).fetchone()["telegram_chat_id"], GROUP)
        self.assertIsNotNone(self.db.execute("SELECT id FROM study_groups WHERE telegram_chat_id = %s",
                                            (old_id,)).fetchone())

    def test_removed_member_cannot_open_or_answer_an_existing_ticket(self):
        assignment = self.assignment()
        self.assertEqual(require_member(self.db, self.user, self.group)["id"], self.member)
        with self.db.cursor(row_factory=dict_row) as cursor:
            self.assertIsNotNone(open_assignment(cursor, assignment))
        self.membership_event("kicked")
        with self.assertRaises(ApiError) as denied:
            require_member(self.db, self.user, self.group)
        self.assertEqual(denied.exception.status, 404)
        with self.db.cursor(row_factory=dict_row) as cursor:
            self.assertIsNone(open_assignment(cursor, assignment))
        self.update({"message": {
            "chat": {"id": STUDENT, "type": "private"}, "from": {"id": STUDENT},
            "text": "Учебный ответ", "reply_to_message": {"message_id": 42},
        }})
        self.assertIsNone(self.db.execute("SELECT id FROM attempts WHERE assignment_id = %s", (assignment,)).fetchone())
        self.assertEqual(self.db.execute("SELECT state FROM assignments WHERE id = %s",
                                         (assignment,)).fetchone()["state"], "open")
        member = self.db.execute("SELECT role, state, rank_opt_in FROM memberships WHERE id = %s",
                                 (self.member,)).fetchone()
        self.assertEqual(member, {"role": "student", "state": "removed", "rank_opt_in": True})

    def test_rejoin_requires_verification_and_stale_leave_is_ignored(self):
        self.membership_event("restricted", is_member=False, at=self.now - timedelta(seconds=4))
        self.assertEqual(self.state(), "removed")
        self.membership_event("member", at=self.now - timedelta(seconds=3))
        self.assertEqual(self.state(), "removed")
        self.verified_join()
        self.assertEqual(self.state(), "active")
        self.membership_event("left", at=self.now - timedelta(seconds=2))
        self.assertEqual(self.state(), "active")
        self.assertEqual(require_member(self.db, self.user, self.group)["id"], self.member)

    def test_out_of_order_update_at_same_second_and_unlinked_member(self):
        self.membership_event("restricted", is_member=True, update_id=900000012191)
        self.membership_event("left", update_id=900000012190)
        self.membership_event("member", user_id=OUTSIDER)
        self.assertEqual(self.state(), "active")
        self.assertIsNone(self.db.execute("SELECT id FROM users WHERE telegram_user_id = %s", (OUTSIDER,)).fetchone())

    def test_rejoin_received_before_leave_does_not_preserve_old_access(self):
        self.membership_event("member", previous="left", at=self.now - timedelta(seconds=2))
        self.membership_event("left", previous="member", at=self.now - timedelta(seconds=3))
        self.assertEqual(self.state(), "removed")
        self.verified_join()
        self.assertEqual(self.state(), "active")

    def test_organizer_cannot_restore_role_as_ordinary_member(self):
        self.db.execute("UPDATE memberships SET role = 'organizer' WHERE id = %s", (self.member,))
        self.membership_event("left", at=self.now - timedelta(seconds=2))
        self.verified_join()
        self.assertEqual(self.state(), "removed")

    def role(self):
        return self.db.execute("SELECT role FROM memberships WHERE id = %s", (self.member,)).fetchone()["role"]

    def test_active_teacher_keeps_the_role_after_opening_the_group_link(self):
        self.db.execute("UPDATE memberships SET role = 'teacher' WHERE id = %s", (self.member,))
        self.verified_join()
        self.assertEqual((self.state(), self.role()), ("active", "teacher"))

    def test_removed_teacher_returns_through_the_group_link_as_a_student(self):
        self.db.execute("UPDATE memberships SET role = 'teacher' WHERE id = %s", (self.member,))
        self.membership_event("kicked", at=self.now - timedelta(seconds=3))
        self.membership_event("member", previous="kicked", at=self.now - timedelta(seconds=2))
        self.assertEqual(self.state(), "removed")
        self.verified_join()
        self.assertEqual((self.state(), self.role()), ("active", "student"))
        with self.assertRaises(ApiError):
            require_member(self.db, self.user, self.group, ("organizer", "teacher"))

    def test_link_opened_before_a_queued_leave_and_return_does_not_hide_them(self):
        self.db.execute("UPDATE memberships SET role = 'teacher' WHERE id = %s", (self.member,))
        # The teacher left and came back. The link check sees them in the group before the events are handled.
        self.verified_join()
        self.membership_event("left", previous="member", at=self.now - timedelta(seconds=3))
        self.membership_event("member", previous="left", at=self.now - timedelta(seconds=2))
        self.assertEqual(self.state(), "removed")

    def start(self, token):
        self.update({"message": {
            "chat": {"id": STUDENT, "type": "private"}, "from": {"id": STUDENT}, "text": f"/start {token}",
        }})

    def teacher_invitation(self):
        with self.db.cursor() as cursor:
            link = issue_start_url(cursor, self.group, "example_bot", self.now + timedelta(hours=1), "teacher",
                                   self.member)
        return link.split("start=", 1)[1]

    def invitation_consumed(self, token):
        return self.db.execute("SELECT consumed_at IS NOT NULL AS consumed FROM action_tokens WHERE token_hash = %s",
                               (token_hash(token),)).fetchone()["consumed"]

    def test_accepting_one_teacher_invitation_voids_the_others(self):
        first, second = self.teacher_invitation(), self.teacher_invitation()
        self.start(first)
        self.assertEqual((self.state(), self.role()), ("active", "teacher"))
        self.assertTrue(self.invitation_consumed(second))
        self.membership_event("left", previous="member", at=self.now - timedelta(seconds=3))
        self.membership_event("member", previous="left", at=self.now - timedelta(seconds=2))
        self.verified_join()
        self.assertEqual((self.state(), self.role()), ("active", "student"))
        self.start(second)
        self.assertEqual(self.role(), "student")

    def test_returning_member_cannot_use_an_invitation_issued_before_the_revocation(self):
        # Access was revoked before invitations were voided on revocation, and a second link is still open.
        self.db.execute("UPDATE memberships SET role = 'teacher', state = 'removed' WHERE id = %s", (self.member,))
        pending = self.teacher_invitation()
        self.verified_join()
        self.assertEqual((self.state(), self.role()), ("active", "student"))
        self.assertTrue(self.invitation_consumed(pending))
        self.start(pending)
        self.assertEqual(self.role(), "student")

    def test_leaving_the_group_voids_open_teacher_invitations(self):
        # The role was granted before invitations were voided on acceptance, and a second link is still open.
        self.db.execute("UPDATE memberships SET role = 'teacher' WHERE id = %s", (self.member,))
        pending = self.teacher_invitation()
        self.membership_event("left", previous="member", at=self.now - timedelta(seconds=3))
        # The leave itself voids the link, before any return through the group link.
        self.assertTrue(self.invitation_consumed(pending))
        self.membership_event("member", previous="left", at=self.now - timedelta(seconds=2))
        self.verified_join()
        self.assertEqual((self.state(), self.role()), ("active", "student"))
        self.start(pending)
        self.assertEqual(self.role(), "student")

    def test_reconciliation_does_not_hide_a_queued_leave_and_rejoin(self):
        self.db.execute("UPDATE memberships SET role = 'organizer' WHERE id = %s", (self.member,))
        queued = []
        for status, previous, seconds in (("left", "member", 3), ("member", "left", 2)):
            update_id = next(self.sequence)
            queued.append(update_id)
            store_update(self.db, Update(update_id=update_id, chat_member={
                "chat": {"type": "supergroup", "id": GROUP}, "from": {"id": OWNER},
                "date": int((self.now - timedelta(seconds=seconds)).timestamp()),
                "old_chat_member": {"status": previous, "user": {"id": STUDENT}},
                "new_chat_member": {"status": status, "user": {"id": STUDENT}},
            }))
        # Reconciliation runs before the worker handles the events and sees the user back in the group.
        def watermark():
            return self.db.execute("""
                SELECT telegram_member_at, telegram_member_update_id FROM memberships WHERE id = %s
            """, (self.member,)).fetchone()

        before = watermark()
        with patch("app.telegram.membership.sleep"):
            reconcile_memberships(self.db, self.bot)
        self.assertEqual((self.state(), watermark()), ("active", before))
        # Both events were queued in one transaction, so they share run_at and come in either order.
        handled = []
        for _ in queued:
            job = claim_job(self.db, ("telegram_update",), 60)
            handled.append(job.payload["updateId"])
            self.assertEqual(handle_update_job(self.db, job, self.bot), "done")
        self.assertCountEqual(handled, queued)
        # A rejoin does not restore the organizer role.
        self.assertEqual(self.state(), "removed")

    def bot_status_event(self, old, new):
        update_id = next(self.sequence)
        self.update({"my_chat_member": {
            "chat": {"type": "supergroup", "id": GROUP}, "from": {"id": OWNER},
            "date": int(self.now.timestamp()),
            "old_chat_member": {"status": old, "user": {"id": 1, "is_bot": True}},
            "new_chat_member": {"status": new, "user": {"id": 1, "is_bot": True}},
        }}, update_id=update_id)
        return self.db.execute("""
            SELECT payload FROM jobs WHERE key LIKE %s ORDER BY key
        """, (f"telegram_reply:{update_id}:rights-%",)).fetchall()

    def test_lost_administrator_rights_warn_active_organizers(self):
        warnings = self.bot_status_event("administrator", "member")
        self.assertEqual([row["payload"]["chat_id"] for row in warnings], [OWNER])
        self.assertIn("Тестовая группа", warnings[0]["payload"]["text"])
        self.assertIn("права администратора", warnings[0]["payload"]["text"])
        self.assertEqual(self.bot_status_event("member", "administrator"), [])
        self.assertEqual(self.bot_status_event("member", "left"), [])

    def test_reconciliation_stops_when_the_worker_stops(self):
        stop = Event()
        calls = []

        def get_member(chat_id, user_id):
            calls.append(user_id)
            stop.set()
            return {"status": "member"}

        self.bot.get_member = get_member
        # A stop requested before the check starts makes no Telegram request.
        stop.set()
        self.assertEqual(reconcile_memberships(self.db, self.bot, stop=stop),
                         {"checked": 0, "removed": 0, "unverified": 0, "unreachable": 0})
        self.assertEqual(calls, [])
        # A stop requested during the check ends it after the current member.
        stop.clear()
        self.assertEqual(reconcile_memberships(self.db, self.bot, stop=stop),
                         {"checked": 1, "removed": 0, "unverified": 0, "unreachable": 0})
        self.assertEqual(len(calls), 1)

    def test_reconciliation_applies_only_confirmed_telegram_status(self):
        self.bot.members[(GROUP, STUDENT)] = {"status": "left"}
        del self.bot.members[(GROUP, OWNER)]
        with patch("app.telegram.membership.sleep"):
            summary = reconcile_memberships(self.db, self.bot)
        self.assertEqual(summary["removed"], 1)
        self.assertGreaterEqual(summary["unreachable"], 1)
        self.assertEqual(self.state(), "removed")
        owner = self.db.execute("""
            SELECT m.state FROM memberships AS m JOIN users AS u ON u.id = m.user_id
            WHERE m.group_id = %s AND u.telegram_user_id = %s
        """, (self.group, OWNER)).fetchone()
        self.assertEqual(owner["state"], "active")

    def test_reconciliation_reports_groups_the_bot_cannot_reach_apart(self):
        # The bot was removed from the group. Telegram refuses the check, and repeating it would not help.
        self.bot.members.clear()
        with patch("app.telegram.membership.sleep"):
            summary = reconcile_memberships(self.db, self.bot)
        self.assertGreaterEqual(summary["unreachable"], 2)
        self.assertEqual((summary["unverified"], summary["removed"]), (0, 0))
        self.assertEqual(self.state(), "active")

        # A server error, or a 400 such as the one after the group became a supergroup, does not show that the
        # bot lost the group. Such members stay unverified and the worker repeats the check.
        for error in (TelegramError(502), TelegramError(400, migrate_to=-1009000012099), TelegramError(400)):
            def unavailable(chat_id, user_id, error=error):
                raise error

            self.bot.get_member = unavailable
            with self.subTest(code=error.code, migrate_to=error.migrate_to), patch("app.telegram.membership.sleep"):
                summary = reconcile_memberships(self.db, self.bot)
                self.assertGreaterEqual(summary["unverified"], 2)
                self.assertEqual(summary["unreachable"], 0)

    def test_restore_check_fails_only_for_members_that_can_be_checked_again(self):
        env = {"DATABASE_URL": os.environ["BILET_TEST_DATABASE_URL"], "TELEGRAM_BOT_TOKEN": "test"}
        for error, failed in ((TelegramError(403), False), (TelegramError(), True), (TelegramError(400), True)):
            with self.subTest(code=error.code), patch.dict(os.environ, env), patch("sys.argv", ["membership"]), \
                    patch("app.telegram.membership.load_dotenv"), patch("app.telegram.membership.sleep"), \
                    patch("app.telegram.membership.BotAPI") as bot, patch("sys.stdout"), \
                    patch("sys.stderr") as stderr:
                bot.return_value.get_member.side_effect = error
                if failed:
                    with self.assertRaises(SystemExit) as stopped:
                        check_memberships()
                    self.assertEqual(stopped.exception.code, 1)
                else:
                    # A group without the bot does not block the restoration, but the operator is told about it.
                    check_memberships()
                    warning = "".join(call.args[0] for call in stderr.write.call_args_list)
                    self.assertIn("the bot has no access to their groups", warning)
