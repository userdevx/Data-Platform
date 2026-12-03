"""Read the summary Python's unittest runner prints at the end of a run.

    Ran 2 tests in 0.001s

    OK (skipped=1)

Only the last summary in the output counts. Returns None when the output
has no summary, which means no unittest run finished."""

from __future__ import annotations

import re
from typing import Any, Optional

_RAN = re.compile(r"^Ran (\d+) tests? in \d+(?:\.\d+)?s$", re.MULTILINE)
_RESULT = re.compile(r"^(OK|FAILED|NO TESTS RAN)(?: \(([^)]*)\))?$", re.MULTILINE)
_COUNTS = ("failures", "errors", "skipped", "expected_failures", "unexpected_successes")


def parse(output: Any) -> Optional[dict[str, Any]]:
    if not isinstance(output, str):
        return None
    ran = list(_RAN.finditer(output))
    if not ran:
        return None
    last = ran[-1]
    result = _RESULT.search(output, last.end())
    if result is None:
        return None
    counts = dict.fromkeys(_COUNTS, 0)
    for item in filter(None, (result.group(2) or "").split(",")):
        name, _, number = item.strip().partition("=")
        if name.strip().replace(" ", "_") in counts and number.strip().isdigit():
            counts[name.strip().replace(" ", "_")] = int(number)
    run = int(last.group(1))
    return {"runner": "unittest", "status": result.group(1), "tests_run": run,
            "tests_executed": run - counts["skipped"], **counts}
