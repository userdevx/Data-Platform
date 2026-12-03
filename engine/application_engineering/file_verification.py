"""The file_verification record: one per file task, written to the Data Engine.

The outcome is derived here and only here. A file is "verified" only when
its verification evidence meets the verification contract (real sandbox
stage results for the exact file hash); until then a passing audit is
"awaiting_verification" and anything else is "rejected". Failure never
advances the plan."""

from __future__ import annotations

from typing import Any, Optional

from engine.application_engineering.file_verification_settings import (
    FileVerificationError,
    FileVerificationSettings,
)
from engine.application_engineering.verification_contract import verification_reasons

OUTCOME_VERIFIED = "verified"
OUTCOME_REJECTED = "rejected"
OUTCOME_AWAITING = "awaiting_verification"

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


def outcome(
    diff_audit: dict[str, Any],
    verification: Optional[dict[str, Any]],
    settings: FileVerificationSettings,
) -> str:
    if diff_audit.get("passed") is not True:
        return OUTCOME_REJECTED
    if verification is None:
        return OUTCOME_AWAITING
    if verification_reasons(verification, diff_audit.get("after_sha256"), settings):
        return OUTCOME_REJECTED
    return OUTCOME_VERIFIED


def build_value(
    *,
    task_id: str,
    file: str,
    agent_result: dict[str, Any],
    diff_audit: dict[str, Any],
    settings: FileVerificationSettings,
    verification: Optional[dict[str, Any]] = None,
    repair_history: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    if not isinstance(task_id, str) or not task_id.strip():
        raise FileVerificationError("A task id is required.")
    if verification is not None:
        verification = {**verification, "contract_reasons": verification_reasons(
            verification, diff_audit.get("after_sha256"), settings)}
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
        "outcome": outcome(diff_audit, verification, settings),
    }


def evidence_reasons(value: Any, settings: FileVerificationSettings) -> list[str]:
    """Reasons a stored record's outcome does not follow from its own evidence.

    The outcome is recomputed from the record's change audit and
    verification; a stored outcome is never trusted on its own. Empty only
    when the record is consistent."""
    if not isinstance(value, dict) or not isinstance(value.get("diff_audit"), dict):
        return ["record_invalid"]
    audit, verification = value["diff_audit"], value.get("verification")
    reasons = []
    if (audit.get("before_sha256") != value.get("before_sha256")
            or audit.get("after_sha256") != value.get("after_sha256")):
        reasons.append("hashes_differ_from_change_audit")
    if isinstance(verification, dict) and verification.get("file") != value.get("file"):
        reasons.append("verification_for_another_file")
    if outcome(audit, verification, settings) != value.get("outcome"):
        reasons.append("outcome_does_not_follow_from_evidence")
    if value.get("outcome") == OUTCOME_VERIFIED:
        reasons.extend(verification_reasons(verification, value.get("after_sha256"), settings))
    return reasons


def write_record(writer: Any, value: dict[str, Any], settings: FileVerificationSettings) -> Any:
    record = settings.record
    return writer.write(source=record["source"], category=record["category"],
                        data_type=record["data_type"], value=value, unit=record["unit"])


def matching(records: list[dict[str, Any]], task_id: str, settings: FileVerificationSettings) -> list[dict[str, Any]]:
    """The file_verification records for one task among the given records."""
    record = settings.record
    return [
        stored for stored in records
        if all(stored.get(name) == record[name] for name in record)
        and isinstance(stored.get("value"), dict)
        and stored["value"].get("task_id") == task_id
    ]


def read_back(query_service: Any, task_id: str, settings: FileVerificationSettings) -> list[dict[str, Any]]:
    return matching(query_service.get_all_records(), task_id, settings)
