import json
import os
import unittest
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.ai.client import ModelError
from app.imports.errors import ImportProblem
from app.queue import claim_job
from app.rubrics.retry import (
    REGENERATE_JOB_TYPE, handle_regenerate_job, read_rubric_generation, request_rubric_generation,
)
from app.rubrics.service import update_rubric
from test_imports import EDITOR, STUDENT_MEMBER


GROUP = UUID("10000000-0000-4000-8000-000000000001")
SAVED_ANSWER = "Первичный ключ однозначно определяет строку таблицы."
SAVED_POINT = {"id": "p2", "text": "Значения уникальны.", "citation": None}
GENERATED = json.dumps({
    "answer": "Ответ модели.",
    "points": [
        {"text": "значения уникальны", "citation": None},
        {"text": "Ключ идентифицирует строку.", "citation": None},
        {"text": "Первичный ключ не допускает NULL.", "citation": None},
    ],
}, ensure_ascii=False)


@unittest.skipUnless(os.getenv("BILET_TEST_DATABASE_URL"), "Requires a seeded test PostgreSQL")
class RubricRetryTests(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(os.environ["BILET_TEST_DATABASE_URL"], autocommit=True, row_factory=dict_row)
        self.addCleanup(self.db.close)
        transaction = self.db.transaction(force_rollback=True)
        transaction.__enter__()
        self.addCleanup(transaction.__exit__, None, None, None)
        course_id = self.db.execute("""
            INSERT INTO courses (group_id, title) VALUES (%s, 'Повторная генерация') RETURNING id
        """, (GROUP,)).fetchone()["id"]
        self.import_id = self.db.execute("""
            INSERT INTO imports (course_id, group_id, member_id, idempotency_key, request_hash, state, warnings)
            VALUES (%s, %s, %s, 'retry-test', repeat('a', 64), 'ready', %s) RETURNING id
        """, (course_id, GROUP, EDITOR, Jsonb([
            "Билет №1. Заполните эталон вручную.",
            "Билет №1. Эталон не сгенерирован. Повторите генерацию в разделе «Эталоны».",
        ]))).fetchone()["id"]
        self.ticket_id = self.db.execute("""
            INSERT INTO tickets (course_id, import_id, ordinal, question)
            VALUES (%s, %s, 1, 'Что такое первичный ключ?') RETURNING id
        """, (course_id, self.import_id)).fetchone()["id"]
        update_rubric(self.db, self.ticket_id, EDITOR, base_version=0,
                      answer=SAVED_ANSWER, points=[SAVED_POINT], approve=False)

    def latest_rubric(self):
        return self.db.execute("""
            SELECT version, answer, points, state, model FROM rubrics
            WHERE ticket_id = %s ORDER BY version DESC LIMIT 1
        """, (self.ticket_id,)).fetchone()

    def test_retry_fills_missing_fields_and_preserves_saved_work(self):
        with self.assertRaises(ImportProblem) as denied:
            request_rubric_generation(self.db, self.ticket_id, STUDENT_MEMBER, 1)
        self.assertEqual(denied.exception.code, "NOT_FOUND")
        first = request_rubric_generation(self.db, self.ticket_id, EDITOR, 1)
        self.assertEqual(first["status"], "queued")
        self.assertEqual(request_rubric_generation(self.db, self.ticket_id, EDITOR, 1), first)
        job_id = UUID(first["jobId"])
        with self.assertRaises(ImportProblem):
            read_rubric_generation(self.db, uuid4(), job_id)
        job = claim_job(self.db, (REGENERATE_JOB_TYPE,), 60)
        self.assertEqual(job.id, job_id)
        self.assertEqual(read_rubric_generation(self.db, self.ticket_id, job_id), {"status": "running"})
        self.assertEqual(handle_regenerate_job(self.db, job, suggest=lambda _: GENERATED,
                                              model="qwen-test"), "done")
        rubric = self.latest_rubric()
        self.assertEqual(rubric["version"], 2)
        self.assertEqual(rubric["state"], "draft")
        self.assertEqual(rubric["model"], "qwen-test")
        self.assertEqual(rubric["answer"], SAVED_ANSWER)
        self.assertEqual(rubric["points"][0], SAVED_POINT)
        self.assertEqual([point["id"] for point in rubric["points"]], ["p2", "p1", "p3"])
        self.assertEqual(read_rubric_generation(self.db, self.ticket_id, job_id), {"status": "done"})
        self.assertEqual(request_rubric_generation(self.db, self.ticket_id, EDITOR, 1),
                         {"jobId": str(job_id), "status": "done"})
        warnings = self.db.execute("SELECT warnings FROM imports WHERE id = %s",
                                   (self.import_id,)).fetchone()["warnings"]
        self.assertEqual(warnings, ["Билет №1. Для части пунктов нет подтверждённого источника."])

    def test_failed_job_can_retry_and_concurrent_edit_wins(self):
        first = request_rubric_generation(self.db, self.ticket_id, EDITOR, 1)
        job_id = UUID(first["jobId"])

        def unavailable(_):
            raise ModelError("MODEL_UNAVAILABLE", retryable=False)

        job = claim_job(self.db, (REGENERATE_JOB_TYPE,), 60)
        self.assertEqual(handle_regenerate_job(self.db, job, suggest=unavailable), "failed")
        result = read_rubric_generation(self.db, self.ticket_id, job_id)
        self.assertEqual(result["error"]["code"], "MODEL_UNAVAILABLE")
        self.assertEqual(self.latest_rubric()["version"], 1)
        self.assertEqual(request_rubric_generation(self.db, self.ticket_id, EDITOR, 1), first)

        def concurrent_edit(_):
            update_rubric(self.db, self.ticket_id, EDITOR, base_version=1, answer="Уточнённый ответ.",
                          points=[SAVED_POINT], approve=False)
            return GENERATED

        job = claim_job(self.db, (REGENERATE_JOB_TYPE,), 60)
        self.assertEqual(handle_regenerate_job(self.db, job, suggest=concurrent_edit), "failed")
        result = read_rubric_generation(self.db, self.ticket_id, job_id)
        self.assertEqual(result["error"]["code"], "STALE_RUBRIC")
        self.assertEqual(self.latest_rubric()["version"], 2)
        self.assertEqual(self.latest_rubric()["answer"], "Уточнённый ответ.")

    def test_complete_draft_without_sources_gains_citations_and_keeps_its_text(self):
        points = [{"id": f"p{i}", "text": text, "citation": None} for i, text in enumerate(
            ("Однозначно определяет строку.", "Значения уникальны.", "Не допускает NULL."), 1)]
        saved = update_rubric(self.db, self.ticket_id, EDITOR, base_version=1, answer=SAVED_ANSWER,
                              points=points, approve=False)
        self.assertEqual((saved["version"], saved["sourceStatus"]), (2, "unsourced"))
        course_id = self.db.execute("SELECT course_id FROM tickets WHERE id = %s", (self.ticket_id,)).fetchone()["course_id"]
        # Without material fragments there is nothing to cite.
        first = request_rubric_generation(self.db, self.ticket_id, EDITOR, 2)
        job = claim_job(self.db, (REGENERATE_JOB_TYPE,), 60)
        self.assertEqual(handle_regenerate_job(self.db, job, suggest=lambda _: self.fail("no model call")), "failed")
        self.assertEqual(read_rubric_generation(self.db, self.ticket_id, UUID(first["jobId"]))["error"]["code"],
                         "NO_SOURCE_FOUND")

        source = self.db.execute("""
            INSERT INTO sources (course_id, import_id, ordinal, kind, filename, sha256, pages)
            VALUES (%s, %s, 1, 'material', 'lecture.txt', repeat('b', 64), '[]') RETURNING id
        """, (course_id, self.import_id)).fetchone()["id"]
        body = "Первичный ключ однозначно определяет строку. Его значения уникальны и не допускают NULL."
        chunk = self.db.execute("""
            INSERT INTO chunks (source_id, course_id, ordinal, locator, body)
            VALUES (%s, %s, 1, '{"page": 1}', %s) RETURNING id
        """, (source, course_id, body)).fetchone()["id"]
        answer = json.dumps({"points": [
            {"id": "p1", "citation": {"chunkId": str(chunk), "quote": "однозначно определяет строку"}},
            {"id": "p2", "citation": {"chunkId": str(chunk), "quote": "значения уникальны"}},
            # A quote that is not in the fragment is dropped.
            {"id": "p3", "citation": {"chunkId": str(chunk), "quote": "никогда не бывает пустым"}},
            {"id": "p9", "text": "Лишний критерий", "citation": None},
        ]}, ensure_ascii=False)
        self.assertEqual(request_rubric_generation(self.db, self.ticket_id, EDITOR, 2)["status"], "queued")
        job = claim_job(self.db, (REGENERATE_JOB_TYPE,), 60)
        self.assertEqual(handle_regenerate_job(self.db, job, suggest=lambda _: answer, model="qwen-test"), "done")
        rubric = self.latest_rubric()
        self.assertEqual((rubric["version"], rubric["answer"]), (3, SAVED_ANSWER))
        self.assertEqual([point["text"] for point in rubric["points"]], [point["text"] for point in points])
        self.assertEqual([point["citation"] for point in rubric["points"]], [
            {"chunkId": str(chunk), "quote": "однозначно определяет строку"},
            {"chunkId": str(chunk), "quote": "значения уникальны"}, None,
        ])
