"""What verification evidence must show before a file may count as verified.

Verification is the file's acceptance cases, each run once in the Builder
sandbox by DataWorc's acceptance runner on a private copy of the files,
and judged here, outside the sandbox, against expected values that never
entered it. A process that exits 0, or prints a test summary, proves
nothing: only the runner's result for each case, equal to the expected
value, does. The file hash every case ran on must be the hash the change
audit recorded, and the runner must be DataWorc's pinned runner. Anything
else is a reason to reject; an empty list of reasons is the only way to
"verified"."""

from __future__ import annotations

from typing import Any, Optional

from engine.application_engineering.acceptance_judge import case_reasons
from engine.application_engineering.file_verification_settings import FileVerificationSettings

METHOD = "acceptance_cases"


def verification_reasons(
    verification: Any,
    after_sha256: Optional[str],
    settings: FileVerificationSettings,
) -> list[str]:
    """Every reason the evidence does not prove the file; empty only for proof."""
    if not isinstance(verification, dict):
        return ["verification_invalid"]
    reasons = []
    if verification.get("method") != METHOD:
        reasons.append("verification_method_unknown")
    if verification.get("runner_sha256") != settings.runner_sha256:
        reasons.append("runner_not_pinned")
    if after_sha256 is None or verification.get("verified_sha256") != after_sha256:
        reasons.append("verification_hash_mismatch")
    file, cases = verification.get("file"), verification.get("cases")
    if not isinstance(file, str) or not isinstance(cases, list) or not cases:
        return reasons + ["verification_has_no_cases"]
    ids = [case.get("case_id") if isinstance(case, dict) else None for case in cases]
    if len(set(map(str, ids))) != len(ids):
        reasons.append("case_ids_not_unique")
    for case_id, case in zip(ids, cases):
        reasons.extend(f"case_{case_id}_{reason}" for reason in case_reasons(file, case, after_sha256, settings))
    return reasons
