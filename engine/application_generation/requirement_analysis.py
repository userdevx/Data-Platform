"""Requirement analysis for the Builder.

Deterministic routing runs first and is unchanged. Only when it cannot
decide (no registered phrase matched, or several routes matched) does
the Builder ask a registered local model to read the requirements. The
model may choose only among registered templates and registered
capability identifiers; Ollama constrains its answer to a JSON schema.
DataWorc then validates the answer deterministically with the same
checks as deterministic routing. Anything else is refused with the
specific reason. Nothing is routed to a default silently.

Every analysis is recorded as one Data Engine record (category
application_generation, data_type requirement_analysis) in its own
evidence store under var/application-generation/: candidate models,
filtering, ranking, the selected model, the exact request sent, the
model's raw answer, every call attempt with the runtime's own error text,
validation and the outcome.

A call that the runtime fails with a configured HTTP status (for example
Ollama's "timed out waiting for llama-server to start" while loading the
model) is retried up to the configured number of attempts. Other errors
are not retried.

Settings, prompt text and limits live in
config/application_generation/requirement_analysis.json.
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from engine.application_generation.request_router import (
    ApplicationRequestRouter,
    ApplicationRoutingError,
    MultipleRoutesMatchedError,
    RequirementsNotIdentifiedError,
    RoutingDecision,
)
from engine.data_engine.record_writer import DataEngineRecordWriter
from engine.query import QueryService
from engine.storage.json_backend import LocalJsonStorageBackend
from services.visual_model.provider_configuration import load_visual_model_registry_configuration
from services.visual_model.provider_contracts import ModelStatus
from services.visual_model.providers.ollama_visual_adapter import OllamaVisualProvider

# Requirement analysis talks to the local Ollama runtime only; the
# runtime's own catalog decides which registered models are installed.
LOCAL_RUNTIME_ADAPTER = "ollama"
CONFIG_RELATIVE_PATH = Path("config/application_generation/requirement_analysis.json")
REFUSAL_TEMPLATE = "none"
# The desktop bridge adds the whole analysis budget (every attempt plus the
# waits between them) to the Builder deadline and caps it at this value.
MAX_TOTAL_SECONDS = 1200
MAX_ERROR_CHARACTERS = 2000
TRIGGERS = {
    RequirementsNotIdentifiedError: "requirements_not_identified",
    MultipleRoutesMatchedError: "multiple_routes_matched",
}


class RequirementAnalysisError(ApplicationRoutingError):
    pass


class ModelCallError(RuntimeError):
    """The local model runtime answered with an HTTP error status."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


def post_json(
    *,
    method: str,
    url: str,
    timeout_seconds: int,
    headers: dict[str, str],
    payload: dict[str, Any],
) -> dict[str, Any]:
    """POST JSON to the local runtime and keep its error text on failure."""
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json", **dict(headers)},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")[:MAX_ERROR_CHARACTERS]
        raise ModelCallError(error.code, body) from error


@dataclass(frozen=True)
class AnalysisSettings:
    triggers: frozenset[str]
    model_registry: Path
    required_model_capability: str
    processing_location: str
    request: dict[str, Any]
    max_reason_characters: int
    evidence_directory: Path
    instructions: str
    trigger_descriptions: dict[str, str]
    max_attempts: int
    retry_on_http_status: frozenset[int]
    delay_seconds: int


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RequirementAnalysisError(message)


