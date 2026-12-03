
from pathlib import Path

import pytest

from engine.application_generation.builder import ApplicationBuilderService
from engine.application_generation.request_router import (
    ApplicationRoutingError,
)


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def router():
    return ApplicationBuilderService(ROOT).router


def test_platform_neutral_application_cannot_silently_downgrade(router):
    request = (
        "Create a 3D application where users can share videos "
        "and stream. Allow users to watch, upload, create "
        "and share with audiences."
    )

    with pytest.raises(
        ApplicationRoutingError,
        match="missing mandatory capabilities",
    ) as failure:
        router.route(request)

    for capability in (
        "interactive-3d",
        "multiuser-access",
        "media-upload",
        "media-sharing",
    ):
        assert capability in str(failure.value)


def test_explicit_web_request_retains_existing_route(router):
    decision = router.route("Create a web calculator application")

    assert decision.template_id == "web-basic"
    assert decision.strategy == "deterministic-manifest-v1"


def test_explicit_desktop_request_retains_existing_route(router):
    decision = router.route("Create a desktop app")

    assert decision.template_id == "python-desktop-basic"


def test_unverified_mobile_target_still_rejected(router):
    with pytest.raises(
        ApplicationRoutingError,
        match="not verified",
    ):
        router.route("Create an Android application")


def test_unrelated_request_still_rejected(router):
    with pytest.raises(ApplicationRoutingError):
        router.route("Explain the weather forecast")


def test_multiple_explicit_targets_remain_ambiguous(router):
    with pytest.raises(
        ApplicationRoutingError,
        match="multiple",
    ):
        router.route("Create a web desktop app")
