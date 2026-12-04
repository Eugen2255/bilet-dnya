from dataclasses import dataclass
from datetime import datetime, timedelta
from unicodedata import normalize
from uuid import UUID

from psycopg import Cursor
from psycopg.types.json import Jsonb

from app.practice import ensure_portion
from app.privacy import confirm_deletion, lock_digest_ratings, request_deletion
from app.queue import enqueue_delivery
from app.reviews import APPEAL_WINDOW, report_rubric, request_appeal
from app.settings import settings
from app.telegram.onboarding import mini_app_button, reply


CALLBACK_ANSWER_WINDOW = timedelta(seconds=15)


@dataclass(frozen=True)
class StudyEvent:
    kind: str
    user_id: int
    chat_id: int
    text: str = ""
    message_id: int | None = None
    callback_id: str = ""
    # Text and Unix time of the bot message the answer replies to. Telegram fills both, and only the bot
    # and the student write in a private chat.
    prompt_text: str = ""
    prompt_sent_at: int | None = None


def study_event(update: dict) -> StudyEvent | None:
    callback = update.get("callback_query")
    message = callback.get("message") if isinstance(callback, dict) else update.get("message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat")
    sender = callback.get("from") if isinstance(callback, dict) else message.get("from")
    if (not isinstance(chat, dict) or chat.get("type") != "private" or type(chat.get("id")) is not int
            or not isinstance(sender, dict) or type(sender.get("id")) is not int or sender.get("is_bot")):
        return None
    user_id, chat_id = sender["id"], chat["id"]
    if isinstance(callback, dict):
        data, callback_id = callback.get("data"), callback.get("id")
        if isinstance(data, str) and isinstance(callback_id, str):
            return StudyEvent("callback", user_id, chat_id, text=data, callback_id=callback_id)
        return None
    target = message.get("reply_to_message")
    target_id = target.get("message_id") if isinstance(target, dict) else None
    text = message.get("text")
    if isinstance(text, str):
        command = text.strip()
        first, _, argument = command.partition(" ")
        # Only this bot and the student write in a private chat, so a command is ours whatever @name follows it.
        name = first.partition("@")[0]
        if name == "/today":
            return StudyEvent("today", user_id, chat_id)
        if name == "/app":
            return StudyEvent("app", user_id, chat_id)
        if name == "/delete_me":
            return StudyEvent("delete_me", user_id, chat_id)
        if name == "/rating":
            return StudyEvent("rating", user_id, chat_id, text=argument.strip().lower())
        if command.startswith("/") and target_id is None:
            return None
    author = target.get("from") if isinstance(target, dict) else None
    by_bot = isinstance(author, dict) and author.get("is_bot") is True
    prompt, sent_at = (target.get("text"), target.get("date")) if by_bot else (None, None)
    return StudyEvent("answer", user_id, chat_id, text=text if isinstance(text, str) else "",
                      message_id=target_id if type(target_id) is int else None,
                      prompt_text=prompt if isinstance(prompt, str) else "",
                      prompt_sent_at=sent_at if type(sent_at) is int else None)


def prompt_text(ordinal: int, question: str) -> str:
    return f"Билет {ordinal}. {question}\n\nОтветьте на это сообщение в 2–3 предложениях."


def portion_markup(assignments: list[dict]) -> dict:
    return {"inline_keyboard": [[
        {"text": f"Билет {row['ordinal']} · {row['question'][:42]}", "callback_data": f"ticket:{row['id']}"}
    ] for row in assignments]}


def portion_forecast(plan: dict) -> str:
    lines = []
    target, assigned = plan["daily_target"], plan["assigned_count"]
    if assigned < target:
        lines.append(f"Сегодня доступно {assigned} заданий из дневной цели {target}.")
    if plan["projected_missing"]:
        lines.append(f"До экзамена может не хватить {plan['projected_missing']} проходов по билетам.")
    return "\n".join(lines)


