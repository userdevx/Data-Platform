"""The one command the Builder sandbox runs for a stage: a workspace Python
script. Kept here so the runtime that runs it and the verification that
checks it agree on exactly the same command."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

GUEST_WORKSPACE = PurePosixPath("/workspace")
INTERPRETER = "python3"
INTERPRETERS = frozenset({"python", "python3"})


class ScriptPathError(ValueError):
    pass


def check_script(script: Any) -> PurePosixPath:
    """A relative path to a .py file inside the workspace; anything else is refused."""
    if not isinstance(script, str):
        raise ScriptPathError("Invalid Python script path.")
    path = PurePosixPath(script)
    if path.is_absolute() or not script.endswith(".py") or script.startswith("-") or ".." in path.parts:
        raise ScriptPathError("Invalid Python script path.")
    return path


def guest_argv(script: Any) -> list[str]:
    """The exact argv that runs a workspace script inside the sandbox."""
    return [INTERPRETER, str(GUEST_WORKSPACE / check_script(script))]
