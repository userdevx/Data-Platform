"""Settings for file verification, read from one configuration file."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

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


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FileVerificationError(f"Invalid file verification setting: {name}")
    return value


def load_settings(project_root: Path) -> FileVerificationSettings:
    path = Path(project_root) / SETTINGS_PATH
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FileVerificationError(f"File verification configuration unavailable: {path}") from exc
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise FileVerificationError("Invalid file verification configuration.")
    record = document.get("record")
    if not isinstance(record, dict):
        raise FileVerificationError("Invalid file verification setting: record")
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
    return FileVerificationSettings(
        record={name: _text(record.get(name), f"record.{name}") for name in RECORD_FIELDS},
        max_diff_characters=limit,
        leak_patterns=compiled,
        leak_skip_suffixes=tuple(_text(s, "format_leak.skip_suffixes").lower() for s in suffixes),
    )
