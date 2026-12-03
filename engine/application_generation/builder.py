from __future__ import annotations

import argparse
import json
import hashlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from engine.application_engineering.execution_policy import (
    BuilderExecutionPolicy,
    make_builder_manager,
)
from engine.application_engineering.models import ValidationStep
from engine.application_engineering.runtime import (
    ApplicationEngineeringRuntime,
)
from engine.application_generation.build_events import emit_event
from engine.application_generation.request_router import (
    ApplicationRequestRouter,
    MultipleRoutesMatchedError,
    RequirementsNotIdentifiedError,
)
from engine.application_generation.template_catalog import (
    ApplicationTemplateCatalog,
    TemplateCatalogError,
)
from engine.application_generation.workspace import (
    ApplicationWorkspaceManager,
)
from engine.data_engine.record_writer import DataEngineRecordWriter
from engine.query import QueryService
from engine.storage.json_backend import LocalJsonStorageBackend


class ApplicationBuildError(RuntimeError):
    pass


@dataclass(frozen=True)
class BuildContext:
    project_root: Path

    @property
    def templates(self) -> Path:
        return (
            self.project_root
            / "engine/application_generation/templates"
        )

    @property
    def routes(self) -> Path:
        return (
            self.project_root
            / "config/application_generation/routes.json"
        )


def encode_value(value: str, mode: str) -> str:
    if mode == "html":
        return (
            value.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )
    if mode == "python-string":
        return json.dumps(value, ensure_ascii=False)
    if mode == "literal":
        return value
    raise ApplicationBuildError("Unsupported render mode.")


def render_content(
    content: str,
    *,
    project_name: str,
    request: str,
    mode: str,
) -> str:
    has_name = "__APP_NAME__" in content
    has_request = "__REQUEST__" in content

    if not has_name and not has_request and mode == "literal":
        return content

    if not has_name or not has_request:
        raise ApplicationBuildError(
            "Registered template is missing required placeholders."
        )

    return (
        content.replace(
            "__APP_NAME__",
            encode_value(project_name, mode),
        ).replace(
            "__REQUEST__",
            encode_value(request, mode),
        )
    )


def project_name_from_request(request: str) -> str:
    words = request.split()[:6]
    name = "-".join(words).lower()
    name = re.sub(r"[^a-z0-9]+", "-", name).strip("-")
    return name[:48].strip("-") or "application"


