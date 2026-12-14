"""Validated media parameters for existing generation jobs."""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any

from .models import (
    TEXT_TO_VIDEO,
    IMAGE_TO_VIDEO,
    VIDEO_TO_VIDEO,
    IMAGE_ANIMATION,
    VIDEO_CAMERA_CONTROL,
    VIDEO_LOOP,
    VIDEO_EXTENSION,
    VIDEO_INTERPOLATION,
    VIDEO_UPSCALING,
)


class CameraMovement(str, Enum):
    STATIC = "static"

    TRUCK_LEFT = "truck_left"
    TRUCK_RIGHT = "truck_right"

    PEDESTAL_UP = "pedestal_up"
    PEDESTAL_DOWN = "pedestal_down"

    DOLLY_IN = "dolly_in"
    DOLLY_OUT = "dolly_out"

    PAN_LEFT = "pan_left"
    PAN_RIGHT = "pan_right"

    TILT_UP = "tilt_up"
    TILT_DOWN = "tilt_down"

    ORBIT_LEFT = "orbit_left"
    ORBIT_RIGHT = "orbit_right"

    ZOOM_IN = "zoom_in"
    ZOOM_OUT = "zoom_out"

    TRACKING = "tracking"
    HANDHELD = "handheld"


class CameraMode(str, Enum):
    DIGITAL_2D = "digital_2d"
    GENERATIVE = "generative"
    TRAJECTORY = "trajectory"


class LoopMode(str, Enum):
    NONE = "none"
    REPEAT = "repeat"
    PING_PONG = "ping_pong"
    CROSSFADE = "crossfade"
    GENERATIVE = "generative"


GENERATIVE_VIDEO_CAPABILITIES = frozenset({
    TEXT_TO_VIDEO,
    IMAGE_TO_VIDEO,
    VIDEO_TO_VIDEO,
    VIDEO_EXTENSION,
})


MEDIA_VIDEO_CAPABILITIES = frozenset({
    *GENERATIVE_VIDEO_CAPABILITIES,
    IMAGE_ANIMATION,
    VIDEO_CAMERA_CONTROL,
    VIDEO_LOOP,
    VIDEO_INTERPOLATION,
    VIDEO_UPSCALING,
})


IMAGE_SOURCE_CAPABILITIES = frozenset({
    IMAGE_TO_VIDEO,
    IMAGE_ANIMATION,
})


VIDEO_SOURCE_CAPABILITIES = frozenset({
    VIDEO_TO_VIDEO,
    VIDEO_CAMERA_CONTROL,
    VIDEO_LOOP,
    VIDEO_EXTENSION,
    VIDEO_INTERPOLATION,
    VIDEO_UPSCALING,
})


DIGITAL_CAMERA_MOVEMENTS = frozenset({
    CameraMovement.STATIC,
    CameraMovement.TRUCK_LEFT,
    CameraMovement.TRUCK_RIGHT,
    CameraMovement.PEDESTAL_UP,
    CameraMovement.PEDESTAL_DOWN,
    CameraMovement.ZOOM_IN,
    CameraMovement.ZOOM_OUT,
})


def _integer(
    name: str,
    value: int,
    minimum: int,
    maximum: int,
) -> None:

    if type(value) is not int:
        raise ValueError(f"{name} must be an integer.")

    if not minimum <= value <= maximum:
        raise ValueError(
            f"{name} must be between "
            f"{minimum} and {maximum}."
        )


def _number(
    name: str,
    value: float,
    minimum: float,
    maximum: float,
) -> None:

    if type(value) not in (int, float):
        raise ValueError(f"{name} must be numeric.")

    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite.")

    if not minimum <= value <= maximum:
        raise ValueError(
            f"{name} must be between "
            f"{minimum} and {maximum}."
        )


