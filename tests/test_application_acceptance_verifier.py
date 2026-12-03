from __future__ import annotations

from pathlib import Path

from engine.application_generation.acceptance_verifier import (
    derive_acceptance_specification,
    verify_requirements_acceptance,
)


def test_derive_acceptance_specification_extracts_terms_and_realtime_flag() -> None:
    spec = derive_acceptance_specification(
        "Create a web 2D side-scrolling platformer with players, enemies, and platforms"
    )
    assert spec["requires_realtime_progression"] is True
    assert "platformer" in spec["domain_terms"]
    assert "enemies" in spec["domain_terms"]


def test_acceptance_verifier_rejects_static_canvas_stub(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text(
        """<!doctype html>
        <html><body>
          <button id="start" onclick="document.getElementById('out').textContent='Ready'">Start</button>
          <div id="out"></div>
          <canvas id="c" width="320" height="240"></canvas>
          <script>
            const ctx = document.getElementById('c').getContext('2d');
            ctx.fillStyle = '#16a34a';
            ctx.fillRect(20, 20, 40, 40);
          </script>
        </body></html>""",
        encoding="utf-8",
    )

    result = verify_requirements_acceptance(
        workspace=tmp_path,
        request="Create a web 2D side-scrolling platformer with players, enemies, and platforms",
    )
    assert result["success"] is False
    assert result["state_progressed"] is False


def test_acceptance_verifier_passes_active_interactive_simulation(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text(
        """<!doctype html>
        <html><body>
          <button id="start">Start</button>
          <div id="hud">Players | Enemies | Platforms</div>
          <canvas id="game" width="320" height="240"></canvas>
          <script>
            const canvas = document.getElementById('game');
            const ctx = canvas.getContext('2d');
            let x = 10;
            let tick = 0;
            window.addEventListener('keydown', (e) => {
              if (e.key === 'ArrowRight') x += 12;
            });
            function frame() {
              tick += 1;
              ctx.clearRect(0, 0, canvas.width, canvas.height);
              ctx.fillStyle = '#22c55e';
              ctx.fillRect(x + (tick % 40), 150, 24, 24);
              requestAnimationFrame(frame);
            }
            document.getElementById('start').addEventListener('click', frame);
            frame();
          </script>
        </body></html>""",
        encoding="utf-8",
    )

    result = verify_requirements_acceptance(
        workspace=tmp_path,
        request="Create a web 2D side-scrolling platformer with players, enemies, and platforms",
    )
    assert result["success"] is True
    assert result["state_progressed"] is True
    assert "enemies" in result["matched_terms"]


def test_builder_fails_closed_when_coding_agent_returns_none(tmp_path: Path, monkeypatch: object) -> None:
    import pytest
    from engine.application_generation import agent_dispatcher
    from engine.application_generation.builder import (
        ApplicationBuildError,
        ApplicationBuilderService,
    )

    ROOT = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(agent_dispatcher, "dispatch_coding_agent", lambda **kwargs: None)

    service = ApplicationBuilderService(ROOT)
    with pytest.raises(ApplicationBuildError, match="did not execute"):
        service.build("Create a web calculator application")


def test_builder_repairs_incomplete_first_attempt_and_revalidates(monkeypatch) -> None:
    import json
    from engine.application_generation import agent_dispatcher
    from engine.application_generation.builder import ApplicationBuilderService

    root = Path(__file__).resolve().parents[1]
    calls: list[dict] = []

    def fake_dispatch(*, project_root: Path, workspace: Path, request: str, target_files: list[str], repair_feedback: str | None = None):
        calls.append({"repair_feedback": repair_feedback})
        target = workspace / target_files[0]
        if len(calls) == 1:
            # First pass: markup-only stub that fails gVisor script validation
            target.write_text(
                "<!doctype html><html><body><main id='app-root'><h1>Web Calculator</h1></main></body></html>",
                encoding="utf-8",
            )
        else:
            # Repair pass: interactive calculator application performing real arithmetic
            target.write_text(
                """<!doctype html>
                <html lang="en">
                <body>
                  <main id="app-root">
                    <h1>Web Calculator Application</h1>
                    <input id="operand-a" type="number" value="12" />
                    <select id="operator">
                      <option value="+">+</option>
                      <option value="-">-</option>
                      <option value="*">*</option>
                      <option value="/">/</option>
                    </select>
                    <input id="operand-b" type="number" value="8" />
                    <button id="calculate-btn" type="button">Calculate</button>
                    <div id="calc-result">Awaiting calculation</div>
                  </main>
                  <script>
                    function compute() {
                      const a = Number(document.getElementById('operand-a').value || 0);
                      const b = Number(document.getElementById('operand-b').value || 0);
                      const op = document.getElementById('operator').value;
                      let out = 0;
                      if (op === '+') out = a + b;
                      else if (op === '-') out = a - b;
                      else if (op === '*') out = a * b;
                      else if (op === '/') out = b !== 0 ? a / b : 0;
                      document.getElementById('calc-result').textContent = 'Result: ' + out;
                    }
                    document.getElementById('calculate-btn').addEventListener('click', compute);


                  </script>
                </body>
                </html>""",
                encoding="utf-8",
            )
        return {
            "agent_execution_success": True,
            "exit_code": 0,
            "edited_target_files": target_files,
        }

    monkeypatch.setattr(agent_dispatcher, "dispatch_coding_agent", fake_dispatch)

    result = ApplicationBuilderService(root).build("Create a web calculator application")
    assert result["success"] is True
    assert len(calls) == 2
    assert calls[0]["repair_feedback"] is None
    assert "Missing interactive UI elements" in (calls[1]["repair_feedback"] or "")
    assert result["acceptance_verification"]["success"] is True

    # Verify append-only evidence retained both attempt 0 (failed) and attempt 1 (passed)
    persisted = json.loads(Path(result["evidence_path"]).read_text(encoding="utf-8"))
    gen_records = [r for r in persisted if r["data_type"] == "generation_result"]
    test_records = [r for r in persisted if r["data_type"] == "test_result"]
    assert len(gen_records) == 2
    assert gen_records[0]["value"]["attempt"] == 0
    assert gen_records[1]["value"]["attempt"] == 1
    assert gen_records[0]["value"]["source_hashes"] != gen_records[1]["value"]["source_hashes"]
    assert len(test_records) == 2
    assert test_records[0]["value"]["success"] is False
    assert test_records[1]["value"]["success"] is True


def test_acceptance_verifier_includes_external_javascript_terms(
    tmp_path: Path,
) -> None:
    request = (
        "Create a complete offline web calculator using exactly "
        "three files: index.html, app.js, and styles.css. "
        "Provide two numeric inputs, an operator selector for "
        "addition, subtraction, multiplication, and division, "
        "and a Calculate button."
    )

    (tmp_path / "index.html").write_text(
        """<!doctype html>
        <html lang="en">
        <body>
          <main id="app-root">
            <h1>Calculator</h1>
            <input id="left" type="number" value="12">
            <input id="right" type="number" value="8">
            <select id="operator">
              <option value="+">+</option>
              <option value="-">-</option>
            </select>
            <button id="calculate">Calculate</button>
            <output id="result">Awaiting calculation</output>
          </main>
          <script src="app.js"></script>
        </body>
        </html>""",
        encoding="utf-8",
    )

    (tmp_path / "app.js").write_text(
        """const operator = document.getElementById('operator');
        const button = document.getElementById('calculate');
        const output = document.getElementById('result');

        button.addEventListener('click', function() {
            const left = Number(document.getElementById('left').value);
            const right = Number(document.getElementById('right').value);
            const result = operator.value === '+' ? left + right : left - right;
            output.textContent = 'Result: ' + result;
        });
        """,
        encoding="utf-8",
    )

    result = verify_requirements_acceptance(
        workspace=tmp_path,
        request=request,
    )

    assert result["success"] is True, result["error"]
    assert result["state_progressed"] is True
    assert "calculator" in result["matched_terms"]
    assert "operator" in result["matched_terms"]

    specification = derive_acceptance_specification(request)

    assert "operator" in specification["domain_terms"]
    assert "division" in specification["domain_terms"]
    assert specification["min_rendered_terms"] == 2