def validation_source(
    files: list[str],
    language: str,
) -> str:
    if language == "python":
        targets = [
            filename
            for filename in files
            if filename.endswith(".py")
        ]

        if not targets:
            raise ApplicationBuildError(
                "Python template has no Python source."
            )

        return (
            "from pathlib import Path\n"
            f"FILES = {targets!r}\n"
            "for name in FILES:\n"
            "    source = Path(name).read_bytes()\n"
            "    compile(source, name, 'exec')\n"
            "    print('PYTHON_COMPILE_PASS:', name)\n"
        )

    if language == "html":
        if "index.html" not in files:
            raise ApplicationBuildError(
                "HTML application requires index.html."
            )

        allowed = sorted(files)

        if len(allowed) != len(set(allowed)):
            raise ApplicationBuildError(
                "Duplicate generated target files."
            )

        if any(
            name.startswith("/")
            or "\\\\" in name
            or any(part in ("", ".", "..") for part in name.split("/"))
            for name in allowed
        ):
            raise ApplicationBuildError(
                "Unsafe generated target path."
            )

        validator = r"""
import re
from html.parser import HTMLParser
from pathlib import Path

FILES = __DECLARED_FILES__
ROOT = Path.cwd()

class Validator(HTMLParser):
    def __init__(self):
        super().__init__()
        self.interactive = False
        self.script_parts = []
        self.script_paths = []
        self.css_paths = []
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)

        if tag in ("button", "input", "select", "canvas", "textarea"):
            self.interactive = True

        if tag == "script":
            src = attributes.get("src")
            if src:
                self.script_paths.append(src)
            else:
                self.in_script = True

        if tag == "link" and attributes.get("rel", "").lower() == "stylesheet":
            href = attributes.get("href")
            if href:
                self.css_paths.append(href)

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            self.script_parts.append(data)


def declared_asset(reference, expected_suffix):
    if (
        not reference
        or reference.startswith("/")
        or "://" in reference
        or "?" in reference
        or "#" in reference
        or "\\\\" in reference
        or any(
            part in ("", ".", "..")
            for part in reference.split("/")
        )
    ):
        raise SystemExit(
            f"Unsafe or nonlocal asset reference: {reference}"
        )

    if not reference.endswith(expected_suffix):
        raise SystemExit(
            f"Unexpected asset type: {reference}"
        )

    if reference not in FILES:
        raise SystemExit(
            f"Asset absent from manifest: {reference}"
        )

    target = ROOT / reference

    if target.is_symlink() or not target.is_file():
        raise SystemExit(
            f"Missing or symlinked asset: {reference}"
        )

    return target.read_text(encoding="utf-8")


html = declared_asset("index.html", ".html")

if "<html" not in html.lower():
    raise SystemExit("Missing HTML root")

parser = Validator()
parser.feed(html)
parser.close()

if not parser.interactive:
    raise SystemExit(
        "index.html: Missing interactive UI elements (button, input, canvas)"
    )

script = "\\n".join(parser.script_parts)

for reference in parser.script_paths:
    script += "\\n" + declared_asset(reference, ".js")

for reference in parser.css_paths:
    declared_asset(reference, ".css")

if len(script.strip()) < 200:
    raise SystemExit(
        "index.html: Script payload insufficient for functional application logic "
        f"({len(script.strip())} chars)"
    )

if not re.search(
    r"addEventListener|onclick|function|=>",
    script,
):
    raise SystemExit(
        "index.html: No interactive event handlers identified"
    )

for name in FILES:
    target = ROOT / name
    if target.is_symlink() or not target.is_file():
        raise SystemExit(f"Missing declared target: {name}")

print("HTML_BEHAVIORAL_VALIDATION_PASS: index.html")
"""
        return validator.replace(
            "__DECLARED_FILES__",
            repr(allowed),
        )

    raise ApplicationBuildError(
        "No verified validator for template language."
    )