def _identifier(
    name: str,
    value: str | None,
) -> None:

    if value is None:
        return

    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string.")

    if not value.strip():
        raise ValueError(f"{name} cannot be empty.")

    if len(value) > 256:
        raise ValueError(f"{name} is too long.")

    if value != value.strip():
        raise ValueError(
            f"{name} cannot contain surrounding whitespace."
        )

    if (
        value in {".", ".."}
        or any(char in value for char in ("/", "\\"))
        or any(
            ord(char) < 32 or ord(char) == 127
            for char in value
        )
    ):
        raise ValueError(
            f"{name} must identify a registered artifact, "
            "not a filesystem path."
        )


@dataclass(frozen=True)
class CameraSettings:
    movement: CameraMovement = CameraMovement.STATIC

    mode: CameraMode = CameraMode.DIGITAL_2D

    intensity: float = 0.4
    speed: float = 1.0

    def __post_init__(self) -> None:

        if not isinstance(self.movement, CameraMovement):
            raise ValueError("Invalid camera movement.")

        if not isinstance(self.mode, CameraMode):
            raise ValueError("Invalid camera mode.")

        _number("camera intensity", self.intensity, 0, 1)
        _number("camera speed", self.speed, 0.1, 3)

        if self.mode == CameraMode.DIGITAL_2D:
            if self.movement not in DIGITAL_CAMERA_MOVEMENTS:
                raise ValueError(
                    "Requested movement requires a "
                    "generative or trajectory-aware camera."
                )

    def as_dict(self) -> dict[str, Any]:
        return {
            "movement": self.movement.value,
            "mode": self.mode.value,
            "intensity": self.intensity,
            "speed": self.speed,
        }


@dataclass(frozen=True)
class TemporalSettings:
    fps: int = 24
    frames: int = 120

    loop_mode: LoopMode = LoopMode.NONE
    repetitions: int = 1

    def __post_init__(self) -> None:

        _integer("fps", self.fps, 1, 60)
        _integer("frames", self.frames, 2, 1800)
        _integer("repetitions", self.repetitions, 1, 10)

        if not isinstance(self.loop_mode, LoopMode):
            raise ValueError("Invalid loop mode.")

        if self.duration_seconds > 30:
            raise ValueError(
                "Initial generation duration exceeds "
                "the 30-second contract limit."
            )

        if self.loop_mode == LoopMode.REPEAT:
            if self.repetitions < 2:
                raise ValueError(
                    "Repeat mode requires at least two repetitions."
                )

        elif self.repetitions != 1:
            raise ValueError(
                "Repetitions are only supported in repeat mode."
            )

        if (
            self.duration_seconds * self.repetitions
            > 60
        ):
            raise ValueError(
                "Repeated duration exceeds 60 seconds."
            )

    @property
    def duration_seconds(self) -> float:
        return self.frames / self.fps

    def as_dict(self) -> dict[str, Any]:
        return {
            "fps": self.fps,
            "frames": self.frames,
            "loop_mode": self.loop_mode.value,
            "repetitions": self.repetitions,
        }


