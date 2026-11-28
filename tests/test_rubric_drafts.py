import json
import unittest
from uuid import uuid4

from app.ai.client import ModelError
from app.rubrics.drafts import generate_draft


QUESTION = "Что такое первичный ключ?"
FACTS = [
    "Первичный ключ однозначно идентифицирует строку.",
    "Значения первичного ключа уникальны.",
    "Столбцы первичного ключа не допускают NULL.",
]


class RubricGenerationTests(unittest.TestCase):
    def test_question_alone_requests_three_criteria_and_drops_citations(self):
        def complete(messages):
            self.assertIn("ровно 3", messages[0]["content"])
            self.assertIn('"citation": null', messages[0]["content"])
            self.assertEqual(json.loads(messages[-1]["content"]), {"question": QUESTION, "fragments": []})
            return json.dumps({
                "answer": " ".join(FACTS),
                "points": [{"text": fact, "citation": {"chunkId": str(uuid4()), "quote": fact}}
                           for fact in FACTS],
            })

        rubric = generate_draft(QUESTION, [], complete)
        self.assertEqual(rubric["answer"], " ".join(FACTS))
        self.assertEqual([point["text"] for point in rubric["points"]], FACTS)
        self.assertEqual([point["citation"] for point in rubric["points"]], [None] * 3)
        self.assertEqual(rubric["sourceStatus"], "unsourced")

    def test_grounded_generation_keeps_verified_citations(self):
        fragment = uuid4()
        text = " ".join(FACTS)

        def complete(messages):
            self.assertIn("от 3 до 5", messages[0]["content"])
            self.assertIn("дословная цитата", messages[0]["content"])
            self.assertEqual(json.loads(messages[-1]["content"])["fragments"],
                             [{"id": str(fragment), "text": text}])
            return json.dumps({
                "answer": text,
                "points": [{"text": fact, "citation": {"chunkId": str(fragment), "quote": fact}}
                           for fact in FACTS],
            })

        rubric = generate_draft(QUESTION, [{"id": fragment, "body": text}], complete)
        self.assertEqual(rubric["sourceStatus"], "sourced")
        self.assertEqual([point["citation"]["quote"] for point in rubric["points"]], FACTS)

    def test_strict_retry_preserves_the_saved_answer(self):
        reference = FACTS[0] + "\n\n" + " ".join(FACTS[1:])

        def complete(messages):
            self.assertIn("сохранённый эталон", messages[0]["content"])
            self.assertIn("двойные кавычки", messages[0]["content"])
            self.assertEqual(json.loads(messages[-1]["content"])["reference"], reference)
            return json.dumps({
                "answer": "Это другой ответ.",
                "points": [{"text": fact, "citation": None} for fact in FACTS],
            })

        rubric = generate_draft(QUESTION, [], complete, reference=reference, clarify=True)
        self.assertEqual(rubric["answer"], reference)
        self.assertEqual([point["text"] for point in rubric["points"]], FACTS)

    def test_existing_criteria_guide_the_answer_and_additional_points(self):
        existing = [FACTS[0]]
        additional = [*FACTS[1:], "Первичный ключ может состоять из нескольких столбцов."]
        full_answer = " ".join(existing + additional)

        for reference in (None, full_answer):
            with self.subTest(reference=reference):
                def complete(messages):
                    prompt = messages[0]["content"]
                    self.assertIn("В новом ответе раскрой эти критерии", prompt)
                    self.assertIn("отличимые по смыслу", prompt)
                    self.assertIn("согласуй с ним новые критерии", prompt)
                    payload = json.loads(messages[-1]["content"])
                    self.assertEqual(payload["existingCriteria"], existing)
                    self.assertEqual(payload.get("reference"), reference)
                    return json.dumps({
                        "answer": full_answer if reference is None else "Переписанный ответ.",
                        "points": [{"text": fact, "citation": None} for fact in additional],
                    })

                rubric = generate_draft(QUESTION, [], complete, reference=reference, existing_criteria=existing)
                self.assertEqual(rubric["answer"], full_answer)
                self.assertEqual([point["text"] for point in rubric["points"]], additional)

    def test_incomplete_output_keeps_the_retryable_error_contract(self):
        incomplete = json.dumps({"answer": FACTS[0], "points": [{"text": FACTS[0]}]})
        for raw in ("Готовый ответ без JSON", incomplete):
            with self.subTest(raw=raw), self.assertRaises(ModelError) as failed:
                generate_draft(QUESTION, [], lambda _: raw)
            self.assertEqual(failed.exception.code, "INVALID_RUBRIC_JSON")
            self.assertTrue(failed.exception.retryable)