def show_today(
    cursor: Cursor, update_id: int, user_id: int, chat_id: int, *, group_id: UUID | None = None
) -> None:
    courses = cursor.execute("""
        SELECT c.*, d.day, d.ticket_id, m.id AS member_id
        FROM users AS u JOIN memberships AS m ON m.user_id = u.id
        JOIN courses AS c ON c.group_id = m.group_id
        JOIN group_days AS d ON d.course_id = c.id
            AND d.day = (statement_timestamp() AT TIME ZONE c.timezone)::date
        WHERE u.telegram_user_id = %s AND u.dm_chat_id = %s
            AND m.state = 'active' AND m.role = 'student' AND c.state = 'active'
            AND (%s::uuid IS NULL OR m.group_id = %s)
            AND (d.ticket_id IS NOT NULL OR d.state = 'open')
        ORDER BY c.id
    """, (user_id, chat_id, group_id, group_id)).fetchall()
    forecasts = []
    for course in courses:
        plan = ensure_portion(cursor, course, course["member_id"], course["day"], course["ticket_id"])
        if plan and (notice := portion_forecast(plan)):
            forecasts.append(f"{course['title']}\n{notice}" if len(courses) > 1 else notice)
    assignments = cursor.execute("""
        SELECT a.id, a.course_id, t.question, t.ordinal, a.state, c.state AS course_state,
            r.state AS rubric_state, p.id AS attempt_id, p.status AS attempt_status
        FROM assignments AS a JOIN courses AS c ON c.id = a.course_id
        JOIN memberships AS m ON m.id = a.member_id
        JOIN users AS u ON u.id = m.user_id
        JOIN tickets AS t ON t.id = a.ticket_id
        JOIN rubrics AS r ON r.id = a.rubric_id
        LEFT JOIN attempts AS p ON p.assignment_id = a.id
        WHERE u.telegram_user_id = %s AND u.dm_chat_id = %s AND m.state = 'active'
            AND (m.role = 'student' OR p.id IS NOT NULL)
            AND a.day = (statement_timestamp() AT TIME ZONE c.timezone)::date
            AND (%s::uuid IS NULL OR m.group_id = %s)
        ORDER BY a.course_id, CASE a.kind WHEN 'repeat' THEN 0 ELSE 1 END, t.ordinal
    """, (user_id, chat_id, group_id, group_id)).fetchall()

    open_tickets = [
        row for row in assignments if row["state"] == "open" and row["course_state"] == "active"
        and row["rubric_state"] == "approved" and row["attempt_id"] is None
    ]
    ready = [row["attempt_id"] for row in assignments if row["attempt_status"] in {"graded", "failed"}]
    if any(row["rubric_state"] == "revoked" and row["attempt_id"] is None for row in assignments):
        forecasts.append("Эталон одного из билетов проверяет преподаватель.")
    recovered = False
    if not assignments and group_id is None:
        # Without tickets today, /today still recovers a recent result while it can be appealed.
        # Older results stay in the Mini App, so the student is not sent a weeks-old grade.
        previous = cursor.execute("""
            SELECT p.id FROM attempts AS p JOIN assignments AS a ON a.id = p.assignment_id
            JOIN memberships AS m ON m.id = a.member_id JOIN users AS u ON u.id = m.user_id
            WHERE u.telegram_user_id = %s AND u.dm_chat_id = %s AND m.state = 'active'
                AND p.status IN ('graded', 'failed')
                AND COALESCE(p.graded_at, p.submitted_at) >= statement_timestamp() - %s
            ORDER BY p.submitted_at DESC, p.id DESC LIMIT 1
        """, (user_id, chat_id, APPEAL_WINDOW)).fetchone()
        if previous:
            ready, recovered = [previous["id"]], True
    for attempt_id in ready:
        enqueue_delivery(cursor, f"today_grade:{update_id}:{attempt_id}", "deliver_grade",
                         {"attemptId": str(attempt_id)})
    # Forecasts name courses and buttons carry their tickets, so the menu depends on all of them.
    shown = sorted({str(course["id"]) for course in courses} | {str(row["course_id"]) for row in assignments})
    if open_tickets:
        reply(cursor, update_id, chat_id, "\n\n".join(["Выберите билет."] + forecasts),
              portion_markup(open_tickets), slot="today", courses=shown)
    elif ((not ready or recovered) and group_id is None) or forecasts:
        waiting = any(row["attempt_status"] == "submitted" for row in assignments)
        status = "Ответ принят, проверяем." if waiting else "На сегодня пока нет доступных билетов."
        if recovered:
            status += " Последний результат пришлю отдельным сообщением."
        reply(cursor, update_id, chat_id, "\n\n".join([status, *forecasts]), slot="today", courses=shown)


