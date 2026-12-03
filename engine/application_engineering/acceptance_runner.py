"""DataWorc acceptance runner: runs inside the Builder sandbox only.

It reads one case input (module, function, arguments), calls the function
and prints one result line. It is never given the expected value: DataWorc
judges the printed result outside the sandbox, so code under test gains
nothing by printing a fake test summary or exiting early. DataWorc also
imports this module on the host, only for the names below, so the runner
and the judge share one definition of the protocol."""

import sys

if __name__ == "__main__":
    # Run as the runner, its own folder is the workspace under test. That folder
    # comes off the import path before anything else is imported, so no workspace
    # file can stand in for a module the runner itself uses; it is added back
    # only to import the module under test, which must then come from it.
    sys.path[:] = [entry for entry in sys.path if entry not in (__file__.rpartition("/")[0], "")]

import importlib  # noqa: E402
import json  # noqa: E402
from pathlib import Path  # noqa: E402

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
