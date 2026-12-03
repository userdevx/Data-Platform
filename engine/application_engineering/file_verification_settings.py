"""Settings for file verification, read from one configuration file."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from engine.application_engineering import acceptance_runner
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
    acceptance_stage: str
    runner_sha256: str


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
    runtime_kind, isolation_class = _verification(document.get("verification"))
    stage, runner_sha256 = _acceptance(document["verification"].get("acceptance"))
    return FileVerificationSettings(
        record=record,
        max_diff_characters=limit,
        leak_patterns=compiled,
        leak_skip_suffixes=tuple(_text(s, "format_leak.skip_suffixes").lower() for s in suffixes),
        runtime_kind=runtime_kind,
        isolation_class=isolation_class,
        acceptance_stage=stage,
        runner_sha256=runner_sha256,
    )


def _verification(section: object) -> tuple[str, str]:
    """The isolation that verification evidence must show, checked against the sandbox's own names."""
    if not isinstance(section, dict):
        raise FileVerificationError("Invalid file verification setting: verification")
    runtime = section.get("runtime_kind")
    isolation = section.get("isolation_class")
    if runtime not in {kind.value for kind in RuntimeKind}:
        raise FileVerificationError("Invalid file verification setting: verification.runtime_kind")
    if isolation not in {kind.value for kind in IsolationClass}:
        raise FileVerificationError("Invalid file verification setting: verification.isolation_class")
    return runtime, isolation


def runner_source() -> bytes:
    """The acceptance runner exactly as it is copied into the sandbox."""
    return Path(acceptance_runner.__file__).read_bytes()


def _acceptance(section: object) -> tuple[str, str]:
    """The stage acceptance cases run as, and the runner they must run: pinned by hash,
    so a changed runner is refused until its new hash is approved in configuration."""
    if not isinstance(section, dict):
        raise FileVerificationError("Invalid file verification setting: verification.acceptance")
    stage, pinned = section.get("stage"), section.get("runner_sha256")
    _text(stage, "verification.acceptance.stage")
    if not isinstance(pinned, str) or not re.fullmatch(r"[0-9a-f]{64}", pinned):
        raise FileVerificationError("Invalid file verification setting: verification.acceptance.runner_sha256")
    if hashlib.sha256(runner_source()).hexdigest() != pinned:
        raise FileVerificationError("The acceptance runner does not match its pinned hash.")
    return stage, pinned
