"""Builds acceptance evidence in the exact shape the sandbox run records,
for deterministic tests of the rules that judge it. Not a test of the
sandbox: real gVisor runs are verified separately."""

from __future__ import annotations

import hashlib
import json

from engine.application_engineering.acceptance_cases import case_input
from engine.application_engineering.acceptance_runner import CASE_INPUT, MARKER, RUNNER_NAME
from engine.application_engineering.script_command import guest_argv
from engine.application_engineering.verification_contract import METHOD


def h(data):
    return hashlib.sha256(data).hexdigest()


def result_stdout(value, ok=True):
    body = {"ok": True, "value": value} if ok else {"ok": False, "error": value}
    return f"{MARKER} {json.dumps(body, sort_keys=True)}\n"


def case_record(settings, file, after_sha256, case, stdout=None, **step_fields):
    call = case_input(file, case)
    step = {"stage": settings.acceptance_stage, "execution_id": "exec-" + case["case_id"],
            "runtime_kind": settings.runtime_kind, "isolation_class": settings.isolation_class,
            "exit_code": 0, "success": True, "timed_out": False, "argv": guest_argv(RUNNER_NAME),
            "stdout": result_stdout(case["expected"]) if stdout is None else stdout, "stderr": ""}
    step.update(step_fields)
    return {**case, "input_sha256": h(call), "step": step,
            "copied_files": {file: after_sha256, RUNNER_NAME: settings.runner_sha256, CASE_INPUT: h(call)}}


def passing_evidence(settings, file, after_sha256, cases):
    return {"method": METHOD, "file": file, "runner_sha256": settings.runner_sha256, "verified_sha256": after_sha256,
            "cases": [case_record(settings, file, after_sha256, case) for case in cases]}
