"""Configuration-driven coding-agent dispatcher for DataWorc.

Reads provider, model, container, and execution parameters strictly from
active platform configuration and validates agent execution output against
the generated audit evidence. Compilation, testing, and sandbox safety
verification remain the sole responsibility of Application Engineering.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional
from uuid import uuid4



def _register_execution_container(
    *,
    build_id: str,
    execution_id: str,
    container_name: str,
    workspace: Path,
    model_name: str,
) -> None:
    """Append supervisor-owned container identity to the active build registry."""
    reg_raw = os.environ.get("DATAWORC_EXECUTION_REGISTRY", "").strip()
    if not reg_raw:
        # Standalone non-Rust invocations do not supply an external registry path
        return
    reg_path = Path(reg_raw)
    # Refuse symlink paths to prevent arbitrary file overwrite
    if reg_path.is_symlink() or not reg_path.parent.is_dir():
        raise ValueError("Invalid supervisor execution registry path.")
    entry = json.dumps(
        {
            "build_id": build_id,
            "execution_id": execution_id,
            "container_name": container_name,
            "workspace": str(workspace),
            "model": model_name,
        },
        separators=(",", ":"),
    ) + "\n"
    # Open with O_NOFOLLOW and 0600 permissions, then fsync so Rust sees the entry immediately
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(reg_path), flags, 0o600)
    try:
        os.write(fd, entry.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_container_removed(
    container_name: str,
    *,
    expected_build_id: str = "",
    expected_execution_id: str = "",
    deadline_seconds: float = 20.0,
) -> bool:
    """Force-remove a verified owned container and confirm its absence within deadline."""
    if not container_name or shutil.which("podman") is None:
        return False
    deadline = time.monotonic() + deadline_seconds

    def _remaining() -> float:
        # Calculate remaining seconds so every subprocess obeys the shared deadline
        return max(0.1, deadline - time.monotonic())

    try:
        # Step 1: Check whether the container already exited and auto-removed
        probe = subprocess.run(
            ["podman", "container", "exists", container_name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_remaining(),
            check=False,
        )
        if probe.returncode == 1:
            return True
        if probe.returncode != 0:
            return False

        # Step 2: Inspect live Podman labels before forcing removal
        if expected_build_id and expected_execution_id:
            insp = subprocess.run(
                [
                    "podman",
                    "inspect",
                    "--format",
                    '{{index .Config.Labels "dataworc.build_id"}}|{{index .Config.Labels "dataworc.execution_id"}}',
                    container_name,
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_remaining(),
                check=False,
            )
            if insp.returncode != 0 or insp.stdout.strip() != f"{expected_build_id}|{expected_execution_id}":
                return False

        # Step 3: Force-remove the verified container and confirm its absence
        subprocess.run(
            ["podman", "rm", "--force", container_name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_remaining(),
            check=False,
        )
        verify = subprocess.run(
            ["podman", "container", "exists", container_name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_remaining(),
            check=False,
        )
        return verify.returncode == 1
    except Exception:
        return False


def reconcile_agent_audit(
    audit: dict,
    process_exit_code: int,
    *,
    expected_execution_id: Optional[str] = None,
    expected_container_name: Optional[str] = None,
    expected_model: Optional[str] = None,
) -> dict:
    """Fail closed when adapter process and audit evidence disagree."""
    if not isinstance(audit, dict):
        raise ValueError("Coding-agent audit must be an object.")

    result = dict(audit)
    result["adapter_process_exit_code"] = process_exit_code

    audit_exit_code = result.get("exit_code")
    audit_success = result.get("agent_execution_success")

    checks = {
        "process_exit_zero": (
            type(process_exit_code) is int
            and process_exit_code == 0
        ),
        "audit_exit_zero": (
            type(audit_exit_code) is int
            and audit_exit_code == 0
        ),
        "audit_success": audit_success is True,
        "not_timed_out": result.get("timed_out") is False,
        "config_integrity": result.get("config_integrity") is True,
        "no_unexpected_changes": (
            isinstance(result.get("unexpected_changes"), list)
            and not result["unexpected_changes"]
        ),
        "has_authorized_edits": (
            isinstance(result.get("edited_target_files"), list)
            and bool(result["edited_target_files"])
        ),
        # Adapters older than read-only context support do not report it;
        # when reported it must be exactly True.
        "read_files_unchanged": result.get("read_files_unchanged", True) is True,
        "execution_id_matches": (
            expected_execution_id is None
            or result.get("execution_id") == expected_execution_id
        ),
        "container_name_matches": (
            expected_container_name is None
            or result.get("container_name") == expected_container_name
        ),
        "model_matches": (
            expected_model is None
            or result.get("model") == expected_model
        ),
    }

    result["execution_integrity_checks"] = checks
    result["agent_execution_success"] = all(checks.values())

    if not result["agent_execution_success"]:
        failed = [
            name
            for name, passed in checks.items()
            if not passed
        ]
        result["error"] = (
            "Coding-agent execution integrity failed: "
            + ", ".join(failed)
        )

    return result


def dispatch_coding_agent(
    *,
    project_root: Path,
    workspace: Path,
    request: str,
    target_files: list[str],
    repair_feedback: Optional[str] = None,
    read_files: Optional[list[str]] = None,
    directive: Optional[str] = None,
) -> Optional[dict]:
    """Resolves active configuration and executes the configured coding agent adapter.

    ``read_files`` are given to Aider as read-only context. ``directive``
    replaces the whole-application instruction; dispatch_file_task() uses it
    to give Aider one file-specific task."""
    # 1. Inspect Intelligence Ability Gate
    intel_config_path = project_root / "config/intelligence/active.json"
    if not intel_config_path.is_file():
        return None

    try:
        intel_config = json.loads(intel_config_path.read_text(encoding="utf-8"))
    except Exception:
        return None

    enabled_abilities = intel_config.get("abilities", {}).get("enabled", [])
    if "application_generation" not in enabled_abilities:
        return None

    provider = intel_config.get("provider", {})
    if not provider.get("enabled"):
        return None

    model_name = provider.get("model")
    if not model_name:
        return None

    # 2. Inspect Coding Agent Execution Profile
    profile_path = project_root / "config/application_generation/coding_agent.json"
    if not profile_path.is_file():
        return None

    try:
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
    except Exception:
        return None

    if not profile.get("enabled", False):
        return None

    container_image = profile.get("container_image")
    ollama_base = os.environ.get("OLLAMA_API_BASE") or profile.get("endpoint", "http://127.0.0.1:11434")
    seconds = str(profile.get("seconds", 300))

    # 3. Locate Adapter Script
    adapter_path = project_root / "engine/application_generation/aider_adapter.py"
    if not adapter_path.is_file():
        return None

    # 4. Prepare Language-Agnostic Directive
    allowed_list = ", ".join(target_files)
    directive = directive if directive is not None else (
        "Implement the complete, immediately runnable application "
        f"strictly inside the authorized target files: {allowed_list}.\n"
        "Engineering requirements:\n"
        "- Implement all requested functionality, not merely the "
        "initial scaffold or visual layout.\n"
        "- Include executable application behavior, input handling, "
        "state changes, and rendering where required.\n"
        "- Do not leave unfinished functions, placeholders, "
        "or unimplemented controls.\n"
        "- Keep the application self-contained in the authorized "
        "files using client-side state when no backend file is listed; "
        "do not add backend servers, package manifests, or setup guides.\n"
        "- Never create new files or emit markdown headings above code blocks; "
        f"label each code block only with its exact target path ({allowed_list}).\n"
        "- Ensure all DOM queries target existing elements and guard every query before "
        "calling addEventListener or mutating nodes across dynamically rendered views.\n"
        "- Ensure core application functionality works self-contained without requiring "
        "external network services to respond.\n"
        f"Requirements: {request.strip()}\n"
    )

    if repair_feedback and repair_feedback.strip():
        directive += (
            "\nVerification failure feedback from the previous attempt "
            "(fix this defect completely while preserving all requirements):\n"
            f"{repair_feedback.strip()}\n"
        )

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as req_file:
        req_file.write(directive)
        req_path = Path(req_file.name)

    # Assign unique execution and container identities for this specific dispatch
    build_id = os.environ.get("DATAWORC_BUILD_ID", "").strip() or f"local-{uuid4().hex[:12]}"
    execution_id = uuid4().hex
    container_name = f"dataworc-aider-{execution_id[:12]}"
    audit_dir = Path(tempfile.mkdtemp(prefix="dataworc-agent-audit-"))

    try:
        # Register container ownership BEFORE spawning Podman so Rust can reap on hard kill
        _register_execution_container(
            build_id=build_id,
            execution_id=execution_id,
            container_name=container_name,
            workspace=workspace.resolve(),
            model_name=model_name,
        )
        cmd = [
            str(project_root / "venv/bin/python"),
            str(adapter_path),
            "--workspace-root", str(workspace.parent.resolve()),
            "--workspace", str(workspace.resolve()),
            "--request-file", str(req_path),
            "--model", model_name,
            "--ollama-base", ollama_base,
            "--image", container_image,
            "--audit", str(audit_dir),
            "--seconds", seconds,
            "--container-name", container_name,
            "--execution-id", execution_id,
            "--build-id", build_id,
        ]
        for file_name in target_files:
            cmd.extend(["--file", file_name])
        for file_name in read_files or []:
            cmd.extend(["--read", file_name])

        # Keep adapter inside the Builder process group (no start_new_session)
        proc = subprocess.Popen(
            cmd,
            cwd=project_root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        timed_out_by_dispatcher = False
        try:
            stdout_text, stderr_text = proc.communicate(timeout=int(seconds) + 30)
        except subprocess.TimeoutExpired:
            # Escalate SIGTERM -> grace wait -> SIGKILL when adapter exceeds its budget
            timed_out_by_dispatcher = True
            try:
                proc.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                stdout_text, stderr_text = proc.communicate(timeout=25)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout_text, stderr_text = proc.communicate()
        except BaseException:
            # On unexpected cancellation/interrupt, signal adapter and force-clean container
            try:
                proc.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                pass
            _ensure_container_removed(
                container_name,
                expected_build_id=build_id,
                expected_execution_id=execution_id,
            )
            proc.kill()
            proc.wait()
            raise

        # Independently verify and enforce removal of the owned container
        container_removed = _ensure_container_removed(
            container_name,
            expected_build_id=build_id,
            expected_execution_id=execution_id,
        )
        result_path = audit_dir / "aider-result.json"

        # Validate audit evidence produced by adapter regardless of exit code
        if result_path.is_file():
            try:
                result_data = json.loads(
                    result_path.read_text(encoding="utf-8")
                )
                result_data["container_removed"] = container_removed
                if timed_out_by_dispatcher:
                    result_data["timed_out"] = True
                # Authenticate audit identity against supervisor-assigned values
                result_data = reconcile_agent_audit(
                    result_data,
                    proc.returncode if proc.returncode is not None else 124,
                    expected_execution_id=execution_id,
                    expected_container_name=container_name,
                    expected_model=model_name,
                )
                if not container_removed:
                    result_data["agent_execution_success"] = False
                    result_data["error"] = "Temporary execution container survived cleanup"
                result_data["audit_dir"] = str(audit_dir)
                return result_data
            except Exception:
                pass

        # If execution fails before writing valid audit evidence
        if proc.returncode != 0:
            return {
                "build_id": build_id,
                "execution_id": execution_id,
                "container_name": container_name,
                "container_removed": container_removed,
                "model": model_name,
                "exit_code": proc.returncode if proc.returncode is not None else 124,
                "timed_out": timed_out_by_dispatcher,
                "agent_execution_success": False,
                "stdout": stdout_text or "",
                "stderr": stderr_text or "",
                "audit_dir": str(audit_dir),
            }

        return {
            "build_id": build_id,
            "execution_id": execution_id,
            "container_name": container_name,
            "container_removed": container_removed,
            "model": model_name,
            "exit_code": 1,
            "agent_execution_success": False,
            "error": "Missing or unparseable aider-result.json audit evidence",
            "stdout": stdout_text or "",
            "stderr": stderr_text or "",
            "audit_dir": str(audit_dir),
        }

    except Exception as exc:
        container_removed = _ensure_container_removed(
            container_name,
            expected_build_id=build_id,
            expected_execution_id=execution_id,
        )
        return {
            "build_id": build_id,
            "execution_id": execution_id,
            "container_name": container_name,
            "container_removed": container_removed,
            "model": model_name,
            "exit_code": 1,
            "agent_execution_success": False,
            "error": str(exc),
            "audit_dir": str(audit_dir),
        }
    finally:
        if req_path.is_file():
            req_path.unlink(missing_ok=True)


FILE_TASK_CONFIG = Path("config/application_generation/file_task.json")


class FileTaskError(ValueError):
    pass


def build_file_task_directive(
    project_root: Path,
    *,
    file: str,
    task: str,
    read_files: list[str],
) -> str:
    """Render the one-file task instruction from configuration."""
    path = Path(project_root) / FILE_TASK_CONFIG
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FileTaskError(f"File task configuration unavailable: {path}") from exc
    if not isinstance(document, dict):
        raise FileTaskError("Invalid file task configuration.")
    lines = document.get("instructions")
    if (
        document.get("schema_version") != 1
        or not isinstance(lines, list)
        or not lines
        or not all(isinstance(line, str) for line in lines)
    ):
        raise FileTaskError("Invalid file task configuration.")
    context = ", ".join(read_files) if read_files else document.get("no_read_files_text", "none")
    return (
        "\n".join(lines)
        .replace("{file}", file)
        .replace("{read_files}", context)
        .replace("{task}", task.strip())
        + "\n"
    )


def dispatch_file_task(
    project_root: Path,
    workspace: Path,
    *,
    file: str,
    task: str,
    read_files: Optional[list[str]] = None,
    repair_feedback: Optional[str] = None,
) -> Optional[dict]:
    """Give Aider exactly one editable file and one task.

    Uses the same dispatcher and adapter as every other coding execution.
    The result additionally carries the file task it was given."""
    if not isinstance(file, str) or not file.strip():
        raise FileTaskError("Exactly one editable file is required.")
    if not isinstance(task, str) or not task.strip():
        raise FileTaskError("A file task is required.")
    context = list(read_files or [])
    if file in context:
        raise FileTaskError("The editable file cannot also be read-only context.")
    if len(set(context)) != len(context):
        raise FileTaskError("Read-only context lists a file twice.")
    directive = build_file_task_directive(
        project_root, file=file, task=task, read_files=context
    )
    result = dispatch_coding_agent(
        project_root=project_root,
        workspace=workspace,
        request=task,
        target_files=[file],
        repair_feedback=repair_feedback,
        read_files=context,
        directive=directive,
    )
    if result is not None:
        result["file_task"] = {
            "file": file,
            "read_files": context,
            "task": task.strip(),
            "directive": directive,
            "repair_feedback": repair_feedback,
        }
    return result
