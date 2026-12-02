"""The file_verification record: one per file task, written to the Data Engine.

The outcome is derived here and only here. A file is "verified" only when a
verification result says it passed; until then a passing audit is
"awaiting_verification" and anything else is "rejected". Failure never
advances the plan."""

from __future__ import annotations

from typing import Any, Optional

from engine.application_engineering.file_verification_settings import (
    FileVerificationError,
    FileVerificationSettings,
)

TOOL_FIELDS = (
    "execution_id", "container_name", "container_removed", "exit_code", "timed_out",
    "elapsed_seconds", "agent_execution_success", "files_changed", "edited_target_files",
    "unexpected_changes", "read_files", "read_files_unchanged", "audit_dir", "error",
)


def model_selection(agent_result: dict[str, Any]) -> dict[str, Any]:
    return {"model": agent_result.get("model"), "selected_by": "coding_agent_dispatcher"}


def tool_execution(agent_result: dict[str, Any]) -> dict[str, Any]:
    execution = {"tool": "aider"}
    execution.update({name: agent_result.get(name) for name in TOOL_FIELDS})
    task = agent_result.get("file_task") or {}
    execution["task"] = task.get("task")
    execution["directive"] = task.get("directive")
    execution["repair_feedback"] = task.get("repair_feedback")
    return execution


def outcome(diff_audit: dict[str, Any], verification: Optional[dict[str, Any]]) -> str:
    if diff_audit.get("passed") is not True:
        return "rejected"
    if verification is None:
        return "awaiting_verification"
    return "verified" if verification.get("passed") is True else "rejected"


def build_value(
    *,
    task_id: str,
    file: str,
    agent_result: dict[str, Any],
    diff_audit: dict[str, Any],
    verification: Optional[dict[str, Any]] = None,
    repair_history: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    if not isinstance(task_id, str) or not task_id.strip():
        raise FileVerificationError("A task id is required.")
    return {
        "task_id": task_id,
        "file": file,
        "before_sha256": diff_audit.get("before_sha256"),
        "after_sha256": diff_audit.get("after_sha256"),
        "model_selection": model_selection(agent_result),
        "tool_execution": tool_execution(agent_result),
        "diff_audit": diff_audit,
        "verification": verification,
        "repair_history": list(repair_history or []),
        "outcome": outcome(diff_audit, verification),
    }


def write_record(writer: Any, value: dict[str, Any], settings: FileVerificationSettings) -> Any:
    record = settings.record
    return writer.write(source=record["source"], category=record["category"],
                        data_type=record["data_type"], value=value, unit=record["unit"])


def read_back(query_service: Any, task_id: str, settings: FileVerificationSettings) -> list[dict[str, Any]]:
    record = settings.record
    return [
        stored for stored in query_service.get_all_records()
        if all(stored.get(name) == record[name] for name in record)
        and isinstance(stored.get("value"), dict)
        and stored["value"].get("task_id") == task_id
    ]
