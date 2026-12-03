"""Acceptance cases held in the file plan: what the file's function must
return for given arguments. Only the call (module, function, arguments)
ever enters the sandbox; the expected value stays with DataWorc."""

from __future__ import annotations

import json
import keyword
import sys
from pathlib import PurePosixPath
from typing import Any

from engine.application_engineering.acceptance_runner import RUNNER_NAME

# Top-level names a planned file may not take: a standard library module, or
# the runner itself, would make the import of the file under test ambiguous.
RESERVED_MODULES = frozenset(sys.stdlib_module_names) | {PurePosixPath(RUNNER_NAME).stem}


class AcceptanceCaseError(ValueError):
    pass


CASE_FIELDS = ("case_id", "function", "args", "kwargs", "expected")


def canonical(value: Any) -> str:
    """One text for one JSON value: 1, 1.0 and true stay different."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _identifier(name: Any) -> bool:
    return isinstance(name, str) and name.isidentifier() and not keyword.iskeyword(name)


def module_of(file: str) -> str:
    """The import name of a workspace Python file: app/calc.py -> app.calc."""
    path = PurePosixPath(file)
    parts = list(path.with_suffix("").parts)
    if path.suffix != ".py" or not parts or not all(_identifier(p) for p in parts):
        raise AcceptanceCaseError(f"Acceptance cases need an importable Python file, not {file!r}.")
    if parts[0] in RESERVED_MODULES:
        raise AcceptanceCaseError(f"{file!r} would be shadowed by, or shadow, the module {parts[0]!r}.")
    return ".".join(parts)


def _case(index: int, case: Any) -> dict[str, Any]:
    if not isinstance(case, dict) or set(case) - set(CASE_FIELDS) or not {"case_id", "function", "expected"} <= set(case):
        raise AcceptanceCaseError(f"Case {index} must have case_id, function, expected and optional args, kwargs.")
    clean = {"case_id": case["case_id"], "function": case["function"],
             "args": case.get("args", []), "kwargs": case.get("kwargs", {}), "expected": case["expected"]}
    if not isinstance(clean["case_id"], str) or not clean["case_id"].strip() or clean["case_id"] != clean["case_id"].strip():
        raise AcceptanceCaseError(f"Case {index} needs a case_id.")
    if not _identifier(clean["function"]):
        raise AcceptanceCaseError(f"Case {clean['case_id']}: function must be a Python name.")
    if not isinstance(clean["args"], list) or not isinstance(clean["kwargs"], dict) \
            or not all(_identifier(k) for k in clean["kwargs"]):
        raise AcceptanceCaseError(f"Case {clean['case_id']}: args must be a list and kwargs an object of names.")
    try:
        return json.loads(canonical(clean))
    except (TypeError, ValueError) as exc:
        raise AcceptanceCaseError(f"Case {clean['case_id']}: values must be plain JSON.") from exc


def validate_cases(file: str, cases: Any) -> list[dict[str, Any]]:
    module_of(file)
    if not isinstance(cases, list) or not cases:
        raise AcceptanceCaseError("A task needs at least one acceptance case.")
    clean = [_case(index, case) for index, case in enumerate(cases)]
    ids = [case["case_id"] for case in clean]
    if len(set(ids)) != len(ids):
        raise AcceptanceCaseError("Acceptance case ids must be unique.")
    return clean


def case_input(file: str, case: dict[str, Any]) -> bytes:
    """The only part of a case the sandbox sees: the call, never the expected value."""
    call = {"module": module_of(file), "function": case["function"], "args": case["args"], "kwargs": case["kwargs"]}
    return canonical(call).encode("utf-8")
