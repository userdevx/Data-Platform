from pathlib import Path

import pytest

from engine.application_generation.architecture_selector import (
    ApplicationArchitectureSelector,
    ArchitectureSelectionError,
)
from engine.application_generation.capability_resolver import (
    ApplicationCapabilityResolver,
)
from engine.application_generation.template_catalog import (
    ApplicationTemplateCatalog,
)


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def selector():
    return ApplicationArchitectureSelector(
        ApplicationTemplateCatalog(
            ROOT / "engine/application_generation/templates"
        )
    )


@pytest.fixture
def resolver():
    return ApplicationCapabilityResolver(
        ROOT / "config/application_generation/capabilities.json"
    )


def test_original_media_request_has_missing_architecture(
    selector,
    resolver,
):
    request = (
        "Create a 3D application where users can share videos "
        "and stream. Allow users to watch, upload, create "
        "and share with audiences."
    )

    required = resolver.resolve(request)

    result = selector.evaluate(
        required,
        preferred_template_id="web-basic",
    )

    assert set(required).issubset(
        set(result.missing_capabilities)
    )

    assert result.selected_template_ids == ("web-basic",)
    assert not result.standalone_candidate
    assert not result.execution_verified


def test_equivalent_media_request_remains_unsupported(
    selector,
    resolver,
):
    request = (
        "Build a YouTube-style platform with creator channels "
        "where people publish clips and broadcast to followers."
    )

    required = resolver.resolve(request)
    result = selector.evaluate(required)

    assert required
    assert set(required).issubset(
        set(result.missing_capabilities)
    )

    assert not result.execution_verified


def test_registered_web_template_is_standalone_candidate(
    selector,
):
    result = selector.evaluate(
        ("web-interface",),
        preferred_template_id="web-basic",
    )

    assert result.missing_capabilities == ()
    assert result.selected_template_ids == ("web-basic",)
    assert result.standalone_candidate

    # Declared template coverage is not execution evidence.
    assert not result.execution_verified


def test_real_templates_require_integration_contract(
    selector,
):
    result = selector.evaluate(
        ("web-interface", "automation"),
    )

    assert result.missing_capabilities == ()

    assert set(result.selected_template_ids) == {
        "web-basic",
        "python-automation-basic",
    }

    # Two independently registered templates are not
    # automatically one integrated executable application.
    assert not result.standalone_candidate
    assert not result.execution_verified


def test_unknown_preferred_template_rejected(selector):
    with pytest.raises(
        ArchitectureSelectionError,
        match="not registered",
    ):
        selector.evaluate(
            ("web-interface",),
            preferred_template_id="unregistered-template",
        )


def test_unverified_platform_has_no_supported_candidate(
    selector,
):
    result = selector.evaluate(
        ("web-interface",),
        platform="windows",
    )

    assert result.selected_template_ids == ()
    assert result.missing_capabilities == (
        "web-interface",
    )
    assert not result.standalone_candidate


def test_router_attaches_standalone_architecture_coverage():
    from engine.application_generation.builder import (
        ApplicationBuilderService,
    )

    service = ApplicationBuilderService(ROOT)

    decision = service.router.route(
        "Create a simple web application displaying text."
    )

    architecture = decision.architecture

    assert decision.template_id == "web-basic"
    assert architecture is not None
    assert architecture.standalone_candidate
    assert architecture.missing_capabilities == ()
    assert architecture.selected_template_ids == ("web-basic",)
    assert architecture.execution_verified is False


def test_routing_failure_exposes_structured_architecture():
    from engine.application_generation.builder import (
        ApplicationBuilderService,
    )
    from engine.application_generation.request_router import (
        ApplicationRoutingError,
    )

    service = ApplicationBuilderService(ROOT)

    request = (
        "Create a 3D application where users can share videos "
        "and stream. Allow users to watch, upload, create "
        "and share with audiences."
    )

    with pytest.raises(
        ApplicationRoutingError,
        match="missing mandatory capabilities",
    ) as failure:
        service.router.route(request)

    error = failure.value
    architecture = error.architecture

    assert architecture is not None
    assert error.architecture_coverage is architecture

    assert {
        "interactive-3d",
        "media-playback",
        "media-sharing",
        "media-upload",
        "multiuser-access",
        "on-demand-streaming",
    }.issubset(set(architecture.missing_capabilities))

    assert architecture.execution_verified is False


def test_multi_component_rejection_identifies_contract_gap():
    from engine.application_generation.builder import (
        ApplicationBuilderService,
    )
    from engine.application_generation.request_router import (
        ApplicationRoutingError,
    )

    service = ApplicationBuilderService(ROOT)

    with pytest.raises(
        ApplicationRoutingError,
        match="unverified.*integration contract",
    ) as failure:
        service.router._enforce_capabilities(
            ("web-interface", "automation"),
            ("web-interface",),
            "web-basic",
        )

    architecture = failure.value.architecture

    assert architecture is not None
    assert architecture.missing_capabilities == ()

    assert set(architecture.selected_template_ids) == {
        "web-basic",
        "python-automation-basic",
    }

    assert architecture.standalone_candidate is False
    assert architecture.execution_verified is False


def test_builder_rejects_unsupported_architecture():
    from engine.application_generation.builder import (
        ApplicationBuilderService,
    )
    from engine.application_generation.request_router import (
        ApplicationRoutingError,
    )

    service = ApplicationBuilderService(ROOT)

    request = (
        "Create a 3D application where users can share videos "
        "and stream. Allow users to watch, upload, create "
        "and share with audiences."
    )

    with pytest.raises(
        ApplicationRoutingError,
        match="missing mandatory capabilities",
    ) as failure:
        service.build(request)

    architecture = failure.value.architecture

    assert architecture is not None
    assert architecture.missing_capabilities
    assert architecture.execution_verified is False


def test_unmatched_route_preserves_architecture_diagnostics():
    from engine.application_generation.builder import (
        ApplicationBuilderService,
    )
    from engine.application_generation.request_router import (
        ApplicationRoutingError,
    )

    service = ApplicationBuilderService(ROOT)

    request = (
        "Build a platform with creator channels where "
        "people publish clips and broadcast to followers."
    )

    with pytest.raises(
        ApplicationRoutingError,
        match="mandatory capabilities",
    ) as failure:
        service.router.route(request)

    architecture = failure.value.architecture

    assert architecture is not None
    assert architecture.missing_capabilities
    assert architecture.execution_verified is False
