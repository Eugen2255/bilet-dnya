from typing import Callable
from uuid import UUID

from psycopg import Connection, Cursor
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.ai.client import ModelError
from app.imports.errors import ImportProblem
from app.imports.service import finish_job, lease_is_current
from app.queue import Job
from app.rubrics.drafts import RUBRIC_PROMPT_VERSION, cite_points, generate_draft
from app.rubrics.generation import defer_generation, find_chunks


REGENERATE_JOB_TYPE = "regenerate_rubric"
STALE_DRAFT = "STALE_RUBRIC"
NO_SOURCE = "NO_SOURCE_FOUND"


def read_ticket(cursor: Cursor, ticket_id: UUID, member_id: UUID, *, lock: bool = False) -> dict | None:
    query = """
        SELECT t.question, t.ordinal, t.course_id, t.import_id, t.approved_rubric_id, c.state
        FROM tickets t JOIN courses c ON c.id = t.course_id
        JOIN memberships m ON m.group_id = c.group_id
        WHERE t.id = %s AND m.id = %s AND m.state = 'active' AND m.role IN ('organizer', 'teacher')
    """
    if lock:
        query += " FOR NO KEY UPDATE OF t"
    return cursor.execute(query, (ticket_id, member_id)).fetchone()


def is_incomplete(rubric: dict) -> bool:
    return not rubric["answer"].strip() or len(rubric["points"]) < 3


def current_incomplete_rubric(cursor: Cursor, ticket_id: UUID, base_version: int) -> dict | None:
    """The latest draft if generation can still add to it: missing parts or criteria without a source."""
    rubric = cursor.execute("""
        SELECT version, state, answer, points, source_status FROM rubrics
        WHERE ticket_id = %s ORDER BY version DESC LIMIT 1
    """, (ticket_id,)).fetchone()
    if rubric is None or rubric["version"] != base_version or rubric["state"] != "draft":
        return None
    # A complete draft without sources can gain citations, for example after a failed verbatim check.
    return rubric if is_incomplete(rubric) or rubric["source_status"] == "unsourced" else None


def request_rubric_generation(
    connection: Connection, ticket_id: UUID, member_id: UUID, base_version: int,
) -> dict:
    if type(base_version) is not int or base_version < 1:
        raise ImportProblem("INVALID_INPUT", "Дождитесь сохранения исходного черновика.")
    key = f"{REGENERATE_JOB_TYPE}:{ticket_id}:{base_version}"
    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        ticket = read_ticket(cursor, ticket_id, member_id, lock=True)
        if ticket is None:
            raise ImportProblem("NOT_FOUND", "Билет недоступен.")
        existing = cursor.execute("SELECT id, state FROM jobs WHERE key = %s", (key,)).fetchone()
        if existing is not None and existing["state"] in ("queued", "running", "done"):
            return {"jobId": str(existing["id"]), "status": existing["state"]}
        if ticket["state"] != "draft" or ticket["approved_rubric_id"] is not None:
            raise ImportProblem("STATE_CONFLICT", "Дополнить можно неутверждённый эталон чернового курса.")
        if current_incomplete_rubric(cursor, ticket_id, base_version) is None:
            raise ImportProblem("STATE_CONFLICT", "Обновите билет и проверьте последнюю версию эталона.")
        payload = Jsonb({
            "ticketId": str(ticket_id), "baseVersion": base_version, "memberId": str(member_id),
            "courseId": str(ticket["course_id"]),
            "importId": str(ticket["import_id"]) if ticket["import_id"] is not None else None,
        })
        if existing is None:
            job_id = cursor.execute("""
                INSERT INTO jobs (key, type, payload) VALUES (%s, %s, %s) RETURNING id
            """, (key, REGENERATE_JOB_TYPE, payload)).fetchone()["id"]
        else:
            job_id = existing["id"]
            cursor.execute("""
                UPDATE jobs SET state = 'queued', run_at = clock_timestamp(), lease_until = NULL,
                    tries = 0, result = NULL, payload = %s WHERE id = %s
            """, (payload, job_id))
    return {"jobId": str(job_id), "status": "queued"}


def read_rubric_generation(connection: Connection, ticket_id: UUID, job_id: UUID) -> dict:
    with connection.cursor(row_factory=dict_row) as cursor:
        job = cursor.execute("""
            SELECT state, result FROM jobs
            WHERE id = %s AND type = %s AND payload->>'ticketId' = %s
        """, (job_id, REGENERATE_JOB_TYPE, str(ticket_id))).fetchone()
    if job is None:
        raise ImportProblem("NOT_FOUND", "Задача генерации недоступна.")
    if job["state"] in ("queued", "running", "done"):
        return {"status": job["state"]}
    code = (job["result"] or {}).get("error", "RUBRIC_GENERATION_FAILED")
    messages = {
        STALE_DRAFT: "Билет изменился. Обновите страницу, чтобы увидеть последнюю версию эталона.",
        "MODEL_NOT_CONFIGURED": "Модель генерации пока недоступна.",
        NO_SOURCE: "В материалах курса не нашлось дословных цитат для пунктов. "
                   "Добавьте цитаты вручную или загрузите материалы и повторите поиск.",
    }
    return {"status": "failed", "error": {
        "code": code, "message": messages.get(code, "Не удалось подготовить эталон. Повторите генерацию."),
        "requestId": str(job_id), "retryable": code not in messages,
    }}