def load_settings(project_root: Path) -> AnalysisSettings | None:
    """Return None when requirement analysis is disabled in config."""
    path = Path(project_root) / CONFIG_RELATIVE_PATH
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RequirementAnalysisError(f"Requirement analysis configuration unavailable: {path}") from error
    _require(isinstance(document, dict) and document.get("schema_version") == 1,
             "Unsupported requirement analysis configuration.")
    _require(isinstance(document.get("enabled"), bool), "requirement analysis 'enabled' must be true or false.")
    if not document["enabled"]:
        return None
    triggers = document.get("triggers")
    _require(isinstance(triggers, list) and bool(triggers) and set(triggers) <= set(TRIGGERS.values()),
             "Invalid requirement analysis triggers.")
    request = document.get("request")
    _require(isinstance(request, dict), "Requirement analysis 'request' settings are required.")
    for key, kind in (("temperature", (int, float)), ("seed", int), ("num_ctx", int), ("num_predict", int),
                      ("think", bool), ("keep_alive", str), ("timeout_seconds", int)):
        _require(isinstance(request.get(key), kind) and not (kind is int and isinstance(request.get(key), bool)),
                 f"Invalid requirement analysis request setting: {key}")
    _require(request["timeout_seconds"] > 0 and request["num_predict"] > 0 and request["num_ctx"] > 0,
             "Requirement analysis limits must be positive.")
    retry = document.get("retry")
    _require(isinstance(retry, dict), "Requirement analysis 'retry' settings are required.")
    max_attempts = retry.get("max_attempts")
    delay_seconds = retry.get("delay_seconds")
    statuses = retry.get("retry_on_http_status")
    _require(type(max_attempts) is int and max_attempts >= 1, "retry.max_attempts must be an integer of at least 1.")
    _require(type(delay_seconds) is int and delay_seconds >= 0, "retry.delay_seconds must be a non-negative integer.")
    _require(isinstance(statuses, list) and all(type(code) is int and 500 <= code <= 599 for code in statuses),
             "retry.retry_on_http_status must list HTTP 5xx status codes.")
    # Every attempt may use the full timeout; the desktop bridge allows the
    # same total, so both sides agree on the time the analysis may take.
    total = request["timeout_seconds"] * max_attempts + delay_seconds * (max_attempts - 1)
    _require(total <= MAX_TOTAL_SECONDS,
             f"Requirement analysis time budget ({total}s for all attempts) must not exceed {MAX_TOTAL_SECONDS}s.")
    instructions = document.get("instructions")
    _require(isinstance(instructions, list) and all(isinstance(line, str) for line in instructions) and bool(instructions),
             "Requirement analysis instructions must be a list of strings.")
    descriptions = document.get("trigger_descriptions")
    _require(isinstance(descriptions, dict) and set(triggers) <= set(descriptions)
             and all(isinstance(v, str) and v.strip() for v in descriptions.values()),
             "Every trigger needs a description.")
    reason_limit = document.get("max_reason_characters")
    _require(isinstance(reason_limit, int) and not isinstance(reason_limit, bool) and reason_limit > 0,
             "Invalid max_reason_characters.")
    for key in ("model_registry", "required_model_capability", "processing_location", "evidence_directory"):
        _require(isinstance(document.get(key), str) and bool(document[key].strip()), f"Invalid {key}.")
    root = Path(project_root).resolve()
    evidence_directory = (root / document["evidence_directory"]).resolve()
    _require(evidence_directory.is_relative_to(root), "Evidence directory escapes the project.")
    return AnalysisSettings(
        triggers=frozenset(triggers),
        model_registry=root / document["model_registry"],
        required_model_capability=document["required_model_capability"],
        processing_location=document["processing_location"],
        request=dict(request),
        max_reason_characters=reason_limit,
        evidence_directory=evidence_directory,
        instructions="\n".join(instructions),
        trigger_descriptions=dict(descriptions),
        max_attempts=max_attempts,
        retry_on_http_status=frozenset(statuses),
        delay_seconds=delay_seconds,
    )


def _response_schema(template_ids: list[str], capability_ids: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "decision": {"type": "string", "enum": ["select", "refuse"]},
            "template_id": {"type": "string", "enum": [*template_ids, REFUSAL_TEMPLATE]},
            "required_capabilities": {"type": "array", "items": {"type": "string", "enum": capability_ids}},
            "reason": {"type": "string"},
        },
        "required": ["decision", "template_id", "required_capabilities", "reason"],
    }


