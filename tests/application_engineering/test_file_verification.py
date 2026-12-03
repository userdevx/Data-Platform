"""Deterministic checks of the change audit and the file_verification record.
No model is called here; the real Aider run is verified separately."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from engine.application_engineering import file_task_runner
from engine.application_engineering.change_audit import audit_change, format_leak_lines, snapshot
from engine.application_engineering.file_verification import build_value, outcome, read_back, write_record
from engine.application_engineering.file_verification_settings import (
    SETTINGS_PATH, FileVerificationError, load_settings,
)
from engine.application_engineering.unittest_summary import parse as parse_unittest
from engine.application_engineering.verification_contract import verification_reasons
from engine.data_engine.record_writer import DataEngineRecordWriter
from engine.query import QueryService
from engine.storage.json_backend import LocalJsonStorageBackend

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = load_settings(ROOT)
FILE = "app/calc.py"
BEFORE = b""
AFTER = b"def total(values):\n    return sum(values)\n"
SPEC_KEYS = {"task_id", "file", "before_sha256", "after_sha256", "model_selection", "tool_execution",
             "diff_audit", "verification", "repair_history", "outcome"}


def h(data):
    return hashlib.sha256(data).hexdigest()


def agent(before=BEFORE, after=AFTER, **fields):
    result = {"agent_execution_success": True, "files_changed": [FILE], "unexpected_changes": [],
              "model": "registered-model", "execution_id": "e1",
              "target_hashes": {FILE: {"before": h(before), "after": h(after)}}}
    result.update(fields)
    return result


def audit(before=BEFORE, after=AFTER, file=FILE, **fields):
    return audit_change(file=file, before=before, after=after,
                        agent_result=agent(before, after, **fields), settings=SETTINGS)


def test_record_identity_comes_from_configuration():
    config = json.loads((ROOT / SETTINGS_PATH).read_text())
    assert SETTINGS.record == config["record"]


@pytest.mark.parametrize("change", [
    lambda d: d.update(schema_version=2), lambda d: d.pop("record"),
    lambda d: d["record"].update(source=" "), lambda d: d.update(max_diff_characters=0),
    lambda d: d["format_leak"].update(patterns=["("]),
    lambda d: d.pop("verification"), lambda d: d["verification"].update(runtime_kind="none"),
    lambda d: d["verification"].update(isolation_class="none"),
    lambda d: d["verification"].update(required_stages=[]),
    lambda d: d["verification"].pop("tests"),
    lambda d: d["verification"]["tests"].update(stage="build"),
    lambda d: d["verification"]["tests"].update(runner="nose"),
    lambda d: d["verification"]["tests"].update(minimum_executed=0),
    lambda d: d["verification"]["tests"].update(minimum_executed=True),
])
def test_invalid_configuration_fails_closed(tmp_path, change):
    document = json.loads((ROOT / SETTINGS_PATH).read_text())
    change(document)
    (tmp_path / SETTINGS_PATH).parent.mkdir(parents=True)
    (tmp_path / SETTINGS_PATH).write_text(json.dumps(document))
    with pytest.raises(FileVerificationError):
        load_settings(tmp_path)


@pytest.mark.parametrize("name", ["../outside.py", "/etc/passwd", ""])
def test_snapshot_refuses_paths_outside_the_workspace(tmp_path, name):
    with pytest.raises(FileVerificationError):
        snapshot(tmp_path, name)


def test_snapshot_of_missing_file_is_none(tmp_path):
    assert snapshot(tmp_path, FILE) is None


def test_clean_change_passes_with_diff_and_hashes():
    result = audit()
    assert result["passed"] is True and result["reasons"] == []
    assert result["before_sha256"] == h(BEFORE) and result["after_sha256"] == h(AFTER)
    assert result["lines_added"] == 2 and result["lines_removed"] == 0
    assert "+def total(values):" in result["unified_diff"]


def test_reply_format_written_into_the_file_is_rejected():
    leaked = b"```diff\n```\n"
    result = audit(after=leaked)
    assert "format_leak" in result["reasons"] and result["format_leak_lines"] == [1, 2]
    hunk = b"@@ -0,0 +1,2 @@\ndef total(values):\n"
    assert "format_leak" in audit(after=hunk)["reasons"]


def test_documentation_files_may_contain_fences():
    assert format_leak_lines("```bash\nls\n```\n", "README.md", SETTINGS) == []


@pytest.mark.parametrize("kwargs, reason", [
    ({"agent_execution_success": False}, "agent_execution_failed"),
    ({"files_changed": [FILE, "app/other.py"]}, "unauthorized_changes"),
    ({"unexpected_changes": ["app/other.py"]}, "unauthorized_changes"),
    ({"after": BEFORE}, "file_unchanged"),
    ({"after": b"  \n"}, "file_empty"),
    ({"after": b"\xff\xfe"}, "not_utf8"),
])
def test_each_failure_is_reported(kwargs, reason):
    after = kwargs.pop("after", AFTER)
    result = audit(after=after, **kwargs)
    assert reason in result["reasons"] and result["passed"] is False


def test_hashes_must_agree_with_the_agent_audit():
    result = audit_change(file=FILE, before=BEFORE, after=AFTER,
                          agent_result=agent(after=b"something else"), settings=SETTINGS)
    assert "hash_mismatch_with_agent_audit" in result["reasons"]


def test_diff_is_capped():
    big = ("x = 1\n" * 20000).encode()
    result = audit(after=big)
    assert result["diff_truncated"] is True
    assert len(result["unified_diff"]) == SETTINGS.max_diff_characters


UNITTEST_OK = "..\n" + "-" * 70 + "\nRan 2 tests in 0.001s\n\nOK\n"


def step(**fields):
    """One stage result in the shape ApplicationEngineeringRuntime records."""
    result = {"stage": "test", "execution_id": "x1", "runtime_kind": SETTINGS.runtime_kind,
              "isolation_class": SETTINGS.isolation_class, "exit_code": 0, "success": True, "timed_out": False,
              "stdout": "", "stderr": UNITTEST_OK}
    result.update(fields)
    return result


def proof(after=AFTER, **fields):
    verification = {"passed": True, "verified_sha256": h(after), "steps": [step()]}
    verification.update(fields)
    return verification


def test_complete_sandbox_evidence_meets_the_contract():
    assert verification_reasons(proof(), h(AFTER), SETTINGS) == []


@pytest.mark.parametrize("verification, reason", [
    ({"passed": True}, "verification_has_no_steps"),
    (proof(passed=False), "verification_not_passed"),
    (proof(verified_sha256="other"), "verification_hash_mismatch"),
    (proof(steps=[step(runtime_kind="podman")]), "step_0_wrong_isolation"),
    (proof(steps=[step(isolation_class="host_os")]), "step_0_wrong_isolation"),
    (proof(steps=[step(exit_code=1)]), "step_0_failed"),
    (proof(steps=[step(exit_code=True)]), "step_0_failed"),
    (proof(steps=[step(success=False)]), "step_0_failed"),
    (proof(steps=[step(timed_out=True)]), "step_0_failed"),
    (proof(steps=[step(execution_id="")]), "step_0_no_execution_id"),
    (proof(steps=[step(stage="compile")]), "missing_stage_test"),
    (proof(steps=["text"]), "step_0_invalid"),
    ("passed", "verification_invalid"),
    (proof(steps=[step(stderr="")]), "step_0_no_test_summary"),
    (proof(steps=[step(stderr="hello\n")]), "step_0_no_test_summary"),
    (proof(steps=[step(stderr="Ran 1 test in 0.001s\n\nFAILED (failures=1)\n")]), "step_0_tests_not_ok"),
    (proof(steps=[step(stderr="Ran 0 tests in 0.000s\n\nNO TESTS RAN\n")]), "step_0_too_few_tests_executed"),
    (proof(steps=[step(stderr="Ran 1 test in 0.000s\n\nOK (skipped=1)\n")]), "step_0_too_few_tests_executed"),
])
def test_incomplete_evidence_never_verifies(verification, reason):
    assert reason in verification_reasons(verification, h(AFTER), SETTINGS)


@pytest.mark.parametrize("passed, verification, expected", [
    (False, None, "rejected"), (True, None, "awaiting_verification"),
    (True, {"passed": False}, "rejected"), (True, {"passed": True}, "rejected"),
    (True, proof(), "verified"), (False, proof(), "rejected"),
])
def test_outcome_never_advances_on_failure(passed, verification, expected):
    assert outcome({"passed": passed, "after_sha256": h(AFTER)}, verification, SETTINGS) == expected


def test_verified_record_carries_the_contract_check():
    value = build_value(task_id="t1", file=FILE, agent_result=agent(), diff_audit=audit(),
                        settings=SETTINGS, verification=proof())
    assert value["outcome"] == "verified" and value["verification"]["contract_reasons"] == []
    weak = build_value(task_id="t1", file=FILE, agent_result=agent(), diff_audit=audit(),
                       settings=SETTINGS, verification={"passed": True})
    assert weak["outcome"] == "rejected" and weak["verification"]["contract_reasons"]


def test_record_value_has_exactly_the_specified_fields():
    value = build_value(task_id="t1", file=FILE, agent_result=agent(), diff_audit=audit(), settings=SETTINGS)
    assert set(value) == SPEC_KEYS
    assert value["outcome"] == "awaiting_verification"
    assert value["model_selection"]["model"] == "registered-model"
    assert value["tool_execution"]["tool"] == "aider"


def test_task_id_is_required():
    with pytest.raises(FileVerificationError):
        build_value(task_id=" ", file=FILE, agent_result=agent(), diff_audit=audit(), settings=SETTINGS)


def _store(tmp_path):
    query = QueryService(LocalJsonStorageBackend(str(tmp_path / "evidence.json")))
    return DataEngineRecordWriter(query_service=query), query


def test_record_round_trips_through_the_data_engine(tmp_path):
    writer, query = _store(tmp_path)
    value = build_value(task_id="t1", file=FILE, agent_result=agent(), diff_audit=audit(), settings=SETTINGS)
    write_record(writer, value, SETTINGS)
    (stored,) = read_back(query, "t1", SETTINGS)
    assert {k: stored[k] for k in ("source", "category", "data_type", "unit")} == SETTINGS.record
    assert stored["value"] == value
    assert "sensor_type" not in stored
    assert read_back(query, "other", SETTINGS) == []


def _workspace(tmp_path):
    work = tmp_path / "work"
    (work / "app").mkdir(parents=True)
    (work / FILE).write_bytes(BEFORE)
    return work


def test_runner_records_a_rejection_when_the_agent_did_not_run(monkeypatch, tmp_path):
    writer, query = _store(tmp_path)
    monkeypatch.setattr(file_task_runner, "dispatch_file_task", lambda *a, **k: None)
    value = file_task_runner.run_file_task(ROOT, _workspace(tmp_path), writer,
                                           task_id="t2", file=FILE, task="Implement total().")
    assert value["outcome"] == "rejected"
    assert "agent_execution_failed" in value["diff_audit"]["reasons"]
    assert read_back(query, "t2", SETTINGS)[0]["value"] == value


def test_runner_refuses_invalid_tasks_before_dispatch(tmp_path):
    writer, query = _store(tmp_path)
    from engine.application_generation.agent_dispatcher import FileTaskError
    with pytest.raises(FileTaskError):
        file_task_runner.run_file_task(ROOT, _workspace(tmp_path), writer,
                                       task_id="t3", file=FILE, task=" ")
    assert read_back(query, "t3", SETTINGS) == []


@pytest.mark.parametrize("output, expected", [
    (UNITTEST_OK, {"status": "OK", "tests_run": 2, "tests_executed": 2}),
    ("Ran 1 test in 0.001s\n\nFAILED (failures=1, errors=2)\n",
     {"status": "FAILED", "failures": 1, "errors": 2}),
    ("Ran 0 tests in 0.000s\n\nNO TESTS RAN\n", {"status": "NO TESTS RAN", "tests_executed": 0}),
    ("Ran 3 tests in 0.010s\n\nOK (skipped=2)\n", {"status": "OK", "tests_executed": 1, "skipped": 2}),
    ("Ran 3 tests in 0.1s\n\nOK (expected failures=1)\n", {"status": "OK", "expected_failures": 1}),
    ("Ran 9 tests in 0.1s\n\nOK\nlater\nRan 1 test in 0.1s\n\nFAILED (errors=1)\n", {"status": "FAILED", "tests_run": 1}),
])
def test_unittest_summary_is_read_from_the_runner_output(output, expected):
    summary = parse_unittest(output)
    assert {k: summary[k] for k in expected} == expected


@pytest.mark.parametrize("output", ["", "hello\n", "Ran 2 tests in 0.1s\n", None, 3])
def test_no_finished_unittest_run_means_no_summary(output):
    assert parse_unittest(output) is None


def test_minimum_executed_tests_comes_from_configuration(tmp_path):
    document = json.loads((ROOT / SETTINGS_PATH).read_text())
    document["verification"]["tests"]["minimum_executed"] = 3
    (tmp_path / SETTINGS_PATH).parent.mkdir(parents=True)
    (tmp_path / SETTINGS_PATH).write_text(json.dumps(document))
    settings = load_settings(tmp_path)
    assert "step_0_too_few_tests_executed" in verification_reasons(proof(), h(AFTER), settings)
    assert verification_reasons(proof(), h(AFTER), SETTINGS) == []
