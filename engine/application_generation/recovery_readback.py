"""Independently verify a completed application source-recovery execution."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from engine.application_generation.workspace import ApplicationWorkspaceManager
from engine.query import QueryService
from engine.storage.json_backend import LocalJsonStorageBackend


REQUIRED_FIELDS = frozenset({
    "source",
    "category",
    "data_type",
    "value",
    "unit",
})

STORAGE_METADATA = frozenset({
    "id",
    "created_at",
    "updated_at",
})

RECORD_TYPES = (
    "recovery_source_result",
    "test_result",
    "functional_test_result",
    "acceptance_test_result",
    "recovery_verification_result",
)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def safe_file(path: Path, parent: Path) -> Path:
    require(
        path.is_file()
        and not path.is_symlink()
        and path.resolve(strict=True).parent == parent,
        f"Invalid managed file: {path}",
    )
    return path


def read_records(path: Path) -> list[dict]:
    result = QueryService(
        LocalJsonStorageBackend(str(path))
    ).get_all_records()
    require(isinstance(result, list), "Invalid evidence collection")
    return result


def verify(root: Path, application_id: str) -> dict:
    root = root.resolve(strict=True)

    manager = ApplicationWorkspaceManager(root)
    manager.validate_application_id(application_id)

    managed = manager.workspace_root.resolve(strict=True)
    raw_workspace = manager.workspace_root / application_id

    require(
        not raw_workspace.is_symlink(),
        "Recovery workspace symlink rejected",
    )

    workspace = manager.get_existing(application_id).path.resolve(
        strict=True
    )

    require(
        workspace.parent == managed,
        "Recovery workspace is not managed",
    )

    source_path = safe_file(
        workspace / "index.html",
        workspace,
    )

    metadata_path = safe_file(
        workspace / "generation.json",
        workspace,
    )

    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    require(
        isinstance(metadata, dict)
        and metadata.get("application_id") == application_id
        and metadata.get("files") == ["index.html"],
        "Recovery metadata mismatch",
    )

    lineage = metadata.get("recovery")

    require(
        isinstance(lineage, dict)
        and lineage.get("protocol_version") == 1
        and lineage.get("method") == "verified_source_reuse",
        "Recovery provenance missing",
    )

    failed_id = manager.validate_application_id(
        lineage["failed_application_id"]
    )

    require(
        failed_id != application_id,
        "Recovery cannot reference itself",
    )

    raw_failed = manager.workspace_root / failed_id
    require(
        not raw_failed.is_symlink(),
        "Original workspace symlink rejected",
    )

    failed = manager.get_existing(failed_id).path.resolve(
        strict=True
    )

    require(
        failed.parent == managed,
        "Original workspace is not managed",
    )

    original_source = safe_file(
        failed / "index.html",
        failed,
    )

    original_metadata = json.loads(
        safe_file(
            failed / "generation.json",
            failed,
        ).read_text(encoding="utf-8")
    )

    require(
        original_metadata.get("application_id") == failed_id
        and original_metadata.get("request") == metadata.get("request")
        and original_metadata.get("template_id")
            == metadata.get("template_id"),
        "Original requirements or template differ",
    )

    evidence_path = safe_file(
        managed / f".{application_id}.evidence.json",
        managed,
    )

    failed_evidence_path = safe_file(
        managed / f".{failed_id}.evidence.json",
        managed,
    )

    source_sha = digest(source_path)

    require(
        source_sha == lineage.get("candidate_source_sha256")
        and digest(original_source)
            == lineage.get("failed_source_sha256")
        and digest(failed_evidence_path)
            == lineage.get("failed_evidence_sha256"),
        "Recovery source or original evidence hash mismatch",
    )

    original_records = read_records(failed_evidence_path)

    require(
        any(
            record.get("data_type") == "functional_test_result"
            and isinstance(record.get("value"), dict)
            and record["value"].get("success") is False
            for record in original_records
        ),
        "Original failed functional-test evidence is missing",
    )

    records = read_records(evidence_path)

    require(
        [record.get("data_type") for record in records]
        == list(RECORD_TYPES),
        "Incomplete or unexpected recovery evidence sequence",
    )

    for index, record in enumerate(records):
        fields = set(record)

        require(
            REQUIRED_FIELDS.issubset(fields)
            and (fields - REQUIRED_FIELDS).issubset(STORAGE_METADATA)
            and "sensor_type" not in fields,
            f"Invalid evidence schema at record {index}",
        )

        require(
            record["source"] == "application_engineering"
            and record["category"] == "application_engineering"
            and record["unit"] == "record"
            and isinstance(record["value"], dict)
            and record["value"].get("application_id") == application_id,
            f"Invalid evidence identity at record {index}",
        )

    source_record, sandbox_record, functional_record, acceptance_record, result_record = (
        record["value"] for record in records
    )

    source_hashes = {"index.html": source_sha}

    require(
        source_record.get("success") is True
        and source_record.get("source_hashes") == source_hashes
        and source_record.get("recovery") == lineage,
        "Recovery source evidence mismatch",
    )

    require(
        sandbox_record.get("stage") == "test"
        and sandbox_record.get("success") is True
        and sandbox_record.get("exit_code") == 0
        and sandbox_record.get("runtime_kind") == "gvisor"
        and sandbox_record.get("isolation_class") == "kernel_emulation"
        and sandbox_record.get("timed_out") is False
        and isinstance(sandbox_record.get("execution_id"), str)
        and bool(sandbox_record["execution_id"]),
        "Recorded sandbox execution is invalid",
    )

    image_id = sandbox_record.get("image_id")

    require(
        isinstance(image_id, str)
        and image_id.startswith("sha256:")
        and len(image_id) == 71
        and all(c in "0123456789abcdef" for c in image_id[7:]),
        "Sandbox image identity invalid",
    )

    require(
        functional_record.get("success") is True
        and functional_record.get("stage") == "functional_test"
        and functional_record.get("js_errors") == []
        and functional_record.get("dom_mutated") is True
        and type(functional_record.get("controls_exercised")) is int
        and functional_record["controls_exercised"] > 0
        and functional_record.get("source_hashes") == source_hashes
        and isinstance(functional_record.get("execution_id"), str)
        and bool(functional_record["execution_id"]),
        "Recorded Chromium verification is invalid",
    )

    require(
        acceptance_record.get("success") is True
        and acceptance_record.get("stage") == "requirements_acceptance"
        and acceptance_record.get("state_progressed") is True
        and acceptance_record.get("source_hashes") == source_hashes
        and isinstance(acceptance_record.get("execution_id"), str)
        and bool(acceptance_record["execution_id"]),
        "Recorded requirements acceptance is invalid",
    )

    require(
        result_record.get("source_gates_verified") is True
        and result_record.get("streaming_verified") is False
        and result_record.get("release_verified") is False
        and result_record.get("source_hashes") == source_hashes
        and result_record.get("recovery") == lineage
        and result_record.get("sandbox_execution_id")
            == sandbox_record["execution_id"]
        and result_record.get("functional_execution_id")
            == functional_record["execution_id"]
        and result_record.get("acceptance_execution_id")
            == acceptance_record["execution_id"],
        "Final recovery evidence does not match real execution",
    )

    require(
        digest(source_path) == source_sha,
        "Recovered source changed during verification",
    )

    project_name = metadata.get("name")
    if not isinstance(project_name, str) or not project_name.strip():
        project_name = application_id

    application_type = metadata.get("category")
    if not isinstance(application_type, str) or not application_type.strip():
        application_type = metadata["template_id"]

    return {
        "operation": "existing_build_source_recovery",
        "success": True,
        "application_id": application_id,
        "recovery_of": failed_id,
        "project_name": project_name,
        "project_path": str(workspace),
        "application_type": application_type,
        "template_id": metadata["template_id"],
        "files": ["index.html"],
        "verification": sandbox_record,
        "functional_verification": functional_record,
        "acceptance_verification": acceptance_record,
        "evidence_path": str(evidence_path),
        "evidence_verified": True,
        "source_hashes": source_hashes,
        "streaming_verified": False,
        "release_verified": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--application-id", required=True)
    args = parser.parse_args()

    try:
        result = verify(args.project_root, args.application_id)
    except Exception as exc:
        print(
            json.dumps({
                "success": False,
                "error": f"{type(exc).__name__}: {exc}",
            })
        )
        return 2

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