def prompt_receipt_pending(cursor: Cursor, event: StudyEvent, received_at: datetime) -> bool:
    if event.kind != "answer" or event.message_id is None:
        return False
    # Telegram can display a prompt before sendMessage returns its ID to the delivery worker.
    return cursor.execute("""
        WITH assignments_for_reply AS (
            SELECT a.id, a.state, a.dm_message_id FROM assignments AS a
            JOIN memberships AS m ON m.id = a.member_id JOIN users AS u ON u.id = m.user_id
            JOIN courses AS c ON c.id = a.course_id
            WHERE u.telegram_user_id = %s AND u.dm_chat_id = %s AND m.state = 'active' AND m.role = 'student'
                AND a.day = (%s::timestamptz AT TIME ZONE c.timezone)::date
        )
        SELECT %s::timestamptz + make_interval(secs => %s) > clock_timestamp()
            AND NOT EXISTS (SELECT FROM assignments_for_reply WHERE dm_message_id = %s)
            AND EXISTS (
                SELECT FROM assignments_for_reply AS a
                JOIN jobs AS j ON j.key = 'telegram_prompt:' || a.id::text
                WHERE a.state = 'open' AND j.state = 'running'
                    AND j.result = '{"sending": true}'::jsonb AND j.lease_until > clock_timestamp()
            ) AS pending
    """, (event.user_id, event.chat_id, received_at, received_at,
          settings.telegram.timeout_seconds + 1, event.message_id)).fetchone()["pending"]


def prompt_assignment(cursor: Cursor, event: StudyEvent, received_at: datetime) -> dict | None:
    """Find today's assignment whose prompt the student replied to when its message ID is not stored.

    That happens when Telegram showed a prompt but its sendMessage response was lost, or when the student
    replies to an earlier copy after reopening the ticket. Telegram fills reply_to_message itself.
    The prompt must have been sent on the assignment's day, so a prompt for the same ticket from an earlier
    day cannot answer today's assignment. Identical prompts in two courses stay ambiguous and are rejected.
    """
    if event.prompt_sent_at is None:
        return None
    rows = cursor.execute("""
        SELECT a.id, a.state, r.state AS rubric_state, t.ordinal, t.question
        FROM assignments AS a JOIN courses AS c ON c.id = a.course_id
        JOIN memberships AS m ON m.id = a.member_id JOIN users AS u ON u.id = m.user_id
        JOIN rubrics AS r ON r.id = a.rubric_id JOIN tickets AS t ON t.id = a.ticket_id
        WHERE u.telegram_user_id = %s AND u.dm_chat_id = %s AND m.state = 'active' AND m.role = 'student'
            AND c.state IN ('active', 'paused', 'closed') AND a.day < c.exam_date
            AND a.day = (%s::timestamptz AT TIME ZONE c.timezone)::date
            AND a.day = (to_timestamp(%s) AT TIME ZONE c.timezone)::date
        ORDER BY a.id FOR NO KEY UPDATE OF a
    """, (event.user_id, event.chat_id, received_at, event.prompt_sent_at)).fetchall()

    def compact(text: str) -> str:
        return " ".join(normalize("NFC", text).split())

    shown = compact(event.prompt_text)
    matches = [row for row in rows if compact(prompt_text(row["ordinal"], row["question"])) == shown]
    return matches[0] if len(matches) == 1 else None


def accept_answer(cursor: Cursor, update_id: int, event: StudyEvent, received_at: datetime) -> None:
    text = normalize("NFC", event.text.strip())
    if event.message_id is None or not 1 <= len(text) <= settings.practice.max_answer_chars:
        reply(cursor, update_id, event.chat_id,
              f"Выберите билет через /today и ответьте текстом до {settings.practice.max_answer_chars} знаков.")
        return
    # A reply received before the exam may reach the worker after the course closes.
    assignment = cursor.execute("""
        SELECT a.id, a.state, r.state AS rubric_state FROM assignments AS a JOIN courses AS c ON c.id = a.course_id
        JOIN memberships AS m ON m.id = a.member_id JOIN users AS u ON u.id = m.user_id
        JOIN rubrics AS r ON r.id = a.rubric_id
        WHERE u.telegram_user_id = %s AND u.dm_chat_id = %s AND m.state = 'active' AND m.role = 'student'
            AND a.dm_message_id = %s AND c.state IN ('active', 'paused', 'closed') AND a.day < c.exam_date
            AND a.day = (%s::timestamptz AT TIME ZONE c.timezone)::date
        ORDER BY a.id LIMIT 1 FOR NO KEY UPDATE OF a
    """, (event.user_id, event.chat_id, event.message_id, received_at)).fetchone()
    if assignment is None and event.prompt_text:
        assignment = prompt_assignment(cursor, event, received_at)
    if assignment is None:
        reply(cursor, update_id, event.chat_id, "Задание недоступно. Откройте текущую порцию через /today.")
        return
    if assignment["state"] == "revoked" or assignment["rubric_state"] != "approved":
        reply(cursor, update_id, event.chat_id, "Эталон проверяет преподаватель. Выберите доступный билет через /today.")
        return
    if assignment["state"] != "open":
        reply(cursor, update_id, event.chat_id, "Ответ на этот билет уже принят. Результат доступен через /today.")
        return
    row = cursor.execute("""
        INSERT INTO attempts (assignment_id, telegram_update_id, body, submitted_at, status)
        VALUES (%s, %s, %s, %s, 'submitted') ON CONFLICT DO NOTHING RETURNING id
    """, (assignment["id"], update_id, text, received_at)).fetchone()
    if row is not None:
        cursor.execute("UPDATE assignments SET state = 'answered' WHERE id = %s", (assignment["id"],))
        attempt_id = str(row["id"])
        enqueue_delivery(cursor, f"grade:{attempt_id}", "grade", {"attemptId": attempt_id})
        cursor.execute("""
            INSERT INTO jobs (key, type, payload, run_at)
            VALUES (%s, 'deliver_grade_delay', %s, %s)
            ON CONFLICT (key) DO NOTHING
        """, (f"deliver_grade_delay:{attempt_id}", Jsonb({"attemptId": attempt_id}),
              received_at + timedelta(seconds=settings.telegram.grading_notice_seconds)))
        enqueue_delivery(cursor, f"deliver_answer_ack:{attempt_id}", "deliver_answer_ack", {"attemptId": attempt_id})


