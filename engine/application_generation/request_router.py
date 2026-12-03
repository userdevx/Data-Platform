from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from engine.application_generation.template_catalog import (
    ApplicationTemplateCatalog,
)
from engine.application_generation.architecture_selector import (
    ApplicationArchitectureSelector,
    ArchitectureCoverage,
    ArchitectureSelectionError,
)
from engine.application_generation.capability_resolver import (
    ApplicationCapabilityResolver,
    CapabilityResolutionError,
)


class ApplicationRoutingError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        architecture: ArchitectureCoverage | None = None,
    ) -> None:
        super().__init__(message)

        # Structured diagnostics remain available to callers
        # even when no routing decision is returned.
        self.architecture = architecture
        self.architecture_coverage = architecture


class RequirementsNotIdentifiedError(ApplicationRoutingError):
    """No route, default signal or capability matched the request.

    Requirement analysis may resolve the request; without it the
    Builder still fails closed with this error."""


class MultipleRoutesMatchedError(ApplicationRoutingError):
    """More than one registered route matched the request."""

    def __init__(
        self,
        message: str,
        *,
        candidates: tuple[str, ...],
        required_capabilities: tuple[str, ...],
    ) -> None:
        super().__init__(message)
        self.candidates = candidates
        self.required_capabilities = required_capabilities


@dataclass(frozen=True)
class RoutingDecision:
    template_id: str
    matched_signals: tuple[str, ...]
    candidates: tuple[str, ...]
    strategy: str = "deterministic-manifest-v1"
    architecture: ArchitectureCoverage | None = None


