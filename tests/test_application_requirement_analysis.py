"""Deterministic checks of requirement analysis logic: configuration,
answer validation, routing checks and failure handling.

These tests never call a model and never stand in for one: no test here
produces or accepts a model decision. Acceptance of the analysis itself
runs separately against the real registered local model through Ollama.
"""

from __future__ import annotations

import dataclasses
import json
import threading
import types
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from engine.application_generation.builder import ApplicationBuilderService
from engine.application_generation.request_router import (
    ApplicationRoutingError,
    MultipleRoutesMatchedError,
    RequirementsNotIdentifiedError,
)
from engine.application_generation.requirement_analysis import (
    CONFIG_RELATIVE_PATH,
    ModelCallError,
    RequirementAnalysisError,
    RequirementAnalyzer,
    load_settings,
    post_json,
)
from engine.query import QueryService
from engine.storage.json_backend import LocalJsonStorageBackend

ROOT = Path(__file__).resolve().parents[1]
# Any text that matches no registered route, default or capability phrase.
# Asserted below, so a configuration change cannot silently invalidate it.
UNIDENTIFIED_REQUEST = "Build something"


@pytest.fixture()
def router():
    return ApplicationBuilderService(ROOT).router


@pytest.fixture()
def analyzer(tmp_path):
    settings = dataclasses.replace(load_settings(ROOT), evidence_directory=tmp_path / "evidence")
    return RequirementAnalyzer(ROOT, settings)


def _config_project(tmp_path, change):
    document = json.loads((ROOT / CONFIG_RELATIVE_PATH).read_text(encoding="utf-8"))
    change(document)
    target = tmp_path / CONFIG_RELATIVE_PATH
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(document), encoding="utf-8")
    return tmp_path


def test_unidentified_request_raises_the_typed_error(router):
    with pytest.raises(RequirementsNotIdentifiedError):
        router.route(UNIDENTIFIED_REQUEST)


def test_ambiguous_request_carries_its_candidates(router):
    with pytest.raises(MultipleRoutesMatchedError) as failure:
        router.route("Create a web desktop app")
    assert failure.value.candidates == ("python-desktop-basic", "web-basic")


def test_typed_errors_remain_routing_errors(router):
    with pytest.raises(ApplicationRoutingError):
        router.route("Build an inventory system")


def test_configuration_loads(analyzer):
    settings = analyzer.settings
    assert settings.triggers == {"requirements_not_identified", "multiple_routes_matched"}
    assert settings.required_model_capability == "text_generation"
    assert "{request}" in settings.instructions


def test_disabled_configuration_returns_none(tmp_path):
    project = _config_project(tmp_path, lambda d: d.update(enabled=False))
    assert load_settings(project) is None


@pytest.mark.parametrize("change, message", [
    (lambda d: d.update(schema_version=2), "Unsupported"),
    (lambda d: d.update(triggers=["anything"]), "triggers"),
    (lambda d: d["trigger_descriptions"].pop("multiple_routes_matched"), "description"),
    (lambda d: d["request"].update(num_predict=0), "positive"),
    (lambda d: d["request"].update(think="no"), "think"),
    (lambda d: d["request"].update(timeout_seconds=1201), "must not exceed"),
    (lambda d: d.update(evidence_directory="../outside"), "escapes"),
    (lambda d: d.pop("retry"), "'retry' settings are required"),
    (lambda d: d["retry"].update(max_attempts=0), "max_attempts"),
    (lambda d: d["retry"].update(delay_seconds=-1), "delay_seconds"),
    (lambda d: d["retry"].update(retry_on_http_status=[404]), "5xx"),
    (lambda d: d["retry"].update(max_attempts=3), "must not exceed"),
])
def test_invalid_configuration_fails_closed(tmp_path, change, message):
    with pytest.raises(RequirementAnalysisError, match=message):
        load_settings(_config_project(tmp_path, change))


def _answer(**fields):
    answer = {"decision": "select", "template_id": "web-basic", "required_capabilities": [], "reason": "A browser game."}
    answer.update(fields)
    return json.dumps(answer)


CANDIDATES = ["python-desktop-basic", "web-basic"]
CAPABILITIES = ["gui", "interactive-3d", "multiuser-access", "web-interface"]


