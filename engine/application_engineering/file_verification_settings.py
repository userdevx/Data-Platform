"""Settings for file verification, read from one configuration file."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from engine.sandbox.models import IsolationClass, RuntimeKind

SETTINGS_PATH = Path("config/application_engineering/file_verification.json")
RECORD_FIELDS = ("source", "category", "data_type", "unit")


class FileVerificationError(ValueError):
    pass


@dataclass(frozen=True)
class FileVerificationSettings:
    record: dict[str, str]
    max_diff_characters: int
    leak_patterns: tuple[re.Pattern[str], ...]
    leak_skip_suffixes: tuple[str, ...]
    runtime_kind: str
    isolation_class: str
    required_stages: tuple[str, ...]
    tests_stage: str
    minimum_tests_executed: int


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FileVerificationError(f"Invalid file verification setting: {name}")
    return value


def record_identity(document: dict, key: str, error: type[ValueError] = FileVerificationError) -> dict[str, str]:
    """The four Data Engine identity fields of one configured record kind."""
    record = document.get(key)
    if not isinstance(record, dict):
        raise error(f"Invalid setting: {key}")
    identity = {}
    for name in RECORD_FIELDS:
        value = record.get(name)
        if not isinstance(value, str) or not value.strip():
            raise error(f"Invalid setting: {key}.{name}")
        identity[name] = value
    return identity


def load_settings(project_root: Path) -> FileVerificationSettings:
    path = Path(project_root) / SETTINGS_PATH
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FileVerificationError(f"File verification configuration unavailable: {path}") from exc
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise FileVerificationError("Invalid file verification configuration.")
    record = record_identity(document, "record")
    limit = document.get("max_diff_characters")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise FileVerificationError("Invalid file verification setting: max_diff_characters")
    leak = document.get("format_leak")
    if not isinstance(leak, dict):
        raise FileVerificationError("Invalid file verification setting: format_leak")
    patterns, suffixes = leak.get("patterns"), leak.get("skip_suffixes", [])
    if not isinstance(patterns, list) or not isinstance(suffixes, list):
        raise FileVerificationError("Invalid file verification setting: format_leak")
    try:
        compiled = tuple(re.compile(_text(p, "format_leak.patterns")) for p in patterns)
    except re.error as exc:
        raise FileVerificationError(f"Invalid format leak pattern: {exc}") from exc
    runtime_kind, isolation_class, stages = _verification(document.get("verification"))
    tests_stage, minimum = _tests(document["verification"].get("tests"), stages)
    return FileVerificationSettings(
        record=record,
        max_diff_characters=limit,
        leak_patterns=compiled,
        leak_skip_suffixes=tuple(_text(s, "format_leak.skip_suffixes").lower() for s in suffixes),
        runtime_kind=runtime_kind,
        isolation_class=isolation_class,
        required_stages=stages,
        tests_stage=tests_stage,
        minimum_tests_executed=minimum,
    )


def _verification(section: object) -> tuple[str, str, tuple[str, ...]]:
    """The isolation that verification evidence must show, checked against the sandbox's own names."""
    if not isinstance(section, dict):
        raise FileVerificationError("Invalid file verification setting: verification")
    runtime = section.get("runtime_kind")
    isolation = section.get("isolation_class")
    stages = section.get("required_stages")
    if runtime not in {kind.value for kind in RuntimeKind}:
        raise FileVerificationError("Invalid file verification setting: verification.runtime_kind")
    if isolation not in {kind.value for kind in IsolationClass}:
        raise FileVerificationError("Invalid file verification setting: verification.isolation_class")
    if not isinstance(stages, list) or not stages or len(set(stages)) != len(stages):
        raise FileVerificationError("Invalid file verification setting: verification.required_stages")
    return runtime, isolation, tuple(_text(stage, "verification.required_stages") for stage in stages)


SUPPORTED_TEST_RUNNERS = ("unittest",)


def _tests(section: object, stages: tuple[str, ...]) -> tuple[str, int]:
    """Which stage runs the tests, with which runner, and how many must actually execute."""
    if not isinstance(section, dict):
        raise FileVerificationError("Invalid file verification setting: verification.tests")
    stage, runner, minimum = section.get("stage"), section.get("runner"), section.get("minimum_executed")
    if stage not in stages:
        raise FileVerificationError("Invalid file verification setting: verification.tests.stage")
    if runner not in SUPPORTED_TEST_RUNNERS:
        raise FileVerificationError("Invalid file verification setting: verification.tests.runner")
    if type(minimum) is not int or minimum < 1:
        raise FileVerificationError("Invalid file verification setting: verification.tests.minimum_executed")
    return stage, minimum
