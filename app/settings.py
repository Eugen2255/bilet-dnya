import tomllib
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


SETTINGS_FILE = Path(__file__).resolve().parent.parent / "settings.toml"
PositiveInt = Annotated[int, Field(gt=0)]
PollSeconds = Annotated[float, Field(ge=0.01, le=60)]


class Section(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class MiniAppSettings(Section):
    requests_per_window: PositiveInt
    logins_per_window: PositiveInt
    window_seconds: int = Field(gt=0, le=3600)


class WorkerSettings(Section):
    model_concurrency: int = Field(gt=0, le=16)
    prioritize_grading: bool
    schedule_interval_seconds: PollSeconds
    active_poll_seconds: PollSeconds
    idle_poll_seconds: PollSeconds
    cleanup_interval_seconds: PositiveInt
    maintenance_interval_seconds: PositiveInt
    membership_interval_seconds: PositiveInt
    reconnect_interval_seconds: PositiveInt


class ModelSettings(Section):
    timeout_seconds: int = Field(gt=0, le=25)
    grading_temperature: float = Field(ge=0, le=2)
    grading_max_tokens: int = Field(gt=0, le=4096)
    rubric_temperature: float = Field(ge=0, le=2)
    rubric_max_tokens: int = Field(gt=0, le=4096)
    import_max_tokens: int = Field(gt=0, le=4096)
    retry_delays_seconds: Annotated[tuple[PositiveInt, ...], Field(strict=False, max_length=5)]


class TelegramSettings(Section):
    timeout_seconds: int = Field(gt=0, le=30)
    global_interval_milliseconds: int = Field(ge=40, le=3000)
    private_interval_seconds: int = Field(ge=1, le=60)
    group_interval_seconds: int = Field(ge=3, le=60)
    grading_notice_seconds: PositiveInt
    prioritize_acknowledgements: bool


class ImportSettings(Section):
    max_file_mib: int = Field(gt=0, le=10)
    max_pages: int = Field(gt=0, le=30)
    max_total_chars: int = Field(gt=0, le=200_000)
    max_questions: int = Field(gt=0, le=60)
    max_question_chars: int = Field(gt=0, le=500)
    max_materials: int = Field(ge=0, le=5)
    timeout_seconds: int = Field(gt=0, le=600)
    ocr_timeout_seconds: int = Field(gt=0, le=60)


class PracticeSettings(Section):
    daily_ticket_limit: int = Field(gt=0, le=8)
    max_answer_chars: int = Field(gt=0, le=1000)
    first_repeat_days: int = Field(gt=0, le=365)
    second_repeat_days: int = Field(gt=0, le=365)


class Settings(Section):
    miniapp: MiniAppSettings
    worker: WorkerSettings
    model: ModelSettings
    telegram: TelegramSettings
    imports: ImportSettings
    practice: PracticeSettings


def load_settings(path: Path = SETTINGS_FILE) -> Settings:
    with path.open("rb") as file:
        return Settings.model_validate(tomllib.load(file))


settings = load_settings()