def test_valid_answer_is_normalized(analyzer):
    result = analyzer._validate(_answer(required_capabilities=["web-interface", "web-interface"], reason="  two \n words "),
                                CANDIDATES, CAPABILITIES)
    assert result == {"decision": "select", "template_id": "web-basic",
                      "required_capabilities": ["web-interface"], "reason": "two words"}


@pytest.mark.parametrize("content, message", [
    ("", "no answer"),
    ("not json", "not valid JSON"),
    ("[]", "JSON object"),
    (_answer(extra=1), "unexpected fields"),
    (_answer(decision="maybe"), "invalid decision"),
    (_answer(reason=" "), "no reason"),
    (_answer(required_capabilities=["teleport"]), "unregistered capabilities"),
    (_answer(template_id="python-data-basic"), "unregistered template"),
    (_answer(decision="refuse", template_id="web-basic"), "template_id 'none'"),
])
def test_invalid_answers_are_refused(analyzer, content, message):
    with pytest.raises(RequirementAnalysisError, match=message):
        analyzer._validate(content, CANDIDATES, CAPABILITIES)


def test_reason_is_truncated_to_configured_length(analyzer):
    result = analyzer._validate(_answer(reason="x" * 5000), CANDIDATES, CAPABILITIES)
    assert len(result["reason"]) == analyzer.settings.max_reason_characters


def test_analysis_decision_uses_deterministic_checks(router):
    decision = router.decide_from_analysis(template_id="web-basic", required_capabilities=(), candidates=tuple(CANDIDATES))
    assert decision.template_id == "web-basic"
    assert decision.strategy == "model-requirement-analysis-v1"
    assert decision.architecture.standalone_candidate


@pytest.mark.parametrize("template_id, required, candidates, message", [
    ("python-data-basic", (), ("web-basic",), "not a registered candidate"),
    ("not-a-template", (), ("not-a-template",), "not a registered candidate"),
    ("web-basic", ("multiuser-access",), ("web-basic",), "missing mandatory capabilities"),
])
def test_analysis_decision_is_refused_when_checks_fail(router, template_id, required, candidates, message):
    with pytest.raises(ApplicationRoutingError, match=message):
        router.decide_from_analysis(template_id=template_id, required_capabilities=required, candidates=candidates)


def test_no_eligible_model_fails_closed_and_is_recorded(analyzer, router):
    filtered = [{"provider_id": "p", "model_id": "m", "eligible": False, "filtered_out_because": ["not installed"]}]
    analyzer._discover = lambda settings: (None, filtered, {})
    with pytest.raises(RequirementsNotIdentifiedError) as unresolved:
        router.route(UNIDENTIFIED_REQUEST)
    with pytest.raises(RequirementAnalysisError, match="No registered local model"):
        analyzer.analyze(UNIDENTIFIED_REQUEST, router=router, unresolved=unresolved.value)
    stores = list((analyzer.settings.evidence_directory).glob(".analysis-*.evidence.json"))
    assert len(stores) == 1
    (record,) = QueryService(LocalJsonStorageBackend(str(stores[0]))).get_all_records()
    assert record["data_type"] == "requirement_analysis"
    assert record["value"]["outcome"] == "failed"
    assert record["value"]["model_candidates"] == filtered
    assert "No registered local model" in record["value"]["error"]


def test_disabled_trigger_reraises_the_routing_error(analyzer, router):
    analyzer.settings = dataclasses.replace(analyzer.settings, triggers=frozenset({"multiple_routes_matched"}))
    with pytest.raises(RequirementsNotIdentifiedError) as unresolved:
        router.route(UNIDENTIFIED_REQUEST)
    with pytest.raises(RequirementsNotIdentifiedError):
        analyzer.analyze(UNIDENTIFIED_REQUEST, router=router, unresolved=unresolved.value)
    assert not analyzer.settings.evidence_directory.exists()


def test_builder_without_analysis_keeps_failing_closed(monkeypatch):
    monkeypatch.setattr(RequirementAnalyzer, "from_project", classmethod(lambda cls, root: None))
    with pytest.raises(RequirementsNotIdentifiedError):
        ApplicationBuilderService(ROOT).route_request(UNIDENTIFIED_REQUEST)


