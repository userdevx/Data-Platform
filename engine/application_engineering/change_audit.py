"""Audit of one file change: authorized path, hashes, diff and output format.

A changed file is not necessarily a correct file. This audit only decides
whether the change is acceptable to send on to compile, test and gVisor
verification; it never marks a file verified."""

from __future__ import annotations

import difflib
import hashlib
from pathlib import Path
from typing import Any, Optional

from engine.application_engineering.file_verification_settings import (
    FileVerificationError,
    FileVerificationSettings,
)


def sha256(data: Optional[bytes]) -> Optional[str]:
    return None if data is None else hashlib.sha256(data).hexdigest()


def snapshot(workspace: Path, file: str) -> Optional[bytes]:
    """Bytes of one workspace file, or None when it does not exist."""
    root = Path(workspace).resolve()
    target = (root / file).resolve()
    if not file or Path(file).is_absolute() or root not in target.parents:
        raise FileVerificationError(f"File is outside the workspace: {file}")
    return target.read_bytes() if target.is_file() else None


def _decode(data: Optional[bytes]) -> Optional[str]:
    if data is None:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def format_leak_lines(text: str, file: str, settings: FileVerificationSettings) -> list[int]:
    """Line numbers that look like the model's reply format written into the file."""
    if file.lower().endswith(settings.leak_skip_suffixes):
        return []
    return [
        number
        for number, line in enumerate(text.splitlines(), start=1)
        if any(pattern.search(line) for pattern in settings.leak_patterns)
    ]


def _diff(before: str, after: str, file: str, limit: int) -> dict[str, Any]:
    lines = list(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{file}", tofile=f"b/{file}"))
    text = "".join(lines)
    return {
        "lines_added": sum(1 for l in lines if l.startswith("+") and not l.startswith("+++")),
        "lines_removed": sum(1 for l in lines if l.startswith("-") and not l.startswith("---")),
        "unified_diff": text[:limit],
        "diff_truncated": len(text) > limit,
    }


def audit_change(
    *,
    file: str,
    before: Optional[bytes],
    after: Optional[bytes],
    agent_result: dict[str, Any],
    settings: FileVerificationSettings,
) -> dict[str, Any]:
    """Compare the file before and after one task against the agent's own audit."""
    before_text, after_text = _decode(before), _decode(after)
    changed = set(agent_result.get("files_changed") or [])
    reported = (agent_result.get("target_hashes") or {}).get(file, {})
    reasons = []
    if agent_result.get("agent_execution_success") is not True:
        reasons.append("agent_execution_failed")
    if not changed <= {file} or agent_result.get("unexpected_changes"):
        reasons.append("unauthorized_changes")
    if before == after:
        reasons.append("file_unchanged")
    if after is None or not after.strip():
        reasons.append("file_empty")
    if before_text is None or after_text is None:
        reasons.append("not_utf8")
    if reported.get("before") != sha256(before) or reported.get("after") != sha256(after):
        reasons.append("hash_mismatch_with_agent_audit")
    leaks = format_leak_lines(after_text or "", file, settings)
    if leaks:
        reasons.append("format_leak")
    audit = {
        "authorized_file": file,
        "files_changed": sorted(changed),
        "unexpected_changes": list(agent_result.get("unexpected_changes") or []),
        "before_sha256": sha256(before),
        "after_sha256": sha256(after),
        "format_leak_lines": leaks,
        **_diff(before_text or "", after_text or "", file, settings.max_diff_characters),
    }
    audit["reasons"] = reasons
    audit["passed"] = not reasons
    return audit