def _digest(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class RequirementAnalyzer:
    def __init__(
        self,
        project_root: Path,
        settings: AnalysisSettings,
        *,
        transport: Callable[..., dict[str, Any]] = post_json,
        model_discovery: Callable[[AnalysisSettings], tuple[Any, list[dict[str, Any]], dict[str, Any]]] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.project_root = Path(project_root).resolve()
        self.settings = settings
        self._transport = transport
        self._discover = model_discovery or self._discover_models
        self._sleep = sleep

    @classmethod
    def from_project(cls, project_root: Path) -> "RequirementAnalyzer | None":
        settings = load_settings(project_root)
        return None if settings is None else cls(project_root, settings)

    # ----- model candidates: retrieval, filtering, ranking, selection -----
    def _discover_models(self, settings: AnalysisSettings):
        configuration = load_visual_model_registry_configuration(settings.model_registry)
        candidates: list[dict[str, Any]] = []
        providers: dict[str, Any] = {}
        for order, provider in enumerate(configuration.providers):
            providers[provider.provider_id] = provider
            discovered = {}
            discovery_error = None
            if provider.enabled and provider.adapter_type == LOCAL_RUNTIME_ADAPTER:
                try:
                    discovered = {m.model_id: m for m in OllamaVisualProvider(provider).discover_models()}
                except Exception as error:  # recorded; the provider is filtered out below
                    discovery_error = f"{type(error).__name__}: {error}"
            for position, model in enumerate(provider.models):
                runtime = discovered.get(model.model_id)
                reasons = []
                if not provider.enabled:
                    reasons.append("provider disabled")
                if discovery_error:
                    reasons.append(f"runtime discovery failed ({discovery_error})")
                if str(provider.processing_location) != settings.processing_location:
                    reasons.append(f"processing location is {provider.processing_location}")
                if provider.adapter_type != LOCAL_RUNTIME_ADAPTER:
                    reasons.append(f"adapter {provider.adapter_type} is not {LOCAL_RUNTIME_ADAPTER}")
                if not model.enabled:
                    reasons.append("model disabled")
                if settings.required_model_capability not in model.capabilities:
                    reasons.append(f"lacks capability {settings.required_model_capability}")
                if runtime is None or runtime.status is not ModelStatus.AVAILABLE:
                    reasons.append("not installed in the local runtime")
                candidates.append({
                    "provider_id": provider.provider_id,
                    "model_id": model.model_id,
                    "capabilities": sorted(model.capabilities),
                    "priority": model.priority,
                    "registry_order": [order, position],
                    "eligible": not reasons,
                    "filtered_out_because": reasons,
                })
        eligible = [c for c in candidates if c["eligible"]]
        ranked = sorted(eligible, key=lambda c: (-c["priority"], c["registry_order"]))
        if not ranked:
            return None, candidates, {}
        chosen = ranked[0]
        return providers[chosen["provider_id"]], candidates, {
            "ranked": [f'{c["provider_id"]}/{c["model_id"]}' for c in ranked],
            "selected": chosen,
        }

    # ----- prompt -----
    def _capability_catalog(self, router: ApplicationRequestRouter, templates: dict) -> list[tuple[str, str]]:
        document = json.loads(router.capability_resolver.registry_path.read_text(encoding="utf-8"))
        described = {rule["id"]: "examples: " + ", ".join(rule["signals"]) for rule in document["required_capabilities"]}
        for definition in templates.values():
            for capability in definition.capabilities:
                described.setdefault(capability, f"provided by template {definition.template_id}")
        return sorted(described.items())

    def analyze(
        self,
        request: str,
        *,
        router: ApplicationRequestRouter,
        unresolved: ApplicationRoutingError,
    ) -> tuple[RoutingDecision, dict[str, Any]]:
        trigger = next((name for kind, name in TRIGGERS.items() if isinstance(unresolved, kind)), None)
        if trigger is None or trigger not in self.settings.triggers:
            raise unresolved

        analysis_id = "analysis-" + uuid4().hex
        self.settings.evidence_directory.mkdir(parents=True, exist_ok=True)
        evidence_path = self.settings.evidence_directory / f".{analysis_id}.evidence.json"
        evidence: dict[str, Any] = {
            "analysis_id": analysis_id,
            "request_sha256": _digest(request),
            "trigger": trigger,
            "deterministic_routing_error": str(unresolved),
            "outcome": "failed",
        }
        try:
            registered = router.catalog.discover()
            eligible = {tid: d for tid, d in registered.items() if "linux" in d.platforms}
            if isinstance(unresolved, MultipleRoutesMatchedError):
                candidates = [tid for tid in unresolved.candidates if tid in eligible]
                deterministic_required = tuple(unresolved.required_capabilities)
            else:
                candidates = sorted(eligible)
                deterministic_required = ()
            _require(bool(candidates), "No registered template is eligible for requirement analysis.")
            capability_catalog = self._capability_catalog(router, {t: eligible[t] for t in candidates})
            capability_ids = [cid for cid, _ in capability_catalog]
            evidence.update(candidate_templates=candidates, deterministic_required_capabilities=list(deterministic_required))

            provider, model_candidates, selection = self._discover(self.settings)
            evidence["model_candidates"] = model_candidates
            evidence["model_ranking"] = selection.get("ranked", [])
            _require(provider is not None,
                     "No registered local model with capability "
                     f"'{self.settings.required_model_capability}' is installed and enabled for requirement analysis.")
            model_id = selection["selected"]["model_id"]
            evidence["selected_model"] = selection["selected"]

            templates_text = "\n".join(
                f"- {tid}: {eligible[tid].display_name}; category {eligible[tid].category}; "
                f"language {eligible[tid].language}; framework {eligible[tid].framework or 'none'}; "
                f"capabilities {', '.join(eligible[tid].capabilities)}"
                for tid in candidates
            )
            capabilities_text = "\n".join(f"- {cid}: {text}" for cid, text in capability_catalog)
            trigger_text = self.settings.trigger_descriptions[trigger].replace("{candidates}", ", ".join(candidates))
            prompt = (
                self.settings.instructions
                .replace("{templates}", templates_text)
                .replace("{capabilities}", capabilities_text)
                .replace("{trigger}", trigger_text)
                .replace("{request}", request.strip())
            )
            schema = _response_schema(candidates, capability_ids)
            options = self.settings.request
            payload = {
                "model": model_id,
                "stream": False,
                "think": options["think"],
                "keep_alive": options["keep_alive"],
                "format": schema,
                "messages": [{"role": "user", "content": prompt}],
                "options": {
                    "temperature": options["temperature"],
                    "seed": options["seed"],
                    "num_ctx": options["num_ctx"],
                    "num_predict": options["num_predict"],
                },
            }
            url = f"{provider.endpoint}/api/chat"
            evidence["tool_call"] = {
                "endpoint": url,
                "model": model_id,
                "options": payload["options"],
                "think": payload["think"],
                "prompt": prompt,
                "prompt_sha256": _digest(prompt),
                "response_schema": schema,
            }
            response = self._call_model(url, provider.headers, payload, evidence)
            message = response.get("message") if isinstance(response, dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            evidence["tool_result"] = {
                "content": content,
                "done_reason": response.get("done_reason") if isinstance(response, dict) else None,
                "eval_count": response.get("eval_count") if isinstance(response, dict) else None,
                "prompt_eval_count": response.get("prompt_eval_count") if isinstance(response, dict) else None,
                "total_duration_ns": response.get("total_duration") if isinstance(response, dict) else None,
            }
            answer = self._validate(content, candidates, capability_ids)
            evidence["validation"] = {"passed": True, "answer": answer}

            if answer["decision"] == "refuse":
                evidence["outcome"] = "refused"
                raise RequirementAnalysisError(
                    f"Requirement analysis by {model_id} found no registered application architecture "
                    f"for these requirements: {answer['reason']}"
                )

            required = tuple(sorted(set(deterministic_required) | set(answer["required_capabilities"])))
            try:
                decision = router.decide_from_analysis(
                    template_id=answer["template_id"],
                    required_capabilities=required,
                    candidates=tuple(candidates),
                )
            except ApplicationRoutingError as error:
                evidence["outcome"] = "refused"
                raise RequirementAnalysisError(
                    f"Requirement analysis by {model_id} chose {answer['template_id']}, which DataWorc refused: {error}"
                ) from error

            evidence["outcome"] = "selected"
            evidence["decision"] = {
                "template_id": decision.template_id,
                "required_capabilities": list(required),
                "strategy": decision.strategy,
                "reason": answer["reason"],
            }
            summary = {
                "analysis_id": analysis_id,
                "model": model_id,
                "template_id": decision.template_id,
                "required_capabilities": list(required),
                "reason": answer["reason"],
                "evidence_path": str(evidence_path),
            }
            return decision, summary
        except RequirementAnalysisError as error:
            evidence["error"] = str(error)
            raise
        except ApplicationRoutingError as error:
            evidence["error"] = str(error)
            raise RequirementAnalysisError(str(error)) from error
        except Exception as error:
            evidence["error"] = f"{type(error).__name__}: {error}"
            raise RequirementAnalysisError(f"Requirement analysis failed: {type(error).__name__}: {error}") from error
        finally:
            DataEngineRecordWriter(
                query_service=QueryService(LocalJsonStorageBackend(str(evidence_path)))
            ).write(
                source="application_generation",
                category="application_generation",
                data_type="requirement_analysis",
                value=evidence,
                unit="record",
            )

    def _call_model(self, url: str, headers: Any, payload: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
        """Call the runtime, retrying only the configured HTTP statuses.
        Every attempt is recorded in evidence["tool_attempts"]."""
        attempts: list[dict[str, Any]] = []
        evidence["tool_attempts"] = attempts
        for attempt in range(1, self.settings.max_attempts + 1):
            started = time.monotonic()
            try:
                response = self._transport(
                    method="POST",
                    url=url,
                    timeout_seconds=self.settings.request["timeout_seconds"],
                    headers=headers,
                    payload=payload,
                )
            except ModelCallError as error:
                attempts.append({"attempt": attempt, "status": error.status, "error": error.body,
                                 "seconds": round(time.monotonic() - started, 1)})
                if error.status not in self.settings.retry_on_http_status or attempt == self.settings.max_attempts:
                    raise RequirementAnalysisError(
                        f"The local model runtime returned HTTP {error.status} after {attempt} attempt(s): "
                        f"{error.body[:400]}"
                    ) from error
                self._sleep(self.settings.delay_seconds)
                continue
            except Exception as error:
                attempts.append({"attempt": attempt, "status": None, "error": f"{type(error).__name__}: {error}",
                                 "seconds": round(time.monotonic() - started, 1)})
                raise
            attempts.append({"attempt": attempt, "status": "ok", "seconds": round(time.monotonic() - started, 1)})
            return response
        raise RequirementAnalysisError("No model call was attempted.")

    def _validate(self, content: Any, candidates: list[str], capability_ids: list[str]) -> dict[str, Any]:
        _require(isinstance(content, str) and bool(content.strip()), "The model returned no answer.")
        try:
            answer = json.loads(content)
        except ValueError as error:
            raise RequirementAnalysisError("The model answer is not valid JSON.") from error
        _require(isinstance(answer, dict), "The model answer must be a JSON object.")
        _require(set(answer) == {"decision", "template_id", "required_capabilities", "reason"},
                 f"The model answer has unexpected fields: {sorted(answer)}")
        decision = answer["decision"]
        template_id = answer["template_id"]
        capabilities = answer["required_capabilities"]
        reason = answer["reason"]
        _require(decision in ("select", "refuse"), "The model answer has an invalid decision.")
        _require(isinstance(reason, str) and bool(reason.strip()), "The model answer has no reason.")
        _require(isinstance(capabilities, list) and all(isinstance(c, str) for c in capabilities),
                 "The model answer has invalid capabilities.")
        unknown = sorted(set(capabilities) - set(capability_ids))
        _require(not unknown, f"The model named unregistered capabilities: {unknown}")
        if decision == "select":
            _require(template_id in candidates, f"The model selected an unregistered template: {template_id!r}")
        else:
            _require(template_id == REFUSAL_TEMPLATE, "A refusal must use template_id 'none'.")
        return {
            "decision": decision,
            "template_id": template_id,
            "required_capabilities": sorted(set(capabilities)),
            "reason": " ".join(reason.split())[: self.settings.max_reason_characters],
        }