def fill_missing(saved: dict, generated: dict) -> dict:
    points = list(saved["points"])
    if not points:
        points = generated["points"]
    elif len(points) < 3:
        ids = {point["id"] for point in points}

        def text_key(text: str) -> str:
            return " ".join(text.casefold().split()).rstrip(".!?;:")

        texts = {text_key(point["text"]) for point in points}
        for point in generated["points"]:
            if len(points) >= 3:
                break
            key = text_key(point["text"])
            if key in texts:
                continue
            point_id = next(f"p{i}" for i in range(1, 6) if f"p{i}" not in ids)
            points.append({**point, "id": point_id})
            ids.add(point_id)
            texts.add(key)
    if len(points) < 3:
        raise ModelError("INCOMPLETE_RUBRIC")
    return {
        "answer": saved["answer"] if saved["answer"].strip() else generated["answer"],
        "points": points,
        "sourceStatus": "sourced" if all(point["citation"] for point in points) else "unsourced",
    }


def find_sources(question: str, saved: dict, chunks: list[dict], suggest: Callable) -> dict:
    if not chunks:
        raise ModelError(NO_SOURCE, retryable=False)
    points = cite_points(question, saved["answer"], saved["points"], chunks, suggest)
    if points == saved["points"]:
        raise ModelError(NO_SOURCE, retryable=False)
    return {
        "answer": saved["answer"], "points": points,
        "sourceStatus": "sourced" if all(point["citation"] for point in points) else "unsourced",
    }


def handle_regenerate_job(
    connection: Connection, job: Job, *,
    suggest: Callable[[list[dict[str, str]]], str] | None = None,
    model: str | None = None,
) -> str:
    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        if not lease_is_current(cursor, job):
            return "lease_lost"
        try:
            ticket_id = UUID(job.payload["ticketId"])
            member_id = UUID(job.payload["memberId"])
            base_version = job.payload["baseVersion"]
            if type(base_version) is not int or base_version < 1:
                raise ValueError
        except (AttributeError, KeyError, TypeError, ValueError):
            return finish_job(cursor, job, "failed", {"error": "INVALID_RUBRIC_JOB"})
        ticket = read_ticket(cursor, ticket_id, member_id)
        saved = current_incomplete_rubric(cursor, ticket_id, base_version)
        if ticket is None or ticket["state"] != "draft" or ticket["approved_rubric_id"] is not None or saved is None:
            return finish_job(cursor, job, "failed", {"error": STALE_DRAFT})
        if suggest is None:
            return finish_job(cursor, job, "failed", {"error": "MODEL_NOT_CONFIGURED"})
        import_id = ticket["import_id"]
        chunks = find_chunks(cursor, ticket["course_id"], import_id, ticket["question"])

    draft, problem = None, None
    try:
        if is_incomplete(saved):
            generated = generate_draft(ticket["question"], chunks, suggest,
                                       reference=saved["answer"].strip() or None,
                                       existing_criteria=[point["text"] for point in saved["points"]],
                                       clarify=True)
            draft = fill_missing(saved, generated)
        else:
            draft = find_sources(ticket["question"], saved, chunks, suggest)
    except ModelError as error:
        problem = error

    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        if not lease_is_current(cursor, job):
            return "lease_lost"
        # Follow the initial generation lock order when updating import warnings.
        if import_id:
            cursor.execute("SELECT id FROM imports WHERE id = %s FOR NO KEY UPDATE", (import_id,)).fetchone()
        current = read_ticket(cursor, ticket_id, member_id, lock=True)
        if (current is None or current["state"] != "draft" or current["approved_rubric_id"] is not None
                or current["question"] != ticket["question"] or current["import_id"] != import_id
                or current_incomplete_rubric(cursor, ticket_id, base_version) is None):
            return finish_job(cursor, job, "failed", {"error": STALE_DRAFT})
        if problem is not None:
            if defer_generation(cursor, job, problem):
                return "queued"
            return finish_job(cursor, job, "failed", {"error": problem.code})

        version = base_version + 1
        cursor.execute("""
            INSERT INTO rubrics (ticket_id, version, state, answer, points, source_status, model, prompt_version)
            VALUES (%s, %s, 'draft', %s, %s, %s, %s, %s)
        """, (ticket_id, version, draft["answer"], Jsonb(draft["points"]), draft["sourceStatus"],
              model, RUBRIC_PROMPT_VERSION))
        if import_id:
            prefix = f"Билет №{current['ordinal']}."
            unsourced = f"{prefix} Для части пунктов нет подтверждённого источника."
            failed = f"{prefix} Эталон не сгенерирован. Повторите генерацию в разделе «Эталоны»."
            cursor.execute("""
                UPDATE imports SET warnings = (warnings - %s::text - %s::text - %s::text) || %s WHERE id = %s
            """, (f"{prefix} Заполните эталон вручную.", failed, unsourced,
                  Jsonb([unsourced] if draft["sourceStatus"] == "unsourced" else []), import_id))
        return finish_job(cursor, job, "done", {"rubricVersion": version})
