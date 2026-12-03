"""What verification evidence must show before a file may count as verified.

Verification is the list of Application Engineering stage results for the
file (the same shape ApplicationEngineeringRuntime records for each stage).
It counts only when every stage ran in the configured sandbox runtime and
isolation, succeeded with exit code 0 without timing out, carries its own
execution id, the required stages are all present, and the file hash it
verified is the hash the change audit recorded. The test stage must also
show a finished unittest run whose result is OK with at least the
configured number of tests actually executed (skipped tests do not count),
so a process that merely exits 0 is not proof. Anything else is a reason
to reject; an empty list of reasons is the only way to "verified"."""

from __future__ import annotations

from typing import Any, Optional

from engine.application_engineering.file_verification_settings import FileVerificationSettings
from engine.application_engineering.unittest_summary import parse as parse_unittest


def _step_reasons(index: int, step: Any, settings: FileVerificationSettings) -> list[str]:
    if not isinstance(step, dict):
        return [f"step_{index}_invalid"]
    reasons = []
    if step.get("runtime_kind") != settings.runtime_kind or step.get("isolation_class") != settings.isolation_class:
        reasons.append(f"step_{index}_wrong_isolation")
    exit_code = step.get("exit_code")
    if (step.get("success") is not True or type(exit_code) is not int or exit_code != 0
            or step.get("timed_out") is not False):
        reasons.append(f"step_{index}_failed")
    if not isinstance(step.get("execution_id"), str) or not step["execution_id"].strip():
        reasons.append(f"step_{index}_no_execution_id")
    if not isinstance(step.get("stage"), str):
        reasons.append(f"step_{index}_no_stage")
    if step.get("stage") == settings.tests_stage:
        reasons.extend(_test_reasons(index, step, settings))
    return reasons


def _test_reasons(index: int, step: dict, settings: FileVerificationSettings) -> list[str]:
    """The test stage must show real tests passing, read from the runner's own summary."""
    summary = parse_unittest(step.get("stderr"))
    if summary is None:
        return [f"step_{index}_no_test_summary"]
    reasons = []
    if summary["status"] != "OK":
        reasons.append(f"step_{index}_tests_not_ok")
    if summary["tests_executed"] < settings.minimum_tests_executed:
        reasons.append(f"step_{index}_too_few_tests_executed")
    return reasons


def verification_reasons(
    verification: Any,
    after_sha256: Optional[str],
    settings: FileVerificationSettings,
) -> list[str]:
    """Every reason the evidence does not prove the file; empty only for proof."""
    if not isinstance(verification, dict):
        return ["verification_invalid"]
    reasons = []
    if verification.get("passed") is not True:
        reasons.append("verification_not_passed")
    if after_sha256 is None or verification.get("verified_sha256") != after_sha256:
        reasons.append("verification_hash_mismatch")
    steps = verification.get("steps")
    if not isinstance(steps, list) or not steps:
        return reasons + ["verification_has_no_steps"]
    for index, step in enumerate(steps):
        reasons.extend(_step_reasons(index, step, settings))
    stages = {step.get("stage") for step in steps if isinstance(step, dict)}
    reasons.extend(f"missing_stage_{stage}" for stage in settings.required_stages if stage not in stages)
    return reasons
