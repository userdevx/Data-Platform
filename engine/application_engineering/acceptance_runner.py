"""DataWorc acceptance runner: runs inside the Builder sandbox only.

It reads one case input (module, function, arguments), calls the function
and prints one result line. It is never given the expected value: DataWorc
judges the printed result outside the sandbox, so code under test gains
nothing by printing a fake test summary or exiting early. DataWorc also
imports this module on the host, only for the names below, so the runner
and the judge share one definition of the protocol."""

import importlib
import json
import sys
from pathlib import Path

RUNNER_NAME = "dataworc_acceptance_runner.py"
CASE_INPUT = "dataworc_acceptance_case.json"
MARKER = "DATAWORC_ACCEPTANCE_RESULT"
OUTSIDE_WORKSPACE = "ModuleOutsideWorkspace"


def _inside(module: object, here: Path) -> bool:
    """True only for a module loaded from a file in this workspace, never a
    same-named package found elsewhere on the interpreter's path."""
    location = getattr(module, "__file__", None)
    return bool(location) and Path(location).resolve().is_relative_to(here)


def run(here: Path) -> str:
    case = json.loads((here / CASE_INPUT).read_text(encoding="utf-8"))
    try:
        module = importlib.import_module(case["module"])
        if not _inside(module, here):
            return json.dumps({"ok": False, "error": OUTSIDE_WORKSPACE}, sort_keys=True)
        value = getattr(module, case["function"])(*case["args"], **case["kwargs"])
        return json.dumps({"ok": True, "value": value}, sort_keys=True, allow_nan=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": type(exc).__name__}, sort_keys=True)


def main() -> None:
    here = Path(__file__).resolve().parent
    sys.path.insert(0, str(here))
    line = run(here)
    sys.stdout.write(f"{MARKER} {line}\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
