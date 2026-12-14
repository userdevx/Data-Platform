"""Media artifact contract verification."""

import pytest

from engine.generation.models import (
    IMAGE_GENERATION,
    IMAGE_TO_IMAGE,
    EMOJI_GENERATION,
    IMAGE_TO_VIDEO,
    VIDEO_TO_VIDEO,
    TEXT_TO_VIDEO,
    IMAGE_ANIMATION,
    VIDEO_LOOP,
    DATA_TYPE_IMAGE_ARTIFACT,
    DATA_TYPE_VIDEO_ARTIFACT,
    CATEGORY_ARTIFACT,
    SAFE_BASELINE,
    artifact_data_type,
    artifact_record,
    new_job,
)

from engine.generation.store import DataEngineJobRecordStore


@pytest.mark.parametrize("capability", [
    IMAGE_GENERATION,
    IMAGE_TO_IMAGE,
    EMOJI_GENERATION,
])
def test_image_artifact_classification(capability):
    assert artifact_data_type(
        capability, "image/png"
    ) == DATA_TYPE_IMAGE_ARTIFACT


@pytest.mark.parametrize("capability", [
    IMAGE_TO_VIDEO,
    VIDEO_TO_VIDEO,
    TEXT_TO_VIDEO,
    IMAGE_ANIMATION,
    VIDEO_LOOP,
])
def test_video_artifact_classification(capability):
    assert artifact_data_type(
        capability, "video/mp4"
    ) == DATA_TYPE_VIDEO_ARTIFACT


@pytest.mark.parametrize("capability,mime_type", [
    (IMAGE_GENERATION, "video/mp4"),
    (IMAGE_TO_VIDEO, "image/png"),
    (VIDEO_LOOP, "application/octet-stream"),
    ("unknown_capability", "video/mp4"),
])
def test_invalid_artifact_classification(
    capability, mime_type
):
    with pytest.raises(ValueError):
        artifact_data_type(capability, mime_type)


def make_record(capability, mime_type, artifact_id):
    job = new_job(
        capability=capability,
        prompt="Artifact contract verification",
        model_id="contract-test",
        profile=SAFE_BASELINE,
        budget={},
        hardware={},
    )

    extension = (
        "mp4" if mime_type == "video/mp4" else "png"
    )

    return artifact_record(
        job,
        artifact_id=artifact_id,
        relative_path=f"output/{artifact_id}.{extension}",
        sha256="a" * 64,
        mime_type=mime_type,
        validation={"contract_fixture": True},
    )


def test_video_record_preserves_canonical_envelope():
    record = make_record(
        IMAGE_TO_VIDEO, "video/mp4", "video-001"
    )

    assert set(record) == {
        "source",
        "category",
        "data_type",
        "value",
        "unit",
    }

    assert record["category"] == CATEGORY_ARTIFACT
    assert record["data_type"] == DATA_TYPE_VIDEO_ARTIFACT
    assert record["value"]["mime_type"] == "video/mp4"


def test_image_record_remains_backward_compatible():
    record = make_record(
        IMAGE_GENERATION, "image/png", "image-001"
    )

    assert record["data_type"] == DATA_TYPE_IMAGE_ARTIFACT


def test_store_retrieves_both_media_types():
    records = [
        make_record(
            IMAGE_GENERATION, "image/png", "image-001"
        ),
        make_record(
            IMAGE_TO_VIDEO, "video/mp4", "video-001"
        ),
    ]

    def query_records(category, data_type):
        return [
            record for record in records
            if record["category"] == category
            and record["data_type"] == data_type
        ]

    store = DataEngineJobRecordStore(
        append_record=records.append,
        query_records=query_records,
    )

    image = store.artifact_record("image-001")
    video = store.artifact_record("video-001")

    assert image is not None
    assert video is not None

    assert image["data_type"] == DATA_TYPE_IMAGE_ARTIFACT
    assert video["data_type"] == DATA_TYPE_VIDEO_ARTIFACT

    assert store.artifact_record("missing") is None
    assert store.artifact_record("") is None