def choose_ticket(cursor: Cursor, event: StudyEvent, assignment_id: UUID) -> str:
    row = cursor.execute("""
        SELECT a.dm_message_id, a.state, r.state AS rubric_state FROM assignments AS a JOIN courses AS c ON c.id = a.course_id
        JOIN memberships AS m ON m.id = a.member_id JOIN users AS u ON u.id = m.user_id
        JOIN rubrics AS r ON r.id = a.rubric_id
        WHERE a.id = %s AND u.telegram_user_id = %s AND u.dm_chat_id = %s AND m.state = 'active'
            AND m.role = 'student' AND c.state = 'active'
            AND a.day = (statement_timestamp() AT TIME ZONE c.timezone)::date
    """, (assignment_id, event.user_id, event.chat_id)).fetchone()
    if row is None:
        return "Этот билет сейчас недоступен."
    if row["state"] == "revoked" or row["rubric_state"] != "approved":
        return "Эталон проверяет преподаватель. Выберите доступный билет через /today."
    if row["state"] != "open":
        return "Этот билет сейчас недоступен."
    cursor.execute("""
        INSERT INTO jobs (key, type, payload) VALUES (%s, 'telegram_prompt', %s)
        ON CONFLICT (key) DO UPDATE SET state = 'queued', run_at = clock_timestamp(), tries = 0,
            result = NULL, payload = EXCLUDED.payload
        WHERE jobs.state IN ('failed', 'delivery_unknown', 'done')
    """, (f"telegram_prompt:{assignment_id}", Jsonb({"assignmentId": str(assignment_id)})))
    return "Отправляю билет заново." if row["dm_message_id"] is not None else "Открываю билет."


def retry_grade(cursor: Cursor, event: StudyEvent, attempt_id: UUID) -> str:
    owned = cursor.execute("""
        SELECT 1 FROM attempts AS p JOIN assignments AS a ON a.id = p.assignment_id
        JOIN memberships AS m ON m.id = a.member_id JOIN users AS u ON u.id = m.user_id
        WHERE p.id = %s AND u.telegram_user_id = %s AND u.dm_chat_id = %s
            AND m.state = 'active' AND p.status = 'failed' AND p.body IS NOT NULL
    """, (attempt_id, event.user_id, event.chat_id)).fetchone()
    if not owned:
        return "Проверка недоступна для повтора."
    job = cursor.execute("SELECT id, state FROM jobs WHERE key = %s FOR UPDATE",
                         (f"grade:{attempt_id}",)).fetchone()
    if job is None or job["state"] != "failed":
        return "Проверка уже запущена."
    attempted = cursor.execute("""
        UPDATE attempts SET status = 'submitted'
        WHERE id = %s AND status = 'failed' AND body IS NOT NULL RETURNING id
    """, (attempt_id,)).fetchone()
    if not attempted:
        return "Проверка недоступна для повтора."
    cursor.execute("""
        UPDATE jobs SET state = 'queued', run_at = clock_timestamp(), tries = 0, lease_until = NULL, result = NULL,
            payload = payload - 'suppressDelivery'
        WHERE id = %s
    """, (job["id"],))
    return "Проверка запущена повторно."


