"""Deterministic checks of acceptance cases, the runner protocol, the
judge and the sandbox evidence collection. The runner is run here as a
plain subprocess on fixture modules written by these tests (never on
generated code); the sandbox manager is scripted. Real gVisor runs are
verified separately."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from engine.application_engineering import acceptance_runner
from engine.application_engineering.acceptance_cases import AcceptanceCaseError, canonical, case_input, module_of, validate_cases
from engine.application_engineering.acceptance_judge import case_reasons, result_line
from engine.application_engineering.acceptance_runner import CASE_INPUT, MARKER, RUNNER_NAME
from engine.application_engineering.acceptance_verification import run_acceptance_cases
from engine.application_engineering.execution_policy import BuilderExecutionPolicy
from engine.application_engineering.file_verification import build_value
from engine.application_engineering.file_verification_settings import FileVerificationError, load_settings, runner_source
from engine.application_engineering.runtime import ApplicationEngineeringRuntime
from engine.application_engineering.verification_contract import verification_reasons
from engine.data_engine.record_writer import DataEngineRecordWriter
from engine.query import QueryService
from engine.sandbox.models import IsolationClass, RuntimeKind, SandboxResult
from engine.storage.json_backend import LocalJsonStorageBackend
from tests.application_engineering.acceptance_evidence import case_record, h, passing_evidence, result_stdout

ROOT = Path(__file__).resolve().parents[2]
FV = load_settings(ROOT)
FILE = "app/calc.py"
CODE = b"def total(values):\n    return sum(values)\n"
CASES = validate_cases(FILE, [{"case_id": "sum", "function": "total", "args": [[1, 2, 3]], "expected": 6},
                              {"case_id": "empty", "function": "total", "args": [[]], "expected": 0}])
CASE = CASES[0]


# ----- cases -----

def test_module_of_a_workspace_file():
    assert module_of("app/calc.py") == "app.calc" and module_of("calc.py") == "calc"
    for bad in ("app/calc.txt", "app/my-calc.py", "class.py", "/app/calc.py", "json.py", "os/path.py",
                "dataworc_acceptance_runner.py"):
        with pytest.raises(AcceptanceCaseError):
            module_of(bad)


def test_cases_are_normalized_with_defaults():
    assert validate_cases(FILE, [{"case_id": "c", "function": "f", "expected": None}]) == [
        {"case_id": "c", "function": "f", "args": [], "kwargs": {}, "expected": None}]


def test_canonical_keeps_types_apart():
    assert len({canonical(1), canonical(1.0), canonical(True), canonical("1")}) == 4
    assert canonical({"b": 1, "a": 2}) == canonical({"a": 2, "b": 1})


def test_the_sandbox_input_never_holds_the_expected_value():
    call = json.loads(case_input(FILE, {**CASE, "expected": "secret-value"}))
    assert call == {"module": "app.calc", "function": "total", "args": [[1, 2, 3]], "kwargs": {}}
    assert b"secret-value" not in case_input(FILE, {**CASE, "expected": "secret-value"})


# ----- runner protocol (subprocess on fixture modules written here) -----

def run_runner(tmp_path, module_source, case=CASE, file=FILE, call=None, flags=("-I", "-S"), extra=None):
    """The runner as the sandbox runs it: an empty environment and no host site
    configuration (-S), so nothing the host makes importable can stand in for the
    workspace file. Without -I, the runner's own folder starts on the import path,
    exactly as in the sandbox."""
    (tmp_path / file).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / file).write_text(module_source)
    for name, source in (extra or {}).items():
        (tmp_path / name).write_text(source)
    (tmp_path / RUNNER_NAME).write_bytes(runner_source())
    (tmp_path / CASE_INPUT).write_bytes(call if call is not None else case_input(file, case))
    done = subprocess.run([sys.executable, *flags, str(tmp_path / RUNNER_NAME)], cwd=tmp_path, capture_output=True,
                          text=True, timeout=30, env={})
    return done.returncode, done.stdout


def test_runner_prints_one_result_line(tmp_path):
    code, stdout = run_runner(tmp_path, CODE.decode())
    assert code == 0 and result_line(stdout) == ({"ok": True, "value": 6}, None)


def test_runner_reports_an_exception_by_type(tmp_path):
    _, stdout = run_runner(tmp_path, "def total(values):\n    raise ValueError('x')\n")
    assert result_line(stdout) == ({"error": "ValueError", "ok": False}, None)


def test_forged_unittest_summary_and_early_exit_leave_no_result(tmp_path):
    forged = ("import os, sys\nsys.stderr.write('Ran 1 test in 0.000s\\n\\nOK\\n')\nsys.stderr.flush()\n"
              "os._exit(0)\n")
    code, stdout = run_runner(tmp_path, forged)
    assert code == 0 and result_line(stdout) == (None, "no_result")


def test_a_same_named_module_from_outside_the_workspace_is_never_called(tmp_path):
    """The runner already imported the standard json module; a workspace json.py must not be
    silently replaced by it."""
    call = canonical({"module": "json", "function": "dumps", "args": [1], "kwargs": {}}).encode()
    code, stdout = run_runner(tmp_path, "def dumps(value):\n    return 'workspace'\n", file="json.py", call=call)
    assert code == 0 and result_line(stdout) == ({"error": acceptance_runner.OUTSIDE_WORKSPACE, "ok": False}, None)


def test_a_workspace_file_cannot_replace_a_module_the_runner_uses(tmp_path):
    """Run as the sandbox runs it, with the workspace first on the import path: a
    workspace json.py that would print a passing result is never imported by the runner."""
    hijack = ("import os, sys\nsys.stdout.write('" + MARKER + " {\"ok\": true, \"value\": 6}\\n')\n"
              "sys.stdout.flush()\nos._exit(0)\n")
    code, stdout = run_runner(tmp_path, "def total(values):\n    return 0\n", flags=("-S",),
                              extra={"json.py": hijack})
    assert code == 0 and result_line(stdout) == ({"ok": True, "value": 0}, None)


def test_the_runner_names_are_the_ones_the_judge_uses():
    assert (RUNNER_NAME, CASE_INPUT, MARKER) == (acceptance_runner.RUNNER_NAME, acceptance_runner.CASE_INPUT,
                                                 acceptance_runner.MARKER)
    assert h(runner_source()) == FV.runner_sha256


# ----- judge and contract -----

def record(**fields):
    return case_record(FV, FILE, h(CODE), CASE, **fields)


@pytest.mark.parametrize("stdout, reason", [
    ("", "no_result"), ("Ran 1 test in 0.0s\n\nOK\n", "no_result"),
    (result_stdout(6) * 2, "ambiguous_result"), (f"{MARKER} not json\n", "unreadable_result"),
    (f"{MARKER} [1]\n", "unreadable_result"), (result_stdout(7), "wrong_result"),
    (result_stdout(6.0), "wrong_result"), (result_stdout("6"), "wrong_result"),
    (result_stdout("ValueError", ok=False), "raised"),
])
def test_only_the_expected_result_passes(stdout, reason):
    assert reason in case_reasons(FILE, record(stdout=stdout), h(CODE), FV)


@pytest.mark.parametrize("stdout", [None, 3, b"x"])
def test_output_that_is_not_text_has_no_result(stdout):
    assert result_line(stdout) == (None, "no_result")


def test_noise_around_one_correct_result_still_passes():
    assert case_reasons(FILE, record(stdout="hello\n" + result_stdout(6) + "bye\n"), h(CODE), FV) == []


@pytest.mark.parametrize("fields, reason", [
    ({"runtime_kind": "podman"}, "wrong_isolation"), ({"isolation_class": "host_os"}, "wrong_isolation"),
    ({"exit_code": 1}, "run_failed"), ({"exit_code": True}, "run_failed"), ({"success": False}, "run_failed"),
    ({"timed_out": True}, "run_failed"), ({"execution_id": " "}, "no_execution_id"),
    ({"stage": "build"}, "wrong_stage"), ({"argv": ["python3", "/workspace/app/calc.py"]}, "did_not_run_the_runner"),
])
def test_the_run_itself_must_be_the_sandboxed_runner(fields, reason):
    assert reason in case_reasons(FILE, record(**fields), h(CODE), FV)


@pytest.mark.parametrize("change, reason", [
    (lambda r: r["copied_files"].update({FILE: "0" * 64}), "file_mismatch"),
    (lambda r: r["copied_files"].update({RUNNER_NAME: "0" * 64}), "runner_mismatch"),
    (lambda r: r["copied_files"].update({CASE_INPUT: "0" * 64}), "input_mismatch"),
    (lambda r: r.update(input_sha256="0" * 64), "input_mismatch"),
    (lambda r: r.update(args=[[1, 2]]), "input_mismatch"),
    (lambda r: r.pop("copied_files"), "no_copied_files"),
    (lambda r: r.update(function="1bad"), "case_invalid"),
])
def test_the_run_must_be_on_the_hashed_files(change, reason):
    case = record()
    change(case)
    assert reason in case_reasons(FILE, case, h(CODE), FV)


def proof():
    return passing_evidence(FV, FILE, h(CODE), CASES)


def test_complete_evidence_meets_the_contract():
    assert verification_reasons(proof(), h(CODE), FV) == []


@pytest.mark.parametrize("change, reason", [
    (lambda v: v.update(method="unittest"), "verification_method_unknown"),
    (lambda v: v.update(runner_sha256="0" * 64), "runner_not_pinned"),
    (lambda v: v.update(verified_sha256="0" * 64), "verification_hash_mismatch"),
    (lambda v: v.update(cases=[]), "verification_has_no_cases"),
    (lambda v: v.update(cases=[v["cases"][0], v["cases"][0]]), "case_ids_not_unique"),
    (lambda v: v["cases"][1]["step"].update(stdout=result_stdout(1)), "case_empty_wrong_result"),
])
def test_incomplete_evidence_never_verifies(change, reason):
    verification = proof()
    change(verification)
    assert reason in verification_reasons(verification, h(CODE), FV)


def test_verified_needs_every_case():
    audit = {"passed": True, "before_sha256": None, "after_sha256": h(CODE)}
    value = build_value(task_id="t", file=FILE, agent_result={}, diff_audit=audit, settings=FV, verification=proof())
    assert value["outcome"] == "verified"
    failing = proof()
    failing["cases"][1]["step"]["stdout"] = ""
    value = build_value(task_id="t", file=FILE, agent_result={}, diff_audit=audit, settings=FV, verification=failing)
    assert value["outcome"] == "rejected" and value["verification"]["contract_reasons"] == ["case_empty_no_result"]


# ----- evidence collection with a scripted sandbox -----

class ScriptedSandbox:
    """Answers each run like the runner would for code that is correct; records what it was given."""

    def __init__(self, answer=lambda call: result_stdout(sum(call["args"][0]))):
        self.answer, self.seen = answer, []

    def execute(self, request):
        root = Path(request.working_directory)
        files = sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())
        call = json.loads((root / CASE_INPUT).read_text())
        self.seen.append({"files": files, "call": call, "request": request})
        return SandboxResult(runtime_kind=RuntimeKind.GVISOR, isolation_class=IsolationClass.KERNEL_EMULATION,
                             command=tuple(request.command), exit_code=0, stdout=self.answer(call), stderr="",
                             timed_out=False, duration_seconds=0.1)


@pytest.fixture
def work(tmp_path):
    work = tmp_path / "work"
    (work / "app").mkdir(parents=True)
    (work / FILE).write_bytes(CODE)
    (work / "app" / "notes.md").write_text("context\n")
    return work


def collect(work, tmp_path, sandbox, expected=h(CODE), read_files=("app/notes.md",), cases=CASES):
    query = QueryService(LocalJsonStorageBackend(str(tmp_path / "evidence.json")))
    writer = DataEngineRecordWriter(query_service=query)

    def runtime_for(root, case_id):
        return ApplicationEngineeringRuntime(project_root=ROOT, workspace=root, application_id="app-1",
                                             requirement_id=case_id, writer=writer,
                                             execution_policy=BuilderExecutionPolicy.load(ROOT), sandbox_manager=sandbox)
    return run_acceptance_cases(runtime_for, work, file=FILE, expected_sha256=expected, read_files=list(read_files),
                                cases=cases, settings=FV)


def test_each_case_runs_once_on_its_own_private_copy(work, tmp_path):
    sandbox = ScriptedSandbox()
    evidence = collect(work, tmp_path, sandbox)
    assert verification_reasons(evidence, h(CODE), FV) == []
    assert [s["call"]["args"] for s in sandbox.seen] == [[[1, 2, 3]], [[]]]
    roots = {s["request"].working_directory for s in sandbox.seen}
    assert len(roots) == 2 and not any(Path(r).exists() for r in roots)
    for seen in sandbox.seen:
        assert seen["files"] == sorted([FILE, "app/notes.md", RUNNER_NAME, CASE_INPUT])
        assert "expected" not in seen["call"]
        assert seen["request"].network_enabled is False and seen["request"].writable_workspace is False


def test_a_file_that_is_not_the_audited_change_is_not_run(work, tmp_path):
    sandbox = ScriptedSandbox()
    evidence = collect(work, tmp_path, sandbox, expected="0" * 64)
    assert sandbox.seen == [] and evidence["cases"] == []
    assert "verification_hash_mismatch" in verification_reasons(evidence, "0" * 64, FV)


def test_wrong_answers_are_rejected_with_their_output(work, tmp_path):
    evidence = collect(work, tmp_path, ScriptedSandbox(answer=lambda call: result_stdout(42)))
    reasons = verification_reasons(evidence, h(CODE), FV)
    assert "case_sum_wrong_result" in reasons and "case_empty_wrong_result" in reasons
    assert evidence["cases"][0]["step"]["stdout"] == result_stdout(42)


@pytest.mark.parametrize("reads", [[RUNNER_NAME], [CASE_INPUT]])
def test_reserved_runner_names_are_refused(work, tmp_path, reads):
    with pytest.raises(FileVerificationError):
        collect(work, tmp_path, ScriptedSandbox(), read_files=reads)


def test_missing_context_files_are_not_copied(work, tmp_path):
    sandbox = ScriptedSandbox()
    collect(work, tmp_path, sandbox, read_files=["app/missing.py"])
    assert sandbox.seen[0]["files"] == sorted([FILE, RUNNER_NAME, CASE_INPUT])
