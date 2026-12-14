import json

import pytest

from engine.generation.models import (
    IMAGE_GENERATION,
    IMAGE_TO_VIDEO,
    TEXT_TO_VIDEO,
    VIDEO_TO_VIDEO,
    IMAGE_ANIMATION,
    VIDEO_LOOP,
    SAFE_BASELINE,
    new_job,
    job_state_record,
)

from engine.generation.media_contracts import (
    CameraMovement,
    CameraMode,
    CameraSettings,
    LoopMode,
    TemporalSettings,
    MediaGenerationSettings,
)

from engine.generation.service import job_from_spool


def test_original_image_capability_unchanged():
    assert IMAGE_GENERATION == "image_generation"


def test_text_to_video_contract():
    settings = MediaGenerationSettings(
        capability=TEXT_TO_VIDEO,
    )
    assert settings.output_format == "mp4"


def test_image_to_video_requires_source():
    with pytest.raises(ValueError):
        MediaGenerationSettings(
            capability=IMAGE_TO_VIDEO,
        )


def test_video_to_video_requires_source():
    with pytest.raises(ValueError):
        MediaGenerationSettings(
            capability=VIDEO_TO_VIDEO,
        )


def test_image_animation_requires_source():
    with pytest.raises(ValueError):
        MediaGenerationSettings(
            capability=IMAGE_ANIMATION,
        )


def test_text_to_video_rejects_unexpected_source():
    with pytest.raises(ValueError):
        MediaGenerationSettings(
            capability=TEXT_TO_VIDEO,
            source_image_id="source-001",
        )


def test_generative_camera_dolly():
    settings = CameraSettings(
        movement=CameraMovement.DOLLY_IN,
        mode=CameraMode.GENERATIVE,
    )

    assert settings.movement.value == "dolly_in"


def test_digital_camera_rejects_dolly():
    with pytest.raises(ValueError):
        CameraSettings(
            movement=CameraMovement.DOLLY_IN,
            mode=CameraMode.DIGITAL_2D,
        )


def test_digital_camera_accepts_zoom():
    settings = CameraSettings(
        movement=CameraMovement.ZOOM_IN,
    )

    assert settings.movement == CameraMovement.ZOOM_IN


def test_deterministic_animation_rejects_generative_camera():
    with pytest.raises(ValueError):
        MediaGenerationSettings(
            capability=IMAGE_ANIMATION,
            source_image_id="image-001",
            camera=CameraSettings(
                mode=CameraMode.GENERATIVE,
            ),
        )


@pytest.mark.parametrize("value", [
    -0.1,
    1.1,
    float("nan"),
    float("inf"),
    True,
])
def test_invalid_camera_intensity(value):
    with pytest.raises(ValueError):
        CameraSettings(intensity=value)


@pytest.mark.parametrize("fps", [0, 61, True, 24.5])
def test_invalid_frame_rate(fps):
    with pytest.raises(ValueError):
        TemporalSettings(fps=fps)


def test_duration_derived_from_frames():
    settings = TemporalSettings(
        fps=24,
        frames=120,
    )

    assert settings.duration_seconds == 5


def test_repeat_requires_multiple_repetitions():
    with pytest.raises(ValueError):
        TemporalSettings(
            loop_mode=LoopMode.REPEAT,
        )


def test_video_loop_requires_loop_mode():
    with pytest.raises(ValueError):
        MediaGenerationSettings(
            capability=VIDEO_LOOP,
            source_video_id="video-001",
        )


def test_valid_video_repeat():
    settings = MediaGenerationSettings(
        capability=VIDEO_LOOP,
        source_video_id="video-001",
        temporal=TemporalSettings(
            loop_mode=LoopMode.REPEAT,
            repetitions=3,
        ),
    )

    assert settings.temporal.repetitions == 3


def test_invalid_source_path():
    with pytest.raises(ValueError):
        MediaGenerationSettings(
            capability=IMAGE_TO_VIDEO,
            source_image_id="../../image.png",
        )


def test_contract_json_round_trip():
    original = MediaGenerationSettings(
        capability=IMAGE_TO_VIDEO,
        source_image_id="image-001",
        end_frame_id="image-002",
        enhance_prompt=True,
        camera=CameraSettings(
            movement=CameraMovement.ORBIT_RIGHT,
            mode=CameraMode.GENERATIVE,
        ),
        temporal=TemporalSettings(
            loop_mode=LoopMode.GENERATIVE,
        ),
    )

    encoded = json.dumps(original.as_dict())
    recovered = MediaGenerationSettings.from_dict(
        json.loads(encoded)
    )

    assert recovered == original


def test_unknown_fields_rejected():
    with pytest.raises((TypeError, ValueError)):
        MediaGenerationSettings.from_dict({
            "capability": TEXT_TO_VIDEO,
            "unknown_control": True,
        })


def make_job(settings):
    return new_job(
        capability=settings.capability,
        prompt="Animate the original image.",
        model_id="contract-test",
        profile=SAFE_BASELINE,
        budget={},
        hardware={},
        arguments={
            "media": settings.as_dict(),
        },
    )


def test_existing_generation_job_serialization(tmp_path):
    settings = MediaGenerationSettings(
        capability=IMAGE_TO_VIDEO,
        source_image_id="image-001",
    )

    job = make_job(settings)

    spool = tmp_path / "job.json"

    spool.write_text(
        json.dumps(job.as_dict()),
        encoding="utf-8",
    )

    recovered = job_from_spool(spool)

    assert recovered.job_id == job.job_id
    assert recovered.arguments == job.arguments


def test_existing_data_engine_record_contract():
    settings = MediaGenerationSettings(
        capability=TEXT_TO_VIDEO,
    )

    record = job_state_record(make_job(settings))

    assert set(record) == {
        "source",
        "category",
        "data_type",
        "value",
        "unit",
    }

    assert record["value"]["arguments"]["media"] == (
        settings.as_dict()
    )


def test_camera_changes_job_identity():
    first = MediaGenerationSettings(
        capability=IMAGE_TO_VIDEO,
        source_image_id="image-001",
    )

    second = MediaGenerationSettings(
        capability=IMAGE_TO_VIDEO,
        source_image_id="image-001",
        camera=CameraSettings(
            movement=CameraMovement.ORBIT_RIGHT,
            mode=CameraMode.GENERATIVE,
        ),
    )

    assert (
        make_job(first).idempotency_key
        != make_job(second).idempotency_key
    )


def test_same_media_settings_share_job_identity():
    settings = MediaGenerationSettings(
        capability=TEXT_TO_VIDEO,
    )

    assert (
        make_job(settings).idempotency_key
        == make_job(settings).idempotency_key
    )



@pytest.mark.parametrize("field", ["camera", "temporal"])
@pytest.mark.parametrize("value", [None, [], "", 42, True])
def test_invalid_nested_media_settings(field, value):
    with pytest.raises(ValueError):
        MediaGenerationSettings.from_dict({
            "capability": TEXT_TO_VIDEO,
            field: value,
        })


@pytest.mark.parametrize("identifier", [
    ".",
    "..",
    "image\n001",
    "image\t001",
    "image\x7f001",
])
def test_invalid_artifact_identifiers(identifier):
    with pytest.raises(ValueError):
        MediaGenerationSettings(
            capability=IMAGE_TO_VIDEO,
            source_image_id=identifier,
        )


@pytest.mark.parametrize("capability", [
    None, [], {}, 42, True,
])
def test_invalid_media_capability_type(capability):
    with pytest.raises(ValueError):
        MediaGenerationSettings(
            capability=capability,
        )