class ApplicationBuilderService:
    def __init__(self, project_root: Path):
        self.context = BuildContext(
            Path(project_root).resolve(strict=True)
        )
        self.catalog = ApplicationTemplateCatalog(
            self.context.templates
        )
        self.router = ApplicationRequestRouter(
            catalog=self.catalog,
            routes_path=self.context.routes,
        )
        self.workspaces = ApplicationWorkspaceManager(
            self.context.project_root
        )

    def route_request(self, request: str):
        """Deterministic routing first. When it cannot decide, the
        registered local model analyses the requirements and DataWorc
        validates its answer (requirement_analysis.py). Returns the
        decision and the analysis summary, or None without analysis."""
        try:
            return self.router.route(request), None
        except (
            RequirementsNotIdentifiedError,
            MultipleRoutesMatchedError,
        ) as unresolved:
            from engine.application_generation.requirement_analysis import (
                RequirementAnalyzer,
            )

            analyzer = RequirementAnalyzer.from_project(
                self.context.project_root
            )

            if analyzer is None:
                raise

            emit_event(
                "requirement_analysis_started",
                message=(
                    "Deterministic routing could not decide; "
                    "the local model is analysing the requirements."
                ),
            )
            decision, analysis = analyzer.analyze(
                request,
                router=self.router,
                unresolved=unresolved,
            )
            emit_event(
                "requirement_analysis_completed",
                message=(
                    f"{analysis['model']} selected "
                    f"{analysis['template_id']}: {analysis['reason']}"
                ),
                success=True,
            )
            return decision, analysis

    def build(self, request: str) -> dict:
        emit_event(
            "routing_started",
            request_sha256=hashlib.sha256(
                request.encode("utf-8")
            ).hexdigest(),
        )
        decision, analysis = self.route_request(request)

        architecture = decision.architecture

        if (
            architecture is None
            or not architecture.standalone_candidate
            or architecture.missing_capabilities
            or architecture.selected_template_ids
            != (decision.template_id,)
        ):
            raise ApplicationBuildError(
                "Routing decision lacks complete standalone "
                "template capability coverage."
            )

        # execution_verified remains False until the actual
        # application runtime verification succeeds.
        emit_event(
            "route_selected",
            template_id=decision.template_id,
            strategy=decision.strategy,
        )
        definition = self.catalog.get(decision.template_id)

        if not definition.files:
            raise ApplicationBuildError(
                "Application template has no declared files."
            )

        if (
            definition.language == "html"
            and "index.html" not in {
                entry.destination for entry in definition.files
            }
        ):
            raise ApplicationBuildError(
                "HTML application requires a declared index.html entry."
            )

        application_id = "app-" + uuid4().hex
        name = project_name_from_request(request)

        # Render all content before creating a workspace.
        rendered = {}
        source_files = self.catalog.read_files(
            decision.template_id
        )

        for entry in definition.files:
            rendered[entry.destination] = render_content(
                source_files[entry.destination],
                project_name=name,
                request=request.strip(),
                mode=entry.render_mode,
            )

        validator = validation_source(
            list(rendered),
            definition.language,
        )

        workspace = self.workspaces.create(
            application_id
        ).path
        emit_event(
            "project_created",
            application_id=application_id,
        )

        try:
            for relative, content in rendered.items():
                destination = workspace / relative
                destination.parent.mkdir(
                    parents=True,
                    exist_ok=True,
                )

                # Refuse replacement of any existing path.
                with destination.open(
                    "x",
                    encoding="utf-8",
                ) as stream:
                    stream.write(content)

                emit_event(
                    "file_written",
                    application_id=application_id,
                    path=relative,
                    bytes=len(content.encode("utf-8")),
                    sha256=hashlib.sha256(
                        content.encode("utf-8")
                    ).hexdigest(),
                )

            validator_path = (
                workspace / "_dataworc_validate.py"
            )
            with validator_path.open(
                "x",
                encoding="utf-8",
            ) as stream:
                stream.write(validator)

            provenance = {
                "application_id": application_id,
                "requirement_id": application_id,
                "request": request.strip(),
                "template_id": decision.template_id,
                "routing_strategy": decision.strategy,
                "candidate_templates": list(
                    decision.candidates
                ),
                "matched_signals": list(
                    decision.matched_signals
                ),
                "files": sorted(rendered),
            }

            if analysis is not None:
                provenance["requirement_analysis"] = {
                    key: analysis[key]
                    for key in (
                        "analysis_id",
                        "model",
                        "required_capabilities",
                        "reason",
                        "evidence_path",
                    )
                }

            with (
                workspace / "generation.json"
            ).open("x", encoding="utf-8") as stream:
                json.dump(provenance, stream, indent=2)
                stream.write("\n")

            # Initialize the Data Engine evidence writer before Stage 3b so all
            # coding-agent dispatches (initial + repair) are durably recorded
            evidence_path = (
                workspace.parent
                / f".{application_id}.evidence.json"
            )

            writer = DataEngineRecordWriter(
                query_service=QueryService(
                    LocalJsonStorageBackend(
                        str(evidence_path)
                    )
                )
            )

            def _persist_coding_agent_record(stage_label: str, attempt_idx: int, res: Optional[dict]) -> dict:
                """Write a normalized coding_agent_result record to the Data Engine."""
                record_val = {
                    "application_id": application_id,
                    "stage": stage_label,
                    "attempt": attempt_idx,
                    "execution_id": res.get("execution_id") if isinstance(res, dict) else None,
                    "container_name": res.get("container_name") if isinstance(res, dict) else None,
                    "container_removed": res.get("container_removed") if isinstance(res, dict) else None,
                    "model": res.get("model") if isinstance(res, dict) else None,
                    "exit_code": res.get("exit_code") if isinstance(res, dict) else None,
                    "timed_out": res.get("timed_out") if isinstance(res, dict) else None,
                    "files_changed": list(res.get("files_changed", [])) if isinstance(res, dict) else [],
                    "edited_target_files": list(res.get("edited_target_files", [])) if isinstance(res, dict) else [],
                    "agent_execution_success": bool(isinstance(res, dict) and res.get("agent_execution_success") is True),
                }
                writer.write(
                    source="application_generation",
                    category="application_generation",
                    data_type="coding_agent_result",
                    value=record_val,
                    unit="record",
                )
                return record_val

            # Stage 3b: Dynamic Agentic Implementation
            from engine.application_generation.agent_dispatcher import dispatch_coding_agent
            emit_event(
                "generation_started",
                application_id=application_id,
                target_files=list(rendered),
            )
            agent_result = dispatch_coding_agent(
                project_root=self.context.project_root,
                workspace=workspace,
                request=request,
                target_files=list(rendered),
            )
            # Store attempt 0 coding-agent evidence for independent readback verification
            coding_agent_records_by_attempt: dict[int, dict] = {
                0: _persist_coding_agent_record("initial_generation", 0, agent_result)
            }
            agent_ok = bool(
                isinstance(agent_result, dict)
                and agent_result.get("agent_execution_success") is True
            )
            emit_event(
                "generation_completed",
                application_id=application_id,
                success=agent_ok,
            )
            if not agent_ok:
                if isinstance(agent_result, dict):
                    reason = (
                        agent_result.get("error")
                        or f"exit_code={agent_result.get('exit_code')}, timed_out={agent_result.get('timed_out')}, config_integrity={agent_result.get('config_integrity')}"
                    )
                else:
                    reason = "Coding agent did not execute or returned no audit evidence."
                raise ApplicationBuildError(
                    f"Coding agent failed to generate functional implementation: {reason}"
                )

            coding_cfg_path = (
                self.context.project_root
                / "config"
                / "application_generation"
                / "coding_agent.json"
            )
            if not coding_cfg_path.is_file():
                raise ApplicationBuildError(
                    "Missing coding agent configuration file."
                )
            try:
                coding_cfg = json.loads(
                    coding_cfg_path.read_text(encoding="utf-8")
                )
            except Exception as exc:
                raise ApplicationBuildError(
                    "Invalid coding agent configuration JSON."
                ) from exc

            raw_repair_limit = coding_cfg.get("max_repair_attempts")
            if (
                type(raw_repair_limit) is not int
                or raw_repair_limit < 0
                or raw_repair_limit > 3
            ):
                raise ApplicationBuildError(
                    "Invalid max_repair_attempts in coding_agent.json; expected integer 0..3."
                )
            max_repair_attempts = raw_repair_limit

            policy = BuilderExecutionPolicy.load(
                self.context.project_root
            )

            stage = (
                "compile"
                if definition.language == "python"
                else "test"
            )
            expected_stage = (
                "compile_result" if stage == "compile" else "test_result"
            )

            def _workspace_source_hashes() -> dict[str, str]:
                hashes: dict[str, str] = {}
                for rel in sorted(rendered):
                    target_file = workspace / rel
                    if not target_file.is_file():
                        raise ApplicationBuildError(
                            f"Missing target file during verification: {rel}"
                        )
                    hashes[rel] = hashlib.sha256(
                        target_file.read_bytes()
                    ).hexdigest()
                return hashes

            verification = None
            functional_verification = None
            acceptance_verification = None
            attempt_summaries: list[dict] = []

            for attempt in range(max_repair_attempts + 1):
                source_hashes = _workspace_source_hashes()

                generation_payload = {
                    **provenance,
                    "attempt": attempt,
                    "source_hashes": source_hashes,
                }
                writer.write(
                    source="application_generation",
                    category="application_generation",
                    data_type="generation_result",
                    value=generation_payload,
                    unit="record",
                )

                engineering = ApplicationEngineeringRuntime(
                    project_root=self.context.project_root,
                    workspace=workspace,
                    application_id=application_id,
                    requirement_id=application_id,
                    writer=writer,
                    execution_policy=policy,
                    sandbox_manager=make_builder_manager(
                        policy.image_id
                    ),
                )

                emit_event(
                    "validation_started",
                    application_id=application_id,
                    stage=stage,
                    attempt=attempt,
                )

                verification = engineering._execute_step(
                    ValidationStep(
                        description=(
                            f"{stage}: generated template validation (attempt {attempt})"
                        ),
                        command="python3 _dataworc_validate.py",
                    )
                )

                functional_verification = None
                acceptance_verification = None
                repair_reason: str | None = None
                failed_stage: str | None = None

                if verification["success"] is not True:
                    failed_stage = f"sandbox_{stage}"
                    detail = (
                        (verification.get("stderr") or "").strip()
                        or (verification.get("stdout") or "").strip()
                        or f"exit_code={verification.get('exit_code')}"
                    )
                    repair_reason = f"Stage {failed_stage} failed: {detail[:1200]}"
                elif definition.language == "html":
                    from engine.application_generation.functional_verifier import (
                        verify_web_application_behavior,
                    )

                    emit_event(
                        "functional_testing_started",
                        application_id=application_id,
                        entry_file=("index.html" if definition.language == "html" else sorted(rendered)[0]),
                        attempt=attempt,
                    )
                    functional_verification = verify_web_application_behavior(
                        workspace=workspace,
                        entry_file=("index.html" if definition.language == "html" else sorted(rendered)[0]),
                    )
                    functional_payload = {
                        "application_id": application_id,
                        "attempt": attempt,
                        "source_hashes": source_hashes,
                        **functional_verification,
                    }
                    writer.write(
                        source="application_engineering",
                        category="application_engineering",
                        data_type="functional_test_result",
                        value=functional_payload,
                        unit="record",
                    )
                    emit_event(
                        "functional_testing_completed",
                        application_id=application_id,
                        attempt=attempt,
                        success=bool(functional_verification.get("success")),
                        execution_id=functional_verification.get("execution_id"),
                        controls_exercised=functional_verification.get("controls_exercised", 0),
                        dom_mutated=bool(functional_verification.get("dom_mutated")),
                    )
                    if functional_verification.get("success") is not True:
                        failed_stage = "functional_testing"
                        detail = str(functional_verification.get("error") or "Unknown browser error")
                        repair_reason = f"Stage {failed_stage} failed: {detail[:1200]}"
                    else:
                        from engine.application_generation.acceptance_verifier import (
                            verify_requirements_acceptance,
                        )

                        emit_event(
                            "requirements_acceptance_started",
                            application_id=application_id,
                            entry_file=("index.html" if definition.language == "html" else sorted(rendered)[0]),
                            attempt=attempt,
                        )
                        acceptance_verification = verify_requirements_acceptance(
                            workspace=workspace,
                            request=request,
                            entry_file=("index.html" if definition.language == "html" else sorted(rendered)[0]),
                        )
                        acceptance_payload = {
                            "application_id": application_id,
                            "attempt": attempt,
                            "source_hashes": source_hashes,
                            **acceptance_verification,
                        }
                        writer.write(
                            source="application_engineering",
                            category="application_engineering",
                            data_type="acceptance_test_result",
                            value=acceptance_payload,
                            unit="record",
                        )
                        emit_event(
                            "requirements_acceptance_completed",
                            application_id=application_id,
                            attempt=attempt,
                            success=bool(acceptance_verification.get("success")),
                            execution_id=acceptance_verification.get("execution_id"),
                            state_progressed=bool(acceptance_verification.get("state_progressed")),
                        )
                        if acceptance_verification.get("success") is not True:
                            failed_stage = "requirements_acceptance"
                            detail = str(acceptance_verification.get("error") or "Requirements not satisfied")
                            repair_reason = f"Stage {failed_stage} failed: {detail[:1200]}"

                attempt_summaries.append(
                    {
                        "attempt": attempt,
                        "source_hashes": source_hashes,
                        "failed_stage": failed_stage,
                        "sandbox_execution_id": verification["execution_id"],
                        "sandbox_success": verification["success"],
                        "sandbox_exit_code": verification["exit_code"],
                        "sandbox_runtime_kind": verification["runtime_kind"],
                        "functional_execution_id": (
                            functional_verification["execution_id"]
                            if functional_verification is not None
                            else None
                        ),
                        "functional_success": (
                            functional_verification["success"]
                            if functional_verification is not None
                            else None
                        ),
                        "functional_dom_mutated": (
                            functional_verification["dom_mutated"]
                            if functional_verification is not None
                            else None
                        ),
                        "acceptance_execution_id": (
                            acceptance_verification["execution_id"]
                            if acceptance_verification is not None
                            else None
                        ),
                        "acceptance_success": (
                            acceptance_verification["success"]
                            if acceptance_verification is not None
                            else None
                        ),
                        "acceptance_state_progressed": (
                            acceptance_verification["state_progressed"]
                            if acceptance_verification is not None
                            else None
                        ),
                    }
                )

                if repair_reason is None:
                    break

                if attempt < max_repair_attempts:
                    emit_event(
                        "repair_started",
                        application_id=application_id,
                        attempt=attempt + 1,
                        failed_stage=failed_stage,
                    )
                    agent_result = dispatch_coding_agent(
                        project_root=self.context.project_root,
                        workspace=workspace,
                        request=request,
                        target_files=list(rendered),
                        repair_feedback=repair_reason,
                    )
                    coding_agent_records_by_attempt[attempt + 1] = _persist_coding_agent_record(
                        "repair", attempt + 1, agent_result
                    )
                    agent_ok = bool(
                        isinstance(agent_result, dict)
                        and agent_result.get("agent_execution_success") is True
                    )
                    emit_event(
                        "repair_completed",
                        application_id=application_id,
                        attempt=attempt + 1,
                        success=agent_ok,
                    )
                    if not agent_ok:
                        if isinstance(agent_result, dict):
                            reason = (
                                agent_result.get("error")
                                or f"exit_code={agent_result.get('exit_code')}, timed_out={agent_result.get('timed_out')}, config_integrity={agent_result.get('config_integrity')}"
                            )
                        else:
                            reason = "Coding agent repair did not execute or returned no audit evidence."
                        raise ApplicationBuildError(
                            f"Coding agent repair failed: {reason}"
                        )
                    continue

                if failed_stage == "functional_testing":
                    raise ApplicationBuildError(
                        "Functional behavioral verification failed: "
                        f"{functional_verification.get('error') or 'Unknown browser error'}"
                    )
                if failed_stage == "requirements_acceptance":
                    raise ApplicationBuildError(
                        "Requirements acceptance verification failed: "
                        f"{acceptance_verification.get('error') or 'Requirements not satisfied'}"
                    )

            # Independent readback of all retained validation attempts, from a freshly opened backend.
            # No successful response is permitted on missing, truncated, or inconsistent evidence.
            from engine.query import QueryService as EvidenceQueryService
            from engine.storage.json_backend import LocalJsonStorageBackend as EvidenceStorageBackend

            persisted = EvidenceQueryService(
                EvidenceStorageBackend(str(evidence_path))
            ).get_all_records()

            expected_total_records = 0
            for summary in attempt_summaries:
                expected_total_records += 3  # coding_agent_result + generation_result + sandbox stage result
                if summary["functional_execution_id"] is not None:
                    expected_total_records += 1
                if summary["acceptance_execution_id"] is not None:
                    expected_total_records += 1

            if len(persisted) != expected_total_records:
                raise ApplicationBuildError(
                    "Expected retained generation and validation evidence records for all attempts."
                )

            for record in persisted:
                if (
                    any(key not in record for key in (
                        "source", "category", "data_type", "value", "unit"
                    ))
                    or "sensor_type" in record
                    or record["unit"] != "record"
                    or not isinstance(record["value"], dict)
                    or record["value"].get("application_id") != application_id
                ):
                    raise ApplicationBuildError("Invalid persisted evidence record.")

            # Group persisted records into per-attempt buckets starting at coding_agent_result
            attempt_buckets: list[list[dict]] = []
            for record in persisted:
                if record.get("data_type") == "coding_agent_result":
                    attempt_buckets.append([record])
                else:
                    if not attempt_buckets:
                        raise ApplicationBuildError("Orphan validation evidence record before coding agent record.")
                    attempt_buckets[-1].append(record)

            if len(attempt_buckets) != len(attempt_summaries):
                raise ApplicationBuildError("Retained attempt count disagrees with Builder execution.")

            for expected_idx, (summary, bucket) in enumerate(zip(attempt_summaries, attempt_buckets)):
                if summary["attempt"] != expected_idx:
                    raise ApplicationBuildError("Non-contiguous attempt sequence in retained evidence.")

                expected_types = {"coding_agent_result", "generation_result", expected_stage}
                if summary["functional_execution_id"] is not None:
                    expected_types.add("functional_test_result")
                if summary["acceptance_execution_id"] is not None:
                    expected_types.add("acceptance_test_result")

                if len(bucket) != len(expected_types):
                    raise ApplicationBuildError("Incomplete evidence records for retained attempt.")
                by_type = {rec.get("data_type"): rec for rec in bucket}
                if set(by_type) != expected_types:
                    raise ApplicationBuildError("Unexpected evidence record types in retained attempt.")

                # Verify persisted coding_agent_result matches the exact record written for this attempt
                agent_rec = by_type["coding_agent_result"]
                expected_agent_val = coding_agent_records_by_attempt.get(expected_idx)
                if (
                    agent_rec["source"] != "application_generation"
                    or expected_agent_val is None
                    or agent_rec["value"] != expected_agent_val
                    or agent_rec["value"].get("agent_execution_success") is not True
                    or not agent_rec["value"].get("edited_target_files")
                ):
                    raise ApplicationBuildError(
                        "Persisted coding agent evidence disagrees with Builder output."
                    )

                gen_rec = by_type["generation_result"]
                val_rec = by_type[expected_stage]
                if (
                    gen_rec["source"] != "application_generation"
                    or gen_rec["value"].get("template_id") != decision.template_id
                    or gen_rec["value"].get("attempt") != expected_idx
                    or gen_rec["value"].get("source_hashes") != summary["source_hashes"]
                    or val_rec["source"] != "application_engineering"
                    or val_rec["value"].get("execution_id") != summary["sandbox_execution_id"]
                    or val_rec["value"].get("success") != summary["sandbox_success"]
                    or val_rec["value"].get("exit_code") != summary["sandbox_exit_code"]
                    or val_rec["value"].get("runtime_kind") != summary["sandbox_runtime_kind"]
                ):
                    raise ApplicationBuildError(
                        "Persisted evidence disagrees with Builder output."
                    )

                if summary["functional_execution_id"] is not None:
                    func_rec = by_type["functional_test_result"]
                    if (
                        func_rec["source"] != "application_engineering"
                        or func_rec["value"].get("attempt") != expected_idx
                        or func_rec["value"].get("source_hashes") != summary["source_hashes"]
                        or func_rec["value"].get("execution_id") != summary["functional_execution_id"]
                        or func_rec["value"].get("success") != summary["functional_success"]
                        or func_rec["value"].get("dom_mutated") != summary["functional_dom_mutated"]
                    ):
                        raise ApplicationBuildError(
                            "Persisted functional evidence disagrees with Builder output."
                        )

                if summary["acceptance_execution_id"] is not None:
                    acc_rec = by_type["acceptance_test_result"]
                    if (
                        acc_rec["source"] != "application_engineering"
                        or acc_rec["value"].get("attempt") != expected_idx
                        or acc_rec["value"].get("source_hashes") != summary["source_hashes"]
                        or acc_rec["value"].get("execution_id") != summary["acceptance_execution_id"]
                        or acc_rec["value"].get("success") != summary["acceptance_success"]
                        or acc_rec["value"].get("state_progressed") != summary["acceptance_state_progressed"]
                    ):
                        raise ApplicationBuildError(
                            "Persisted acceptance evidence disagrees with Builder output."
                        )

            html_verifications_ok = (
                definition.language != "html"
                or (
                    isinstance(functional_verification, dict)
                    and functional_verification.get("success") is True
                    and isinstance(acceptance_verification, dict)
                    and acceptance_verification.get("success") is True
                )
            )

            success = (
                verification["success"] is True
                and agent_ok is True
                and html_verifications_ok
            )

            emit_event(
                "validation_recorded",
                application_id=application_id,
                stage=stage,
                success=success,
                runtime_kind=verification.get("runtime_kind"),
                exit_code=verification.get("exit_code"),
                execution_id=verification.get("execution_id"),
            )

            # Rust still independently verifies the final result.
            result_payload = {
                "success": success,
                "application_id": application_id,
                "project_name": name,
                "project_path": str(workspace),
                "application_type": definition.category,
                "template_id": definition.template_id,
                "files": sorted(rendered),
                "message": (
                    "Generated source passed sandbox validation and headless browser functional testing."
                    if success and functional_verification is not None
                    else (
                        "Generated source passed the available sandbox validation."
                        if success
                        else "Generated source failed sandbox validation."
                    )
                ),
                "verification": verification,
                "evidence_path": str(evidence_path),
                "evidence_verified": True,
            }
            if functional_verification is not None:
                result_payload["functional_verification"] = functional_verification
            if acceptance_verification is not None:
                result_payload["acceptance_verification"] = acceptance_verification
            return result_payload

        except Exception:
            # Preserve the workspace and any evidence for diagnosis.
            # Do not hide the original failure.
            raise


def main() -> int:
    import sys

    parser = argparse.ArgumentParser()
    request_source = parser.add_mutually_exclusive_group(required=True)
    request_source.add_argument("--request")
    request_source.add_argument("--request-file", type=Path)
    parser.add_argument(
        "--project-root",
        type=Path,
        required=True,
    )
    args = parser.parse_args()

    try:
        if args.request_file is not None:
            if args.request_file.stat().st_size > 20000:
                raise ApplicationBuildError("Application request is too long.")
            request = args.request_file.read_text(encoding="utf-8")
        else:
            request = args.request
        if len(request.encode("utf-8")) > 20000:
            raise ApplicationBuildError("Application request is too long.")
        result = ApplicationBuilderService(
            args.project_root
        ).build(request)
        print(json.dumps(result))
        return 0 if result["success"] else 2

    except Exception as exc:
        try:
            emit_event(
                "builder_failed",
                error_type=type(exc).__name__,
            )
        except Exception as evidence_error:
            print(
                f"Builder event persistence failed: {evidence_error}",
                file=sys.stderr,
            )
        print(
            json.dumps({
                "success": False,
                "error": f"{type(exc).__name__}: {exc}",
            })
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