@dataclass(frozen=True)
class MediaGenerationSettings:
    capability: str

    source_image_id: str | None = None
    source_video_id: str | None = None

    end_frame_id: str | None = None
    motion_reference_id: str | None = None

    camera: CameraSettings = CameraSettings()
    temporal: TemporalSettings = TemporalSettings()

    enhance_prompt: bool = False

    preserve_subject: bool = True
    preserve_motion: bool = True
    preserve_background: bool = True
    preserve_audio: bool = False

    transformation_strength: float = 0.5

    output_format: str = "mp4"

    def __post_init__(self) -> None:

        if not isinstance(self.capability, str):
            raise ValueError(
                "Capability must be a string."
            )

        if self.capability not in MEDIA_VIDEO_CAPABILITIES:
            raise ValueError(
                "Unsupported video capability."
            )

        if not isinstance(self.camera, CameraSettings):
            raise ValueError("Invalid camera settings.")

        if not isinstance(self.temporal, TemporalSettings):
            raise ValueError("Invalid temporal settings.")

        for name in (
            "source_image_id",
            "source_video_id",
            "end_frame_id",
            "motion_reference_id",
        ):
            _identifier(name, getattr(self, name))

        for name in (
            "enhance_prompt",
            "preserve_subject",
            "preserve_motion",
            "preserve_background",
            "preserve_audio",
        ):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} must be boolean.")

        _number(
            "transformation strength",
            self.transformation_strength,
            0.01,
            1.0,
        )

        if self.capability in IMAGE_SOURCE_CAPABILITIES:
            if not self.source_image_id:
                raise ValueError(
                    "A source image artifact is required."
                )

        elif self.source_image_id is not None:
            raise ValueError(
                "Unexpected source image."
            )

        if self.capability in VIDEO_SOURCE_CAPABILITIES:
            if not self.source_video_id:
                raise ValueError(
                    "A source video artifact is required."
                )

        elif self.source_video_id is not None:
            raise ValueError(
                "Unexpected source video."
            )

        if self.end_frame_id is not None:
            if self.capability not in {
                IMAGE_TO_VIDEO,
                VIDEO_EXTENSION,
            }:
                raise ValueError(
                    "End-frame conditioning is not valid "
                    "for this capability."
                )

        if self.motion_reference_id is not None:
            if self.capability not in {
                IMAGE_TO_VIDEO,
                VIDEO_TO_VIDEO,
            }:
                raise ValueError(
                    "Motion reference is not valid "
                    "for this capability."
                )

        if self.capability not in GENERATIVE_VIDEO_CAPABILITIES:
            if self.camera.mode != CameraMode.DIGITAL_2D:
                raise ValueError(
                    "Deterministic processing cannot "
                    "request generative camera synthesis."
                )

            if self.temporal.loop_mode == LoopMode.GENERATIVE:
                raise ValueError(
                    "Generative looping requires "
                    "a generative video capability."
                )

        if self.preserve_audio and not self.source_video_id:
            raise ValueError(
                "Audio preservation requires a source video."
            )

        if self.capability == VIDEO_LOOP:
            if self.temporal.loop_mode == LoopMode.NONE:
                raise ValueError(
                    "Video looping requires an explicit loop mode."
                )

        if self.output_format != "mp4":
            raise ValueError(
                "Initial video output format must be mp4."
            )

    def as_dict(self) -> dict[str, Any]:
        return {
            "capability": self.capability,
            "source_image_id": self.source_image_id,
            "source_video_id": self.source_video_id,
            "end_frame_id": self.end_frame_id,
            "motion_reference_id": self.motion_reference_id,
            "camera": self.camera.as_dict(),
            "temporal": self.temporal.as_dict(),
            "enhance_prompt": self.enhance_prompt,
            "preserve_subject": self.preserve_subject,
            "preserve_motion": self.preserve_motion,
            "preserve_background": self.preserve_background,
            "preserve_audio": self.preserve_audio,
            "transformation_strength": (
                self.transformation_strength
            ),
            "output_format": self.output_format,
        }

    @classmethod
    def from_dict(
        cls,
        payload: dict[str, Any],
    ) -> "MediaGenerationSettings":

        if not isinstance(payload, dict):
            raise ValueError("Media settings must be a dictionary.")

        values = dict(payload)

        camera_value = values.pop("camera", {})
        temporal_value = values.pop("temporal", {})

        if not isinstance(camera_value, dict):
            raise ValueError(
                "Camera settings must be an object."
            )

        if not isinstance(temporal_value, dict):
            raise ValueError(
                "Temporal settings must be an object."
            )

        camera = dict(camera_value)
        temporal = dict(temporal_value)

        if "movement" in camera:
            camera["movement"] = CameraMovement(
                camera["movement"]
            )

        if "mode" in camera:
            camera["mode"] = CameraMode(
                camera["mode"]
            )

        if "loop_mode" in temporal:
            temporal["loop_mode"] = LoopMode(
                temporal["loop_mode"]
            )

        return cls(
            camera=CameraSettings(**camera),
            temporal=TemporalSettings(**temporal),
            **values,
        )
