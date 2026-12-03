from pathlib import Path

import pytest

from engine.application_generation.capability_resolver import (
    ApplicationCapabilityResolver,
)
from engine.application_generation.request_router import (
    ApplicationRequestRouter,
    ApplicationRoutingError,
)
from engine.application_generation.template_catalog import (
    ApplicationTemplateCatalog,
)


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def router():
    return ApplicationRequestRouter(
        catalog=ApplicationTemplateCatalog(
            ROOT / "engine/application_generation/templates"
        ),
        routes_path=(
            ROOT / "config/application_generation/routes.json"
        ),
    )


def test_original_request_capabilities():
    resolver = ApplicationCapabilityResolver(
        ROOT / "config/application_generation/capabilities.json"
    )

    required = set(resolver.resolve(
        "Create a 3D application where users can share videos "
        "and stream. Allow users to watch, upload, create "
        "and share with audiences."
    ))

    assert {
        "interactive-3d",
        "multiuser-access",
        "media-upload",
        "media-playback",
        "media-sharing",
        "on-demand-streaming",
    }.issubset(required)


def test_explicit_web_route_rejects_missing_capabilities(router):
    with pytest.raises(
        ApplicationRoutingError,
        match="missing mandatory capabilities",
    ):
        router.route(
            "Create a 3D web application with user accounts "
            "and live streaming."
        )


def test_simple_web_application_remains_valid(router):
    result = router.route(
        "Create a simple web application displaying text."
    )

    assert result.template_id == "web-basic"


def test_python_automation_remains_valid(router):
    result = router.route(
        "Create a file automation tool."
    )

    assert result.template_id == "python-automation-basic"


def test_unregistered_fullstack_requirement_fails_closed(router):
    with pytest.raises(
        ApplicationRoutingError,
        match="mandatory capabilities",
    ):
        router.route(
            "Build a multiuser platform with live streaming."
        )


def test_equivalent_media_platform_wording():
    resolver = ApplicationCapabilityResolver(
        ROOT / "config/application_generation/capabilities.json"
    )

    request = (
        "Build a YouTube-style platform with creator channels "
        "where people publish clips and broadcast to followers."
    )

    resolved = set(resolver.resolve(request))

    assert {
        "multiuser-access",
        "media-upload",
        "media-sharing",
        "live-broadcast",
    }.issubset(resolved)

    # Do not infer capabilities the user did not request.
    assert "interactive-3d" not in resolved


def test_equivalent_request_cannot_select_basic_template(router):
    request = (
        "Build a video platform with creator channels "
        "where people publish clips and broadcast to followers."
    )

    with pytest.raises(
        ApplicationRoutingError,
        match="mandatory capabilities",
    ):
        router.route(request)
