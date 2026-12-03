"""Bind acceptance evidence to the runtime's own record of each run.

ApplicationEngineeringRuntime writes every stage result to the Data Engine
as soon as the run ends. A verified file_verification record counts only
when every case run it reports has exactly one such stage record, written
before the verification record, for that case, holding the same result.
Evidence that reports runs the runtime never recorded is not evidence."""

from __future__ import annotations

from typing import Any

from engine.application_engineering.file_verification import OUTCOME_VERIFIED
from engine.application_engineering.runtime import stage_record_identity

STEP_FIELDS = ("stage", "argv", "exit_code", "stdout", "stderr", "success", "execution_id",
               "runtime_kind", "isolation_class", "timed_out", "image_id")
Runs = dict[str, list[dict[str, Any]]]


def _is_stage_record(record: dict[str, Any]) -> bool:
    value = record.get("value")
    if not isinstance(value, dict) or not isinstance(value.get("execution_id"), str):
        return False
    try:
        identity = stage_record_identity(value.get("stage"))
    except (KeyError, TypeError):
        return False
    return all(record.get(name) == expected for name, expected in identity.items())


def index_runs(records: list[dict[str, Any]]) -> Runs:
    """The runtime's stage records, by execution id."""
    runs: Runs = {}
    for record in records:
        if _is_stage_record(record):
            runs.setdefault(record["value"]["execution_id"], []).append(record)
    return runs


def _case_recorded(case: Any, evidence_id: int, runs: Runs) -> bool:
    if not isinstance(case, dict) or not isinstance(case.get("step"), dict):
        return False
    step = case["step"]
    found = [r for r in runs.get(step.get("execution_id"), []) if type(r.get("id")) is int and r["id"] < evidence_id]
    if len(found) != 1:
        return False
    recorded = found[0]["value"]
    return recorded.get("requirement_id") == case.get("case_id") and all(
        recorded.get(name) == step.get(name) for name in STEP_FIELDS)


def run_reasons(evidence: dict[str, Any], evidence_id: Any, runs: Runs) -> list[str]:
    """Reasons a verified record's runs are not the runtime's own recorded runs.
    A rejection never advances the plan, so it needs no such backing."""
    if evidence.get("outcome") != OUTCOME_VERIFIED:
        return []
    verification = evidence.get("verification")
    cases = verification.get("cases") if isinstance(verification, dict) else None
    if type(evidence_id) is not int or not isinstance(cases, list) or not cases:
        return ["runs_not_recorded"]
    return [f"case_{case.get('case_id') if isinstance(case, dict) else index}_run_not_recorded"
            for index, case in enumerate(cases) if not _case_recorded(case, evidence_id, runs)]
