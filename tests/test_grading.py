import json
import os
import unittest
from unittest.mock import MagicMock, patch

from app.ai.client import ChatClient, ModelError, review_client
from app.ai.grading import Grader, RubricPoint


POINTS = [RubricPoint(id=f"p{i}", text=f"Критерий {i}") for i in range(1, 5)]


class FakeModel:
    def __init__(self, response, model="test"):
        self.response = response
        self.model = model

    def complete(self, messages):
        if isinstance(self.response, ModelError):
            raise self.response
        return self.response


class GradingTests(unittest.TestCase):
    def grade(self, model, fallback=None):
        return Grader(model, fallback).grade("Вопрос", "Эталон", POINTS, "Ответ")

    def test_grade_uses_coverage_and_deduplicated_errors(self):
        model = FakeModel('{"coveredIds":["p1","p2","p3"],"missingIds":["p4"],'
                          '"errors":["Фактическая ошибка", "фактическая  ошибка"],"feedback":"Разбор"}')
        result = self.grade(model)
        self.assertEqual(result.result["score"], 3)
        self.assertEqual(result.result["errors"], ["Фактическая ошибка"])
        self.assertEqual((result.model, result.prompt_version), ("test", "grade-v1"))

    def test_invalid_coverage_is_rejected(self):
        for covered, missing in [(["p1", "p1"], ["p3", "p4"]), (["p0"], ["p2", "p3", "p4"])]:
            with self.subTest(covered=covered), self.assertRaisesRegex(ModelError, "INVALID_GRADE_POINT_IDS"):
                self.grade(FakeModel(json.dumps({
                    "coveredIds": covered, "missingIds": missing, "errors": [], "feedback": "Разбор",
                })))

    def test_fallback_handles_invalid_json(self):
        model = FakeModel("обычный текст")
        fallback = FakeModel('{"coveredIds":["p1","p2"],"missingIds":["p3","p4"],'
                             '"errors":[],"feedback":"Разбор"}', model="backup")
        result = self.grade(model, fallback)
        self.assertEqual((result.model, result.result["score"]), ("backup", 3))

    def test_unavailable_attempt_keeps_primary_error_without_calling_fallback(self):
        error = ModelError("MODEL_HTTP_429", retry_after=25)
        fallback = MagicMock()
        can_use_fallback = MagicMock(return_value=False)
        with self.assertRaises(ModelError) as failed:
            Grader(FakeModel(error), fallback).grade("Вопрос", "Эталон", POINTS, "Ответ",
                                                     can_use_fallback=can_use_fallback)
        self.assertIs(failed.exception, error)
        can_use_fallback.assert_called_once_with()
        fallback.complete.assert_not_called()

    def test_chat_client_sends_only_completion_payload(self):
        endpoint = "https://test.invalid/api/chat/completions"
        client = ChatClient(endpoint, "model-id", "test-key")
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = json.dumps({
            "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
        }).encode()
        with patch("app.ai.client.build_opener", return_value=opener):
            self.assertEqual(client.complete([{"role": "user", "content": "Ответ"}]), "{}")
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(request.get_header("User-agent"), "BiletDnya/0.1")
        self.assertEqual(request.full_url, endpoint)
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 12)
        self.assertEqual(json.loads(request.data), {
            "model": "model-id", "messages": [{"role": "user", "content": "Ответ"}],
            "temperature": 0, "max_tokens": 500, "stream": False,
        })

    def test_qwen_thinking_option_is_sent_only_when_configured(self):
        env = {"MODEL_PRIMARY_URL": "https://test.invalid/api/chat/completions", "MODEL_PRIMARY_ID": "old-model",
               "MODEL_PRIMARY_THINKING": "false"}
        with patch.dict(os.environ, env):
            client = ChatClient.from_env(model_id="calibrated-model")
        response = {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}
        with patch.object(ChatClient, "_request_json", return_value=response) as request:
            client.complete([{"role": "user", "content": "Тест"}])
        body = request.call_args.args[1]
        self.assertEqual(body["model"], "calibrated-model")
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})
        self.assertNotIn("reasoning_effort", body)

    def test_groq_profile_sends_reasoning_effort_without_template_options(self):
        env = {"MODEL_FALLBACK_URL": "https://api.groq.com/openai/v1/chat/completions",
               "MODEL_FALLBACK_ID": "qwen/qwen3.8-27b", "MODEL_FALLBACK_API_KEY": "fixture-groq-key",
               "MODEL_FALLBACK_THINKING": "", "MODEL_FALLBACK_REASONING_EFFORT": "None"}
        with patch.dict(os.environ, env):
            client = ChatClient.from_env("MODEL_FALLBACK")
        response = {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}
        with patch.object(ChatClient, "_request_json", return_value=response) as request:
            client.complete([{"role": "user", "content": "Тест"}])
        body = request.call_args.args[1]
        self.assertEqual((body["model"], body["reasoning_effort"]), ("qwen/qwen3.8-27b", "none"))
        self.assertNotIn("chat_template_kwargs", body)
        with patch.dict(os.environ, {**env, "MODEL_FALLBACK_REASONING_EFFORT": "maximal"}), \
                self.assertRaisesRegex(ValueError, "^MODEL_FALLBACK: .*reasoning effort"):
            ChatClient.from_env("MODEL_FALLBACK")
        with patch.dict(os.environ, {**env, "MODEL_FALLBACK_URL": "https://api.groq.com/openai/v1"}), \
                self.assertRaisesRegex(ValueError, "^MODEL_FALLBACK: .*chat completions endpoint"):
            ChatClient.from_env("MODEL_FALLBACK")

    def test_review_client_uses_its_own_endpoint_or_primary_model(self):
        primary = ChatClient("https://primary.invalid/api/chat/completions", "flash", "primary-key", thinking=False)
        review = {"MODEL_REVIEW_URL": "https://api.groq.com/openai/v1/chat/completions",
                  "MODEL_REVIEW_ID": "qwen/qwen3.8-27b", "MODEL_REVIEW_API_KEY": "review-key",
                  "MODEL_REVIEW_THINKING": "", "MODEL_REVIEW_REASONING_EFFORT": "none"}
        with patch.dict(os.environ, review):
            client = review_client(primary)
        self.assertEqual((client.url, client.model, client.api_key, client.thinking, client.reasoning_effort),
                         (review["MODEL_REVIEW_URL"], "qwen/qwen3.8-27b", "review-key", None, "none"))
        with patch.dict(os.environ, {"MODEL_REVIEW_URL": "", "MODEL_REVIEW_ID": "larger"}):
            client = review_client(primary)
        self.assertEqual((client.url, client.model, client.api_key, client.thinking),
                         (primary.url, "larger", "primary-key", False))
        with patch.dict(os.environ, {"MODEL_REVIEW_URL": "", "MODEL_REVIEW_ID": ""}):
            self.assertIsNone(review_client(primary))
