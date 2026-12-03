from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from collections.abc import Iterable

from engine.application_generation.template_catalog import (
    ApplicationTemplateCatalog,
)


class ArchitectureSelectionError(RuntimeError):
    pass


@dataclass(frozen=True)
class ArchitectureCoverage:
    required_capabilities: tuple[str, ...]
    selected_template_ids: tuple[str, ...]
    declared_capabilities: tuple[str, ...]
    missing_capabilities: tuple[str, ...]
    standalone_candidate: bool
    execution_verified: bool = False


class ApplicationArchitectureSelector:
    """
    Evaluate actual registered template capabilities.

    Multiple templates may collectively declare coverage.
    This does not prove they can be integrated or executed
    as one application.

    Runtime and service verification remain separate.
    """

    def __init__(
        self,
        catalog: ApplicationTemplateCatalog,
    ) -> None:
        self.catalog = catalog

    def evaluate(
        self,
        required_capabilities: Iterable[str],
        *,
        platform: str = "linux",
        preferred_template_id: str | None = None,
    ) -> ArchitectureCoverage:
        raw = tuple(required_capabilities)

        if any(
            not isinstance(value, str)
            or not value.strip()
            for value in raw
        ):
            raise ArchitectureSelectionError(
                "Invalid required capability."
            )

        if not isinstance(platform, str) or not platform:
            raise ArchitectureSelectionError(
                "Invalid target platform."
            )

        required = set(raw)
        templates = self.catalog.discover()

        eligible = {
            template_id: definition
            for template_id, definition in templates.items()
            if platform in definition.platforms
        }

        selected: list[str] = []
        uncovered = set(required)

        if preferred_template_id is not None:
            if preferred_template_id not in eligible:
                raise ArchitectureSelectionError(
                    "Preferred template is not registered "
                    "for the requested platform."
                )

            selected.append(preferred_template_id)
            uncovered.difference_update(
                eligible[preferred_template_id].capabilities
            )

        while uncovered:
            candidates = []

            for template_id, definition in eligible.items():
                if template_id in selected:
                    continue

                coverage = uncovered.intersection(
                    definition.capabilities
                )

                if coverage:
                    candidates.append(
                        (len(coverage), template_id)
                    )

            if not candidates:
                break

            # Deterministic highest coverage, then identifier.
            candidates.sort(
                key=lambda value: (-value[0], value[1])
            )

            chosen = candidates[0][1]
            selected.append(chosen)

            uncovered.difference_update(
                eligible[chosen].capabilities
            )

        declared = set()

        for template_id in selected:
            declared.update(
                eligible[template_id].capabilities
            )

        missing = tuple(sorted(required - declared))

        # A standalone candidate needs no cross-template
        # integration contract. It still needs execution tests.
        standalone = (
            len(selected) == 1
            and not missing
        )

        return ArchitectureCoverage(
            required_capabilities=tuple(sorted(required)),
            selected_template_ids=tuple(selected),
            declared_capabilities=tuple(sorted(declared)),
            missing_capabilities=missing,
            standalone_candidate=standalone,
            execution_verified=False,
        )
