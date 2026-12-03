"""Run a file's acceptance cases in the Builder sandbox (gVisor) and
collect the evidence, for DataWorc to judge outside the sandbox.

Each case runs on its own private copy: the file, its read-only context
files, DataWorc's pinned acceptance runner and that case's call (never its
expected value), written from bytes read and hashed once, into a fresh
directory nothing else writes to. The sandbox mounts it read-only with no
network. What was copied is exactly what was hashed and run. The stage
result is kept exactly as the runtime recorded it. No verdict is formed
here: the verification contract judges this evidence, the same way now and
on every replay."""

from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Optional

from engine.application_engineering.acceptance_cases import CASE_FIELDS, case_input
from engine.application_engineering.acceptance_runner import CASE_INPUT, RUNNER_NAME
from engine.application_engineering.change_audit import sha256, snapshot
from engine.application_engineering.file_verification_settings import (
    FileVerificationError,
    FileVerificationSettings,
    runner_source,
)
from engine.application_engineering.models import ValidationStep
from engine.application_engineering.runtime import ApplicationEngineeringRuntime
from engine.application_engineering.script_command import INTERPRETER
from engine.application_engineering.verification_contract import METHOD

RuntimeFor = Callable[[Path, str], Any]  # (private workspace, case id) -> object with run_step(step)


def _sources(workspace: Path, file: str, read_files: list[str], settings: FileVerificationSettings) -> dict[str, bytes]:
    """Every file a case needs, read once. The runner must still be the pinned one."""
    if file in (RUNNER_NAME, CASE_INPUT) or {RUNNER_NAME, CASE_INPUT} & set(read_files):
        raise FileVerificationError("A task file may not use a name reserved for the acceptance runner.")
    runner = runner_source()
    if sha256(runner) != settings.runner_sha256:
        raise FileVerificationError("The acceptance runner does not match its pinned hash.")
    sources = {name: data for name in read_files if (data := snapshot(workspace, name)) is not None}
    sources[file] = snapshot(workspace, file)
    sources[RUNNER_NAME] = runner
    return sources


def _write_copy(root: Path, sources: dict[str, bytes]) -> dict[str, str]:
    copied = {}
    for name, data in sources.items():
        target = root / name
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        target.write_bytes(data)
        os.chmod(target, 0o644)
        copied[name] = sha256(data)
    return copied


def _run_case(runtime_for: RuntimeFor, file: str, case: dict[str, Any], sources: dict[str, bytes],
              settings: FileVerificationSettings) -> dict[str, Any]:
    call = case_input(file, case)
    with TemporaryDirectory(prefix="dataworc-acceptance-") as base:
        root = Path(base) / "workspace"
        root.mkdir(mode=0o755)
        copied = _write_copy(root, {**sources, CASE_INPUT: call})
        step = runtime_for(root, case["case_id"]).run_step(ValidationStep(
            description=f"{settings.acceptance_stage}: acceptance {case['case_id']}",
            command=f"{INTERPRETER} {RUNNER_NAME}"))
    return {**{k: case[k] for k in CASE_FIELDS}, "input_sha256": sha256(call), "copied_files": copied, "step": step}


def run_acceptance_cases(
    runtime_for: RuntimeFor,
    workspace: Path,
    *,
    file: str,
    expected_sha256: Optional[str],
    read_files: list[str],
    cases: list[dict[str, Any]],
    settings: FileVerificationSettings,
) -> dict[str, Any]:
    """Evidence for one file: every planned case, run once in the sandbox."""
    sources = _sources(Path(workspace), file, list(read_files), settings)
    file_hash = sha256(sources[file])
    evidence = {"method": METHOD, "file": file, "runner_sha256": settings.runner_sha256,
                "verified_sha256": file_hash, "cases": []}
    if file_hash is None or file_hash != expected_sha256:
        return evidence  # the file is not the audited change; nothing is run
    evidence["cases"] = [_run_case(runtime_for, file, case, sources, settings) for case in cases]
    return evidence


def builder_runtime_for(project_root: Path, writer: Any, application_id: str) -> RuntimeFor:
    """Runtimes on the Builder sandbox, one per private case copy."""
    def runtime_for(root: Path, case_id: str) -> Any:
        return ApplicationEngineeringRuntime(project_root=Path(project_root), workspace=root,
                                             application_id=application_id, requirement_id=case_id, writer=writer)
    return runtime_for
