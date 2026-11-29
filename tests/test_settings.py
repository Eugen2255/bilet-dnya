import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from app.settings import SETTINGS_FILE, load_settings, settings


class SettingsTests(unittest.TestCase):
    def load_adjusted(self, original: str, replacement: str):
        with TemporaryDirectory() as directory:
            file = Path(directory) / "settings.toml"
            contents = SETTINGS_FILE.read_text(encoding="utf-8")
            self.assertIn(original, contents)
            file.write_text(contents.replace(original, replacement, 1), encoding="utf-8")
            return load_settings(file)

    def test_reads_configuration_from_file(self):
        adjusted = self.load_adjusted(f"daily_ticket_limit = {settings.practice.daily_ticket_limit}",
                                      "daily_ticket_limit = 6")
        self.assertEqual(adjusted.practice.daily_ticket_limit, 6)

    def test_rejects_import_tokens_above_model_bound(self):
        with self.assertRaisesRegex(ValidationError, "model.import_max_tokens"):
            self.load_adjusted(f"import_max_tokens = {settings.model.import_max_tokens}", "import_max_tokens = 5000")

    def test_rejects_limit_above_database_bound(self):
        with self.assertRaisesRegex(ValidationError, "practice.daily_ticket_limit"):
            self.load_adjusted(f"daily_ticket_limit = {settings.practice.daily_ticket_limit}",
                               "daily_ticket_limit = 9")
