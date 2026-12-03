from __future__ import annotations

import json
import re
from pathlib import Path


class CapabilityResolutionError(RuntimeError):
    pass


class ApplicationCapabilityResolver:
    """Resolve requirements from a versioned capability registry."""

    def __init__(self, registry_path: Path) -> None:
        self.registry_path = Path(registry_path)

    @staticmethod
    def _matches(request: str, signal: str) -> bool:
        expression = (
            r"(?<!\w)"
            + re.escape(signal).replace(r"\ ", r"\s+")
            + r"(?!\w)"
        )
        return re.search(expression, request, re.I) is not None

    def resolve(self, request: str) -> tuple[str, ...]:
        try:
            document = json.loads(
                self.registry_path.read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as exc:
            raise CapabilityResolutionError(
                "Capability registry unavailable or invalid."
            ) from exc

        if (
            not isinstance(document, dict)
            or document.get("schema_version") != 1
        ):
            raise CapabilityResolutionError(
                "Unsupported capability registry."
            )

        rules = document.get("required_capabilities")

        if not isinstance(rules, list) or not rules:
            raise CapabilityResolutionError(
                "Capability registry has no rules."
            )

        required = set()
        declared = set()

        for rule in rules:
            if not isinstance(rule, dict):
                raise CapabilityResolutionError(
                    "Invalid capability rule."
                )

            capability = rule.get("id")
            signals = rule.get("signals")

            if (
                not isinstance(capability, str)
                or re.fullmatch(
                    r"[a-z][a-z0-9-]{0,63}",
                    capability,
                ) is None
                or capability in declared
                or not isinstance(signals, list)
                or not signals
                or any(
                    not isinstance(signal, str)
                    or not signal.strip()
                    for signal in signals
                )
            ):
                raise CapabilityResolutionError(
                    "Invalid or duplicate capability rule."
                )

            declared.add(capability)

            if any(
                self._matches(request, signal)
                for signal in signals
            ):
                required.add(capability)

        return tuple(sorted(required))
