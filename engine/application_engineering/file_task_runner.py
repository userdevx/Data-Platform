"""One file, one controlled task, one recorded result.

Snapshots the authorized file, gives Aider the task through the shared
dispatcher, audits the change and writes one file_verification record.
It never runs the generated code and never advances a plan."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from engine.application_engineering.change_audit import audit_change, snapshot
from engine.application_engineering.file_verification import build_value, write_record
from engine.application_engineering.file_verification_settings import load_settings
from engine.application_generation.agent_dispatcher import dispatch_file_task

AGENT_NOT_RUN = {"agent_execution_success": False, "error": "Coding agent is disabled in configuration."}


def run_file_task(
    project_root: Path,
    workspace: Path,
    writer: Any,
    *,
    task_id: str,
    file: str,
    task: str,
    read_files: Optional[list[str]] = None,
    repair_feedback: Optional[str] = None,
    repair_history: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    settings = load_settings(project_root)
    before = snapshot(workspace, file)
    result = dispatch_file_task(project_root, workspace, file=file, task=task,
                                read_files=read_files, repair_feedback=repair_feedback)
    agent_result = result if result is not None else dict(AGENT_NOT_RUN)
    after = snapshot(workspace, file)
    diff_audit = audit_change(file=file, before=before, after=after,
                              agent_result=agent_result, settings=settings)
    value = build_value(task_id=task_id, file=file, agent_result=agent_result,
                        diff_audit=diff_audit, settings=settings, repair_history=repair_history)
    write_record(writer, value, settings)
    return value