class ApplicationRequestRouter:
    def __init__(
        self,
        *,
        catalog: ApplicationTemplateCatalog,
        routes_path: Path,
        capabilities_path: Path | None = None,
    ) -> None:
        self.catalog = catalog
        self.routes_path = Path(routes_path)

        self.architecture_selector = ApplicationArchitectureSelector(
            catalog
        )
        self.capability_resolver = ApplicationCapabilityResolver(
            capabilities_path
            if capabilities_path is not None
            else (
                Path(__file__).resolve().parents[2]
                / "config/application_generation/capabilities.json"
            )
        )

    @staticmethod
    def _matches(request: str, signal: str) -> bool:
        expression = (
            r"(?<!\w)"
            + re.escape(signal).replace(r"\ ", r"\s+")
            + r"(?!\w)"
        )
        return re.search(expression, request, re.I) is not None

    def _enforce_capabilities(
        self,
        required: tuple[str, ...],
        supported: tuple[str, ...],
        template_id: str,
    ) -> ArchitectureCoverage:
        try:
            coverage = self.architecture_selector.evaluate(
                required,
                platform="linux",
                preferred_template_id=template_id,
            )
        except ArchitectureSelectionError as exc:
            raise ApplicationRoutingError(
                str(exc)
            ) from exc

        # Validate declared coverage across eligible templates.
        if coverage.missing_capabilities:
            raise ApplicationRoutingError(
                "Selected architecture for template "
                + template_id
                + " is missing mandatory capabilities: "
                + ", ".join(coverage.missing_capabilities),
                architecture=coverage,
            )

        # A complete set of declared capabilities does not
        # establish a working multi-component integration.
        if not coverage.standalone_candidate:
            raise ApplicationRoutingError(
                "Selected architecture requires an unverified "
                "multi-component integration contract.",
                architecture=coverage,
            )

        # Verify the selected template's capability declaration
        # is consistent with the standalone selection.
        if not set(required).issubset(set(supported)):
            raise ApplicationRoutingError(
                "Selected template capability declaration "
                "does not satisfy the standalone architecture.",
                architecture=coverage,
            )

        # Capability coverage is not runtime verification.
        return coverage

    def route(self, request: str) -> RoutingDecision:
        if not isinstance(request, str) or not request.strip():
            raise ApplicationRoutingError(
                "Describe what you want to build."
            )

        if len(request) > 20000:
            raise ApplicationRoutingError(
                "Application request exceeds the supported limit."
            )

        try:
            document = json.loads(
                self.routes_path.read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as exc:
            raise ApplicationRoutingError(
                "Application routing configuration unavailable."
            ) from exc

        if not isinstance(document, dict) or (
            document.get("schema_version") != 1
        ):
            raise ApplicationRoutingError(
                "Unsupported routing configuration."
            )

        routes = document.get("routes")
        if not isinstance(routes, list) or not routes:
            raise ApplicationRoutingError(
                "No application routes are configured."
            )

        registered = self.catalog.discover()

        try:
            required_capabilities = (
                self.capability_resolver.resolve(request)
            )
        except CapabilityResolutionError as exc:
            raise ApplicationRoutingError(str(exc)) from exc

        default_template_id = document.get('default_template_id')
        generic_signals = document.get('generic_application_signals', [])
        if default_template_id is not None:
            if (
                not isinstance(default_template_id, str)
                or default_template_id not in registered
                or not isinstance(generic_signals, list)
                or not generic_signals
                or any(
                    not isinstance(signal, str)
                    or not signal.strip()
                    for signal in generic_signals
                )
            ):
                raise ApplicationRoutingError(
                    'Invalid default application route configuration.'
                )

        matches: dict[str, tuple[str, ...]] = {}
        configured = set()

        for route in routes:
            if not isinstance(route, dict):
                raise ApplicationRoutingError(
                    "Invalid application route."
                )

            template_id = route.get("template_id")
            signals = route.get("signals")

            if (
                not isinstance(template_id, str)
                or template_id not in registered
                or template_id in configured
                or not isinstance(signals, list)
                or not signals
                or any(
                    not isinstance(signal, str)
                    or not signal.strip()
                    for signal in signals
                )
            ):
                raise ApplicationRoutingError(
                    "Invalid or unregistered application route."
                )

            configured.add(template_id)

            matched = tuple(
                signal
                for signal in signals
                if self._matches(request, signal)
            )

            if matched:
                matches[template_id] = matched

        # Existing verified Builder environment supports Linux.
        if re.search(
            r"(?<!\w)(android|iphone|ipad|ios|windows|macos)"
            r"(?!\w)",
            request,
            re.I,
        ):
            raise ApplicationRoutingError(
                "Requested target platform is not verified "
                "for this Builder."
            )

        if not matches:
            generic_matches = tuple(
                signal
                for signal in generic_signals
                if self._matches(request, signal)
            )

            if default_template_id is not None and generic_matches:
                definition = registered[default_template_id]
                if 'linux' not in definition.platforms:
                    raise ApplicationRoutingError(
                        'Default application template is not enabled for Linux.'
                    )
                coverage = self._enforce_capabilities(
                    required_capabilities,
                    definition.capabilities,
                    default_template_id,
                )

                return RoutingDecision(
                    template_id=default_template_id,
                    matched_signals=generic_matches,
                    candidates=(default_template_id,),
                    strategy='deterministic-default-manifest-v1',
                    architecture=coverage,
                )

            if required_capabilities:
                try:
                    coverage = self.architecture_selector.evaluate(
                        required_capabilities,
                        platform="linux",
                    )
                except ArchitectureSelectionError as exc:
                    raise ApplicationRoutingError(
                        str(exc)
                    ) from exc

                if coverage.missing_capabilities:
                    reason = (
                        "No registered template satisfies mandatory "
                        "capabilities: "
                        + ", ".join(coverage.missing_capabilities)
                    )
                else:
                    reason = (
                        "No registered route or verified architecture "
                        "integration contract satisfies mandatory "
                        "capabilities."
                    )

                raise ApplicationRoutingError(
                    reason,
                    architecture=coverage,
                )

            raise RequirementsNotIdentifiedError(
                "Application requirements do not identify "
                "a supported generation capability."
            )

        if len(matches) != 1:
            raise MultipleRoutesMatchedError(
                "Application requirements match multiple "
                "capabilities. Specify the intended target.",
                candidates=tuple(sorted(matches)),
                required_capabilities=tuple(required_capabilities),
            )

        template_id, signals = next(iter(matches.items()))
        definition = registered[template_id]

        if "linux" not in definition.platforms:
            raise ApplicationRoutingError(
                "Selected template is not enabled for Linux."
            )

        coverage = self._enforce_capabilities(
            required_capabilities,
            definition.capabilities,
            template_id,
        )

        return RoutingDecision(
            template_id=template_id,
            matched_signals=signals,
            candidates=tuple(sorted(matches)),
            architecture=coverage,
        )

    def decide_from_analysis(
        self,
        *,
        template_id: str,
        required_capabilities: tuple[str, ...],
        candidates: tuple[str, ...],
    ) -> RoutingDecision:
        """Apply the same checks as deterministic routing to a template
        chosen by requirement analysis. Raises ApplicationRoutingError
        unless the template is registered, eligible for the verified
        platform and covers every required capability on its own."""

        registered = self.catalog.discover()

        if template_id not in registered or template_id not in candidates:
            raise ApplicationRoutingError(
                "Requirement analysis selected a template that is "
                "not a registered candidate."
            )

        definition = registered[template_id]

        if "linux" not in definition.platforms:
            raise ApplicationRoutingError(
                "Selected template is not enabled for Linux."
            )

        coverage = self._enforce_capabilities(
            tuple(required_capabilities),
            definition.capabilities,
            template_id,
        )

        return RoutingDecision(
            template_id=template_id,
            matched_signals=(),
            candidates=tuple(candidates),
            strategy="model-requirement-analysis-v1",
            architecture=coverage,
        )