def handle_study_event(cursor: Cursor, update_id: int, event: StudyEvent, received_at: datetime) -> None:
    if event.kind == "today":
        show_today(cursor, update_id, event.user_id, event.chat_id)
    elif event.kind == "answer":
        accept_answer(cursor, update_id, event, received_at)
    elif event.kind == "rating":
        set_rating(cursor, update_id, event, received_at)
    elif event.kind == "app":
        button = mini_app_button()
        reply(cursor, update_id, event.chat_id, "Откройте Билет дня." if button else "Mini App пока недоступна.", button)
    elif event.kind == "delete_me":
        token = request_deletion(cursor, event.user_id, event.chat_id)
        if token is None:
            reply(cursor, update_id, event.chat_id, "Ваших данных в Билете дня нет.")
        else:
            reply(cursor, update_id, event.chat_id,
                  "Удалить ваши задания, ответы и историю во всех группах? Кнопка действует 10 минут. "
                  "Уже отправленные сообщения останутся в Telegram.",
                  {"inline_keyboard": [[{"text": "Удалить мои данные", "callback_data": f"delete:{token}"}]]})
    else:
        kind, _, raw_id = event.text.partition(":")
        try:
            target = UUID(raw_id)
        except ValueError:
            target = None
        message = "Действие недоступно."
        if target is not None and kind == "ticket":
            message = choose_ticket(cursor, event, target)
        elif target is not None and kind == "retry":
            message = retry_grade(cursor, event, target)
        elif target is not None and kind == "appeal":
            message = request_appeal(cursor, target, event.user_id, event.chat_id, received_at)
        elif target is not None and kind == "report":
            message = report_rubric(cursor, target, event.user_id, event.chat_id, received_at)
        elif target is not None and kind == "delete":
            if confirm_deletion(cursor, target, event.user_id, event.chat_id):
                message = "Данные удалены из Билета дня."
                reply(cursor, update_id, event.chat_id, message, slot="deleted")
            else:
                message = "Подтверждение недоступно. Откройте /delete_me заново."
        # Telegram no longer accepts an answer to a button press after about 15 seconds.
        enqueue_delivery(cursor, f"telegram_callback:{update_id}", "telegram_callback", {
            "callback_query_id": event.callback_id, "text": message,
            "answerBefore": (received_at + CALLBACK_ANSWER_WINDOW).isoformat(),
        })


def set_rating(cursor: Cursor, update_id: int, event: StudyEvent, received_at: datetime) -> None:
    if event.text not in {"on", "off"}:
        text = "Включить рейтинг — /rating on. Скрыть себя из будущих публикаций — /rating off."
    else:
        consent = event.text == "on"
        # Wait for a digest being sent: from this reply on, publications follow the new choice.
        lock_digest_ratings(cursor)
        # A command can run again after a later one, for example when the worker stopped while handling it.
        # The order in which the commands arrived decides, as for membership events.
        user = cursor.execute("""
            SELECT id, (rating_choice_at, rating_choice_update_id) >= (%s, %s) AS stale
            FROM users WHERE telegram_user_id = %s AND dm_chat_id = %s FOR NO KEY UPDATE
        """, (received_at, update_id, event.user_id, event.chat_id)).fetchone()
        if user is not None and user["stale"]:
            reply(cursor, update_id, event.chat_id, "Настройка рейтинга уже изменена более поздней командой.")
            return
        if user is not None:
            cursor.execute("""
                UPDATE users SET rating_choice_at = %s, rating_choice_update_id = %s WHERE id = %s
            """, (received_at, update_id, user["id"]))
        # Consent is given in current groups only. Either command withdraws it in groups the student left, so
        # returning through the group link does not bring back an earlier consent, whatever order commands ran in.
        changed = cursor.execute("""
            WITH changed AS (
                UPDATE memberships AS m SET rank_opt_in = %s AND m.state = 'active' AND m.role = 'student'
                FROM users AS u
                WHERE m.user_id = u.id AND u.telegram_user_id = %s AND u.dm_chat_id = %s
                RETURNING m.state = 'active' AND m.role = 'student' AS current
            )
            SELECT count(*) AS total, count(*) FILTER (WHERE current) AS current FROM changed
        """, (consent, event.user_id, event.chat_id)).fetchone()
        if not changed["current" if consent else "total"]:
            text = "Сначала подключитесь к группе как студент."
        elif consent:
            text = "Ваш псевдоним может появиться в рейтинге ваших групп."
        else:
            text = "Ваш псевдоним скрыт из будущих публикаций рейтинга."
    reply(cursor, update_id, event.chat_id, text)
