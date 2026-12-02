"""Deterministic checks of one-file task dispatch: command construction,
read-only context, audit reconciliation and task validation. No model is
called here; a real Aider run is verified separately."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from engine.application_generation import agent_dispatcher
from engine.application_generation import aider_adapter as aider
from engine.application_generation.agent_dispatcher import (
    FILE_TASK_CONFIG,
    FileTaskError,
    build_file_task_directive,
    dispatch_file_task,
    reconcile_agent_audit,
)

ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "engine/application_generation/aider_adapter.py"


def _command(tmp_path, **extra):
    return aider.make_command(
        workspace=tmp_path, model="registered-model", base="http://127.0.0.1:11434",
        image="image", prompt_name="req.txt", files=["app/calc.py"],
        container_name="dataworc-aider-test", **extra)


def test_read_only_context_is_passed_as_read_and_target_as_file(tmp_path):
    command = _command(tmp_path, read_files=["app/contract.py"])
    assert command.count("--file") == 1
    assert command[command.index("--read") + 1] == "/app/app/contract.py"
    assert command[-2:] == ["--file", "/app/app/calc.py"]


def test_no_read_flags_without_context(tmp_path):
    assert "--read" not in _command(tmp_path)


def _adapter_dry_run(tmp_path, files, reads, create=("app/contract.py",)):
    work = tmp_path / "root" / "work"
    (work / "app").mkdir(parents=True)
    for name in create:
        (work / name).write_text("# context\n")
    request = tmp_path / "request.txt"
    request.write_text("task\n")
    command = [sys.executable, str(ADAPTER), "--workspace-root", str(work.parent), "--workspace", str(work),
               "--request-file", str(request), "--model", "registered-model",
               "--ollama-base", "http://127.0.0.1:11434", "--image", "image",
               "--audit", str(tmp_path / "audit"), "--dry-run"]
    for name in files:
        command += ["--file", name]
    for name in reads:
        command += ["--read", name]
    return subprocess.run(command, capture_output=True, text=True, cwd=ROOT)


def test_adapter_accepts_read_only_context(tmp_path):
    result = _adapter_dry_run(tmp_path, ["app/calc.py"], ["app/contract.py"])
    assert result.returncode == 0, result.stderr
    command = json.loads(result.stdout)["command"]
    assert "/app/app/contract.py" in command and command[-1] == "/app/app/calc.py"


@pytest.mark.parametrize("files, reads, message", [
    (["app/calc.py"], ["app/calc.py"], "both editable and read-only"),
    (["app/calc.py"], ["app/missing.py"], "does not exist"),
    (["app/calc.py"], ["../outside.py"], "Unsafe agent file"),
])
def test_adapter_rejects_invalid_read_only_context(tmp_path, files, reads, message):
    result = _adapter_dry_run(tmp_path, files, reads)
    assert result.returncode != 0 and message in result.stderr


def _audit(**fields):
    audit = {"exit_code": 0, "agent_execution_success": True, "timed_out": False, "config_integrity": True,
             "unexpected_changes": [], "edited_target_files": ["app/calc.py"]}
    audit.update(fields)
    return audit


def test_changed_read_only_context_fails_closed():
    result = reconcile_agent_audit(_audit(read_files_unchanged=False), 0)
    assert result["agent_execution_success"] is False
    assert "read_files_unchanged" in result["error"]


def test_unchanged_read_only_context_passes():
    assert reconcile_agent_audit(_audit(read_files_unchanged=True), 0)["agent_execution_success"] is True


def test_directive_comes_from_configuration():
    directive = build_file_task_directive(ROOT, file="app/calc.py", task="  Add totals. ", read_files=["app/contract.py"])
    config = json.loads((ROOT / FILE_TASK_CONFIG).read_text())
    assert config["instructions"][0].replace("{file}", "app/calc.py") in directive
    assert "Add totals." in directive and "app/contract.py" in directive
    assert "{" not in directive


def test_directive_without_context_uses_configured_text():
    config = json.loads((ROOT / FILE_TASK_CONFIG).read_text())
    directive = build_file_task_directive(ROOT, file="app/calc.py", task="t", read_files=[])
    assert config["no_read_files_text"] in directive


@pytest.mark.parametrize("document", [{"schema_version": 2, "instructions": ["x"]}, {"schema_version": 1}, ["list"], "not json"])
def test_invalid_configuration_fails_closed(tmp_path, document):
    target = tmp_path / FILE_TASK_CONFIG
    target.parent.mkdir(parents=True)
    target.write_text(document if isinstance(document, str) else json.dumps(document))
    with pytest.raises(FileTaskError):
        build_file_task_directive(tmp_path, file="a.py", task="t", read_files=[])


@pytest.mark.parametrize("file, task, reads, message", [
    ("", "task", [], "Exactly one editable file"),
    ("app/calc.py", " ", [], "file task is required"),
    ("app/calc.py", "task", ["app/calc.py"], "cannot also be read-only"),
    ("app/calc.py", "task", ["a.py", "a.py"], "twice"),
])
def test_invalid_file_tasks_are_refused_before_any_dispatch(monkeypatch, tmp_path, file, task, reads, message):
    monkeypatch.setattr(agent_dispatcher, "dispatch_coding_agent",
                        lambda **kwargs: pytest.fail("must not dispatch"))
    with pytest.raises(FileTaskError, match=message):
        dispatch_file_task(ROOT, tmp_path, file=file, task=task, read_files=reads)


def test_file_task_uses_the_shared_dispatcher_with_exactly_one_file(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(agent_dispatcher, "dispatch_coding_agent", lambda **kwargs: calls.append(kwargs))
    assert dispatch_file_task(ROOT, tmp_path, file="app/calc.py", task="Add totals.",
                              read_files=["app/contract.py"], repair_feedback="test failed") is None
    (call,) = calls
    assert call["target_files"] == ["app/calc.py"]
    assert call["read_files"] == ["app/contract.py"]
    assert call["repair_feedback"] == "test failed"
    assert "Add totals." in call["directive"] and "app/calc.py" in call["directive"]
