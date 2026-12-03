"""Recover failed application source without starting a new generation."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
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
from engine.application_generation.acceptance_verifier import (
    verify_requirements_acceptance,
)
from engine.application_generation.functional_verifier import (
    verify_web_application_behavior,
)
from engine.application_generation.workspace import (
    ApplicationWorkspaceManager,
)
from engine.data_engine.record_writer import DataEngineRecordWriter
from engine.query import QueryService
from engine.storage.json_backend import LocalJsonStorageBackend


RECORD_FIELDS = {
    "source",
    "category",
    "data_type",
    "value",
    "unit",
}

PROTOCOL_VERSION = 1


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(value, dict), f"Invalid metadata: {path}")
    return value


def normalize_request(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def require_file(path: Path, parent: Path) -> None:
    require(
        path.is_file() and not path.is_symlink(),
        f"Missing or unsafe file: {path}",
    )
    require(
        path.resolve(strict=True).parent == parent,
        f"File escapes workspace: {path}",
    )


def write_record(
    writer: DataEngineRecordWriter,
    data_type: str,
    value: dict,
) -> None:
    writer.write(
        source="application_engineering",
        category="application_engineering",
        data_type=data_type,
        value=value,
        unit="record",
    )


def recover(
    root: Path,
    failed_id: str,
    candidate_path: Path,
    expected_failed_sha: str,
    expected_candidate_sha: str,
) -> dict:
    root = root.resolve(strict=True)

    manager = ApplicationWorkspaceManager(root)
    failed = manager.get_existing(failed_id).path.resolve(
        strict=True
    )
    managed = failed.parent

    require(
        not candidate_path.is_symlink(),
        "Candidate workspace is a symlink",
    )

    candidate = candidate_path.resolve(strict=True)

    require(
        candidate.is_dir()
        and candidate.parent == managed
        and candidate != failed,
        "Candidate is not an isolated managed workspace",
    )

    for workspace, filenames in (
        (
            failed,
            (
                "index.html",
                "generation.json",
                "_dataworc_validate.py",
            ),
        ),
        (
            candidate,
            ("index.html", "generation.json"),
        ),
    ):
        for filename in filenames:
            require_file(workspace / filename, workspace)

    require(
        digest(failed / "index.html") == expected_failed_sha,
        "Failed application source hash mismatch",
    )
    require(
        digest(candidate / "index.html")
        == expected_candidate_sha,
        "Recovery candidate source hash mismatch",
    )
    require(
        (candidate / "index.html").stat().st_size <= 524288,
        "Recovery source exceeds preview document limit",
    )

    failed_metadata = read_json(failed / "generation.json")
    candidate_metadata = read_json(
        candidate / "generation.json"
    )

    require(
        failed_metadata.get("application_id") == failed_id,
        "Failed application identity mismatch",
    )
    require(
        failed_metadata.get("files")
        == candidate_metadata.get("files")
        == ["index.html"],
        "Authorized application files differ",
    )

    request = failed_metadata.get("request")
    other_request = candidate_metadata.get("request")

    require(
        isinstance(request, str) and bool(request.strip()),
        "Original requirements missing",
    )
    require(
        isinstance(other_request, str)
        and normalize_request(request)
        == normalize_request(other_request),
        "Recovery requirements differ",
    )
    require(
        isinstance(failed_metadata.get("template_id"), str)
        and bool(failed_metadata["template_id"]),
        "Original template identity missing",
    )

    original_evidence = managed / f".{failed_id}.evidence.json"
    require_file(original_evidence, managed)

    original_evidence_hash = digest(original_evidence)

    prior_records = QueryService(
        LocalJsonStorageBackend(str(original_evidence))
    ).get_all_records()

    require(
        any(
            record.get("data_type") == "functional_test_result"
            and isinstance(record.get("value"), dict)
            and record["value"].get("success") is False
            for record in prior_records
        ),
        "No recorded failed functional test",
    )

    new_id = "app-" + uuid4().hex
    recovered = manager.create(new_id).path

    recovered.chmod(0o755)

    print(
        f"RECOVERY_WORKSPACE_CREATED={recovered}",
        flush=True,
    )

    for name, source in (
        ("index.html", candidate / "index.html"),
        (
            "_dataworc_validate.py",
            failed / "_dataworc_validate.py",
        ),
    ):
        target = recovered / name
        shutil.copyfile(source, target)
        target.chmod(0o644)

    lineage = {
        "protocol_version": PROTOCOL_VERSION,
        "failed_application_id": failed_id,
        "failed_source_sha256": expected_failed_sha,
        "failed_evidence_sha256": original_evidence_hash,
        "candidate_source_sha256": expected_candidate_sha,
        "method": "verified_source_reuse",
    }

    updated_metadata = dict(failed_metadata)
    updated_metadata.update(
        application_id=new_id,
        requirement_id=new_id,
        recovery=lineage,
    )

    metadata_file = recovered / "generation.json"
    metadata_file.write_text(
        json.dumps(updated_metadata, indent=2) + "\n",
        encoding="utf-8",
    )
    metadata_file.chmod(0o644)

    source_hashes = {
        "index.html": expected_candidate_sha,
    }

    require(
        digest(recovered / "index.html")
        == expected_candidate_sha,
        "Recovered source copy mismatch",
    )

    evidence = managed / f".{new_id}.evidence.json"

    require(
        not evidence.exists() and not evidence.is_symlink(),
        "Recovery evidence path already exists",
    )

    writer = DataEngineRecordWriter(
        query_service=QueryService(
            LocalJsonStorageBackend(str(evidence))
        )
    )

    source_record = {
        "application_id": new_id,
        "source_hashes": source_hashes,
        "recovery": lineage,
        "success": True,
    }

    write_record(
        writer,
        "recovery_source_result",
        source_record,
    )

    print("GVISOR_VALIDATION_STARTED", flush=True)

    policy = BuilderExecutionPolicy.load(root)

    runtime = ApplicationEngineeringRuntime(
        project_root=root,
        workspace=recovered,
        application_id=new_id,
        requirement_id=new_id,
        writer=writer,
        execution_policy=policy,
        sandbox_manager=make_builder_manager(
            policy.image_id
        ),
    )

    verification = runtime._execute_step(
        ValidationStep(
            description="test: recovered application source",
            command="python3 _dataworc_validate.py",
        )
    )

    print(
        "GVISOR_RESULT="
        + json.dumps(verification, sort_keys=True),
        flush=True,
    )

    require(
        verification.get("success") is True
        and verification.get("exit_code") == 0
        and verification.get("runtime_kind") == "gvisor"
        and verification.get("isolation_class")
        == "kernel_emulation"
        and verification.get("timed_out") is False,
        "Recovered application failed gVisor validation",
    )

    require(
        digest(recovered / "index.html")
        == expected_candidate_sha,
        "Source changed during sandbox validation",
    )

    print("FUNCTIONAL_TESTING_STARTED", flush=True)

    functional = verify_web_application_behavior(
        workspace=recovered,
        entry_file="index.html",
    )

    print(
        "FUNCTIONAL_RESULT="
        + json.dumps(functional, sort_keys=True),
        flush=True,
    )

    require(
        functional.get("success") is True
        and functional.get("js_errors") == []
        and functional.get("dom_mutated") is True
        and functional.get("controls_exercised", 0) > 0,
        "Recovered application failed functional testing",
    )

    functional_record = {
        "application_id": new_id,
        "source_hashes": source_hashes,
        **functional,
    }

    write_record(
        writer,
        "functional_test_result",
        functional_record,
    )

    print("REQUIREMENTS_ACCEPTANCE_STARTED", flush=True)

    acceptance = verify_requirements_acceptance(
        workspace=recovered,
        request=request,
        entry_file="index.html",
    )

    print(
        "ACCEPTANCE_RESULT="
        + json.dumps(acceptance, sort_keys=True),
        flush=True,
    )

    require(
        acceptance.get("success") is True
        and acceptance.get("state_progressed") is True,
        "Recovered application failed requirements acceptance",
    )

    acceptance_record = {
        "application_id": new_id,
        "source_hashes": source_hashes,
        **acceptance,
    }

    write_record(
        writer,
        "acceptance_test_result",
        acceptance_record,
    )

    result_record = {
        "application_id": new_id,
        "source_hashes": source_hashes,
        "recovery": lineage,
        "sandbox_execution_id": verification["execution_id"],
        "functional_execution_id": functional["execution_id"],
        "acceptance_execution_id": acceptance["execution_id"],
        "source_gates_verified": True,
        "streaming_verified": False,
        "release_verified": False,
    }

    write_record(
        writer,
        "recovery_verification_result",
        result_record,
    )

    print("EVIDENCE_READBACK_STARTED", flush=True)

    records = QueryService(
        LocalJsonStorageBackend(str(evidence))
    ).get_all_records()

    expected_types = [
        "recovery_source_result",
        "test_result",
        "functional_test_result",
        "acceptance_test_result",
        "recovery_verification_result",
    ]

    require(
        [r.get("data_type") for r in records]
        == expected_types,
        "Recovery evidence sequence disagrees with execution",
    )

    for record in records:
        require(
            (
                RECORD_FIELDS.issubset(record)
                and (set(record) - RECORD_FIELDS)
                <= {"id", "created_at", "updated_at"}
                and "sensor_type" not in record
            )
            and record["unit"] == "record"
            and record["source"]
            == record["category"]
            == "application_engineering"
            and isinstance(record["value"], dict)
            and record["value"].get("application_id") == new_id,
            "Invalid Data Engine recovery record",
        )

    require(
        records[0]["value"] == source_record,
        "Recovery source evidence mismatch",
    )

    sandbox_record = records[1]["value"]

    require(
        sandbox_record.get("execution_id")
        == verification["execution_id"]
        and sandbox_record.get("success") is True
        and sandbox_record.get("runtime_kind") == "gvisor",
        "Sandbox evidence readback mismatch",
    )

    require(
        records[2]["value"] == functional_record
        and records[3]["value"] == acceptance_record
        and records[4]["value"] == result_record,
        "Recovery verification evidence mismatch",
    )

    require(
        digest(failed / "index.html") == expected_failed_sha,
        "Original failed source changed",
    )
    require(
        digest(original_evidence) == original_evidence_hash,
        "Original failed evidence changed",
    )
    require(
        digest(candidate / "index.html")
        == expected_candidate_sha
        and digest(recovered / "index.html")
        == expected_candidate_sha,
        "Recovery source integrity failed",
    )

    return {
        "operation": "existing_build_source_recovery",
        "success": True,
        "application_id": new_id,
        "recovery_of": failed_id,
        "project_path": str(recovered),
        "template_id": failed_metadata["template_id"],
        "files": ["index.html"],
        "verification": verification,
        "functional_verification": functional,
        "acceptance_verification": acceptance,
        "evidence_path": str(evidence),
        "evidence_verified": True,
        "source_hashes": source_hashes,
        "streaming_verified": False,
        "release_verified": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__
    )

    parser.add_argument(
        "--project-root",
        type=Path,
        required=True,
    )
    parser.add_argument(
        "--failed-application-id",
        required=True,
    )
    parser.add_argument(
        "--candidate-path",
        type=Path,
        required=True,
    )
    parser.add_argument(
        "--expected-failed-sha256",
        required=True,
    )
    parser.add_argument(
        "--expected-candidate-sha256",
        required=True,
    )

    args = parser.parse_args()

    try:
        result = recover(
            args.project_root,
            args.failed_application_id,
            args.candidate_path,
            args.expected_failed_sha256,
            args.expected_candidate_sha256,
        )
    except Exception as error:
        print(
            json.dumps({
                "operation": "existing_build_source_recovery",
                "success": False,
                "error": (
                    f"{type(error).__name__}: {error}"
                ),
            }),
            flush=True,
        )
        return 2

    print(
        "RECOVERY_RESULT="
        + json.dumps(result, sort_keys=True),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
