"""Settings for file plans, read from one configuration file."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from engine.application_engineering.file_verification_settings import record_identity

SETTINGS_PATH = Path("config/application_engineering/file_plan.json")


class FilePlanError(ValueError):
    pass


@dataclass(frozen=True)
class FilePlanSettings:
    plan_record: dict[str, str]
    transition_record: dict[str, str]
    max_attempts_per_task: int


def load_settings(project_root: Path) -> FilePlanSettings:
    path = Path(project_root) / SETTINGS_PATH
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FilePlanError(f"File plan configuration unavailable: {path}") from exc
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise FilePlanError("Invalid file plan configuration.")
    attempts = document.get("max_attempts_per_task")
    if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 1:
        raise FilePlanError("Invalid setting: max_attempts_per_task")
    plan = record_identity(document, "plan_record", FilePlanError)
    transition = record_identity(document, "transition_record", FilePlanError)
    if plan == transition:
        raise FilePlanError("Plan and transition records must differ.")
    return FilePlanSettings(plan_record=plan, transition_record=transition, max_attempts_per_task=attempts)