def test_deterministic_routes_never_reach_the_model(monkeypatch):
    def forbidden(cls, root):
        raise AssertionError("requirement analysis must not run when deterministic routing decides")
    monkeypatch.setattr(RequirementAnalyzer, "from_project", classmethod(forbidden))
    decision, analysis = ApplicationBuilderService(ROOT).route_request("Create a desktop app")
    assert decision.template_id == "python-desktop-basic" and analysis is None


# ----- runtime call failures (no model answer is produced or accepted here) -----

LOAD_FAILURE = '{"error":"timed out waiting for llama-server to start - "}'


def _failing_analyzer(analyzer, failure):
    provider = types.SimpleNamespace(endpoint="http://127.0.0.1:9", headers={})
    selected = {"provider_id": "local", "model_id": "registered-model", "capabilities": ["text_generation"]}
    analyzer._discover = lambda settings: (provider, [selected], {"ranked": ["local/registered-model"], "selected": selected})
    calls, waits = [], []

    def transport(**kwargs):
        calls.append(kwargs)
        raise failure

    analyzer._transport = transport
    analyzer._sleep = waits.append
    return calls, waits


def _only_record(analyzer):
    (store,) = analyzer.settings.evidence_directory.glob(".analysis-*.evidence.json")
    (record,) = QueryService(LocalJsonStorageBackend(str(store))).get_all_records()
    return record["value"]


def test_configured_status_is_retried_and_every_attempt_recorded(analyzer, router):
    calls, waits = _failing_analyzer(analyzer, ModelCallError(500, LOAD_FAILURE))
    with pytest.raises(RequirementsNotIdentifiedError) as unresolved:
        router.route(UNIDENTIFIED_REQUEST)
    with pytest.raises(RequirementAnalysisError, match="HTTP 500 after 2 attempt") as failure:
        analyzer.analyze(UNIDENTIFIED_REQUEST, router=router, unresolved=unresolved.value)
    assert "timed out waiting for llama-server" in str(failure.value)
    assert len(calls) == analyzer.settings.max_attempts == 2
    assert waits == [analyzer.settings.delay_seconds]
    value = _only_record(analyzer)
    assert value["outcome"] == "failed"
    assert [a["status"] for a in value["tool_attempts"]] == [500, 500]
    assert all(a["error"] == LOAD_FAILURE for a in value["tool_attempts"])
    assert "tool_result" not in value


def test_unconfigured_status_is_not_retried(analyzer, router):
    calls, waits = _failing_analyzer(analyzer, ModelCallError(400, '{"error":"invalid request"}'))
    with pytest.raises(RequirementsNotIdentifiedError) as unresolved:
        router.route(UNIDENTIFIED_REQUEST)
    with pytest.raises(RequirementAnalysisError, match="HTTP 400 after 1 attempt"):
        analyzer.analyze(UNIDENTIFIED_REQUEST, router=router, unresolved=unresolved.value)
    assert len(calls) == 1 and waits == []
    assert [a["status"] for a in _only_record(analyzer)["tool_attempts"]] == [400]


def test_unreachable_runtime_is_not_retried(analyzer, router):
    calls, waits = _failing_analyzer(analyzer, urllib.error.URLError("connection refused"))
    with pytest.raises(RequirementsNotIdentifiedError) as unresolved:
        router.route(UNIDENTIFIED_REQUEST)
    with pytest.raises(RequirementAnalysisError, match="connection refused"):
        analyzer.analyze(UNIDENTIFIED_REQUEST, router=router, unresolved=unresolved.value)
    assert len(calls) == 1 and waits == []
    (attempt,) = _only_record(analyzer)["tool_attempts"]
    assert attempt["status"] is None and "connection refused" in attempt["error"]


def test_post_json_keeps_the_runtime_error_text():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = LOAD_FAILURE.encode()
            self.send_response(500)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(ModelCallError) as failure:
            post_json(method="POST", url=f"http://127.0.0.1:{server.server_port}/api/chat",
                      timeout_seconds=10, headers={}, payload={"probe": True})
    finally:
        server.shutdown()
    assert failure.value.status == 500 and failure.value.body == LOAD_FAILURE
