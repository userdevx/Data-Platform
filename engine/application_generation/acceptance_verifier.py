from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "browser", "build", "by",
    "called", "create", "for", "from", "html", "html5", "in", "interactive",
    "into", "is", "it", "make", "named", "of", "on", "or", "page", "please",
    "responsive", "simple", "such", "that", "the", "this", "to", "using",
    "various", "web", "webapp", "website", "with", "you", "your",
}

_REALTIME_SIMULATION_TERMS = {
    "2d", "3d", "animation", "arcade", "arena", "canvas", "combat",
    "enemies", "enemy", "game", "platformer", "player", "players",
    "side-scrolling", "simulation", "simulator", "sprite", "sprites",
}


def derive_acceptance_specification(request: str) -> dict[str, Any]:
    """Derive executable behavioral checks from the natural-language request."""
    tokens = re.findall(r"[a-zA-Z0-9][a-zA-Z0-9_-]{2,}", request.lower())
    domain_terms: list[str] = []
    for tok in tokens:
        if tok not in _STOPWORDS and tok not in domain_terms:
            domain_terms.append(tok)

    requires_realtime_progression = any(
        tok in _REALTIME_SIMULATION_TERMS for tok in tokens
    )
    return {
        "domain_terms": domain_terms[:64],
        "requires_realtime_progression": requires_realtime_progression,
        "min_rendered_terms": min(2, len(domain_terms)),
    }


