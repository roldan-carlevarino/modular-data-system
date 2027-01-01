"""Request bodies for the agent API."""
from datetime import date
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from agent.config import MAX_ABOUT_CHARS


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ChatIn(_Body):
    text: str = Field(min_length=1, max_length=4000)
    channel: Literal["dashboard", "watch"] = "dashboard"


class ReminderUpdate(_Body):
    status: Literal["done", "dismissed"]


class SettingsIn(_Body):
    guidelines: Optional[str] = Field(default=None, max_length=8000)
    disabled_tools: Optional[list[str]] = None
    reset: bool = False


class ProfileIn(_Body):
    about: str = Field(default="", max_length=MAX_ABOUT_CHARS)


class MetricIn(_Body):
    type: Literal["recall", "focus_hours_per_week", "gym_sessions_per_week", "sleep_hours_avg",
                  "math_score_per_min", "applications_sent", "weight_kg"]
    target: float = Field(gt=0)


class GoalPatch(_Body):
    title: Optional[str] = Field(default=None, min_length=1, max_length=160)
    description: Optional[str] = Field(default=None, max_length=2000)
    area: Optional[Literal["study", "career", "health", "project", "personal"]] = None
    priority: Optional[int] = Field(default=None, ge=1, le=3)
    target_date: Optional[date] = None
    status: Optional[Literal["active", "done", "archived"]] = None
    metric: Optional[MetricIn] = None
    concept_ids: Optional[list[int]] = Field(default=None, max_length=30)
    project_ids: Optional[list[int]] = Field(default=None, max_length=30)
    application_ids: Optional[list[int]] = Field(default=None, max_length=30)


class GoalIn(GoalPatch):
    title: str = Field(min_length=1, max_length=160)


class WorkerClaimIn(_Body):
    model_config = ConfigDict(extra="ignore")
    worker_id: str = Field(default="worker", max_length=100)


class WorkerResultIn(_Body):
    model_config = ConfigDict(extra="ignore")
    output: Any = None  # validated by agent.writing.validate_output (bad output = task skipped)
    model: Optional[str] = Field(default=None, max_length=80)


class WorkerFailIn(_Body):
    model_config = ConfigDict(extra="ignore")
    error: Optional[str] = Field(default=None, max_length=2000)
