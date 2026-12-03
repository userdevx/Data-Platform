"""Judge one acceptance case from its stored evidence, outside the sandbox.

The sandbox only ran the call. Here DataWorc checks that the run happened
in the configured isolation on exactly the files it hashed, reads the one
result line the runner printed, and compares it with the expected value,
which never entered the sandbox. Pure functions: the same evidence always
gives the same reasons, so a stored record can be judged again on replay."""

from __future__ import annotations

import json
from typing import Any, Optional

from engine.application_engineering.acceptance_cases import (
    CASE_FIELDS,
    AcceptanceCaseError,
    canonical,
    case_input,
    validate_cases,
)
from engine.application_engineering.acceptance_runner import CASE_INPUT, MARKER, RUNNER_NAME
from engine.application_engineering.change_audit import sha256
from engine.application_engineering.script_command import guest_argv


def result_line(stdout: Any) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """The runner's one result, or why there is none. More than one result line is refused."""
    if not isinstance(stdout, str):
        return None, "no_result"
    lines = [line for line in stdout.splitlines() if line.startswith(MARKER + " ")]
    if not lines:
        return None, "no_result"
    if len(lines) > 1:
        return None, "ambiguous_result"
    try:
        result = json.loads(lines[0][len(MARKER) + 1:])
    except ValueError:
        return None, "unreadable_result"
    if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
        return None, "unreadable_result"
    return result, None


def _run_reasons(step: Any, settings: Any) -> list[str]:
    if not isinstance(step, dict):
        return ["no_run"]
    reasons = []
    if step.get("runtime_kind") != settings.runtime_kind or step.get("isolation_class") != settings.isolation_class:
        reasons.append("wrong_isolation")
    if (step.get("success") is not True or type(step.get("exit_code")) is not int or step["exit_code"] != 0
            or step.get("timed_out") is not False):
        reasons.append("run_failed")
    if not isinstance(step.get("execution_id"), str) or not step["execution_id"].strip():
        reasons.append("no_execution_id")
    if step.get("stage") != settings.acceptance_stage:
        reasons.append("wrong_stage")
    if step.get("argv") != guest_argv(RUNNER_NAME):
        reasons.append("did_not_run_the_runner")
    return reasons


def _input_reasons(file: str, case: dict[str, Any], after_sha256: Optional[str], settings: Any) -> list[str]:
    try:
        (planned,) = validate_cases(file, [{k: case[k] for k in CASE_FIELDS if k in case}])
        input_sha256 = sha256(case_input(file, planned))
    except AcceptanceCaseError:
        return ["case_invalid"]
    copied = case.get("copied_files")
    if not isinstance(copied, dict):
        return ["no_copied_files"]
    reasons = []
    if case.get("input_sha256") != input_sha256 or copied.get(CASE_INPUT) != input_sha256:
        reasons.append("input_mismatch")
    if after_sha256 is None or copied.get(file) != after_sha256:
        reasons.append("file_mismatch")
    if copied.get(RUNNER_NAME) != settings.runner_sha256:
        reasons.append("runner_mismatch")
    return reasons


def _result_reasons(case: dict[str, Any]) -> list[str]:
    result, missing = result_line((case.get("step") or {}).get("stdout"))
    if missing:
        return [missing]
    if not result["ok"]:
        return ["raised"]
    try:
        return [] if canonical(result.get("value")) == canonical(case.get("expected")) else ["wrong_result"]
    except (TypeError, ValueError):
        return ["wrong_result"]


def case_reasons(file: str, case: Any, after_sha256: Optional[str], settings: Any) -> list[str]:
    """Every reason this case does not pass; empty only when it does."""
    if not isinstance(case, dict):
        return ["case_invalid"]
    reasons = _run_reasons(case.get("step"), settings) + _input_reasons(file, case, after_sha256, settings)
    return reasons + _result_reasons(case)