def verify_requirements_acceptance(
    *,
    workspace: Path,
    request: str,
    entry_file: str = "index.html",
    timeout_ms: int = 15_000,
) -> dict[str, Any]:
    """Execute requirements-derived behavioral acceptance tests in headless Chromium."""
    from playwright.sync_api import sync_playwright

    execution_id = str(uuid4())
    started = time.monotonic()
    target_html = (workspace / entry_file).resolve()
    spec = derive_acceptance_specification(request)

    if not target_html.is_file():
        return {
            "execution_id": execution_id,
            "stage": "requirements_acceptance",
            "success": False,
            "error": f"Entry HTML file missing: {entry_file}",
            "spec": spec,
            "matched_terms": [],
            "state_progressed": False,
            "duration_seconds": 0.0,
        }

    chrome_bin = os.environ.get("CHROMIUM_BIN", "/usr/bin/google-chrome-stable")
    js_errors: list[str] = []
    matched_terms: list[str] = []
    state_progressed = False
    error_detail: str | None = None

    try:
        with sync_playwright() as p:
            launch_kwargs: dict[str, Any] = {"headless": True}
            if Path(chrome_bin).is_file():
                launch_kwargs["executable_path"] = chrome_bin

            browser = p.chromium.launch(**launch_kwargs)
            try:
                context = browser.new_context(offline=True)
                page = context.new_page()
                page.set_default_timeout(timeout_ms)

                page.on("pageerror", lambda err: js_errors.append(str(err)))
                page.on(
                    "console",
                    lambda msg: js_errors.append(msg.text)
                    if msg.type == "error"
                    else None,
                )

                page.goto(target_html.as_uri(), wait_until="load")
                page.wait_for_timeout(150)

                # Capture initial rendered state snapshot
                initial_snapshot = page.evaluate(
                    """() => {
                        const bodyText = (document.body.innerText || "").trim();
                        const canvases = Array.from(document.querySelectorAll("canvas"));
                        const canvasSignatures = canvases.map(c => {
                            if (c.width <= 0 || c.height <= 0) return "";
                            try { return c.toDataURL(); } catch (e) { return ""; }
                        });
                        return { bodyText, canvasSignatures };
                    }"""
                )

                # Exercise primary start/action buttons and interactive inputs
                all_action_buttons = page.locator(
                    "button:visible, input[type='button']:visible, input[type='submit']:visible"
                )
                start_buttons = all_action_buttons.filter(
                    has_text=re.compile(
                        r"start|play|launch|begin|enter|add|create|submit|calculate|run|post|send",
                        re.I,
                    )
                )
                action_btn = start_buttons.first if start_buttons.count() > 0 else (
                    all_action_buttons.first if all_action_buttons.count() > 0 else None
                )
                if action_btn is not None and action_btn.is_enabled():
                    action_btn.click()
                    page.wait_for_timeout(120)
                    after_first_click = (page.locator("body").inner_text() or "").strip()
                    if after_first_click == initial_snapshot["bodyText"]:
                        text_inputs = page.locator(
                            "input[type='text']:visible, input:not([type]):visible, textarea:visible"
                        )
                        for idx in range(min(text_inputs.count(), 3)):
                            inp = text_inputs.nth(idx)
                            if inp.is_enabled():
                                inp.fill(f"Sample Entry {idx + 1}")
                        if action_btn.is_enabled():
                            action_btn.click()
                            page.wait_for_timeout(120)

                # Exercise keyboard controls for interactive simulations/games
                if spec["requires_realtime_progression"]:
                    for key in ("ArrowRight", "ArrowUp", "Space"):
                        page.keyboard.down(key)
                        page.wait_for_timeout(90)
                        page.keyboard.up(key)

                # Sample state across two animation frames to verify active progression
                progressed_snapshot = page.evaluate(
                    """() => new Promise(resolve => {
                        const capture = () => {
                            const bodyText = (document.body.innerText || "").trim();
                            const canvases = Array.from(document.querySelectorAll("canvas"));
                            const canvasSignatures = canvases.map(c => {
                                if (c.width <= 0 || c.height <= 0) return "";
                                try { return c.toDataURL(); } catch (e) { return ""; }
                            });
                            return { bodyText, canvasSignatures };
                        };
                        const first = capture();
                        requestAnimationFrame(() => {
                            requestAnimationFrame(() => {
                                const second = capture();
                                resolve({ first, second });
                            });
                        });
                    })"""
                )

                first = progressed_snapshot["first"]
                second = progressed_snapshot["second"]

                # Evaluate requirement-term coverage in visible UI and active script logic (excluding meta tags)
                script_corpus = page.evaluate(
                    """() => Array.from(document.querySelectorAll("script"))
                        .map(s => s.textContent || "")
                        .join(" ")"""
                ).lower()
                # Include authorized local external JavaScript.
                # Script textContent alone excludes scripts loaded with src.
                from urllib.parse import urlsplit

                external_scripts = page.locator("script[src]").evaluate_all(
                    "(elements) => elements.map(element => element.getAttribute('src'))"
                )
                external_parts = []

                for reference in external_scripts:
                    if not isinstance(reference, str) or not reference:
                        raise ValueError("Invalid external script reference.")

                    parsed = urlsplit(reference)

                    if (
                        parsed.scheme
                        or parsed.netloc
                        or parsed.query
                        or parsed.fragment
                        or not parsed.path
                        or parsed.path.startswith("/")
                        or any(
                            part in ("", ".", "..")
                            for part in parsed.path.split("/")
                        )
                        or not parsed.path.endswith(".js")
                        or "\\\\" in parsed.path
                    ):
                        raise ValueError(
                            "External script is not an authorized local JavaScript path."
                        )

                    candidate = workspace / parsed.path

                    if (
                        candidate.is_symlink()
                        or not candidate.is_file()
                        or not candidate.resolve().is_relative_to(
                            workspace.resolve()
                        )
                        or candidate.stat().st_size > 4 * 1024 * 1024
                    ):
                        raise ValueError(
                            "External JavaScript source is missing or unsafe."
                        )

                    external_parts.append(
                        candidate.read_text(encoding="utf-8").lower()
                    )

                observable_corpus = " ".join(
                    [
                        second["bodyText"].lower(),
                        script_corpus,
                        *external_parts,
                    ]
                )
                matched_terms = [
                    term for term in spec["domain_terms"] if term in observable_corpus
                ]

                canvas_animated = any(
                    first_sig != second_sig and bool(second_sig)
                    for first_sig, second_sig in zip(
                        first["canvasSignatures"], second["canvasSignatures"]
                    )
                )

                dom_animated = (
                    second["bodyText"] != first["bodyText"]
                    and len(second["bodyText"]) > 0
                )

                dom_progressed = (
                    second["bodyText"] != initial_snapshot["bodyText"]
                    and len(second["bodyText"]) > 0
                )

                if spec["requires_realtime_progression"]:
                    state_progressed = canvas_animated or dom_animated
                else:
                    state_progressed = dom_progressed or canvas_animated

                if js_errors:
                    error_detail = f"Runtime JavaScript error(s) during acceptance run: {js_errors[:3]}"
                elif not state_progressed:
                    error_detail = (
                        "Generated application did not demonstrate active behavioral progression "
                        "in response to execution or user input."
                    )
                elif len(matched_terms) < spec["min_rendered_terms"]:
                    error_detail = (
                        "Generated application output does not reflect requested requirements "
                        f"(matched {len(matched_terms)}/{spec['min_rendered_terms']} expected terms)."
                    )
            finally:
                browser.close()
    except Exception as exc:
        error_detail = f"{type(exc).__name__}: {exc}"

    duration = round(time.monotonic() - started, 3)
    success = error_detail is None and len(js_errors) == 0 and state_progressed

    return {
        "execution_id": execution_id,
        "stage": "requirements_acceptance",
        "success": success,
        "error": error_detail,
        "spec": spec,
        "matched_terms": matched_terms,
        "state_progressed": state_progressed,
        "duration_seconds": duration,
    }
