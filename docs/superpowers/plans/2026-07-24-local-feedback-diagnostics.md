# Local Feedback Diagnostics Implementation Plan

> For agentic workers: use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

Goal: Reimplement the studio diagnostics preview and in-app feedback submission with structured allowlisted metadata, frozen snapshots, and offline regression coverage.

Architecture: Keep STUDIO_FEEDBACK_URL as the public /report URL and derive /api/report in the server. Put collection, bounded copying, section selection, and JSON serialization in a focused studio/diagnostics.py; the application receives a snapshot in POST and never recollects it. Adapt the existing rail UI with a dialog and a small feedback module.

Tech Stack: Python 3.11 standard library, existing http.server router, browser ES modules, existing unittest test runner.

---

### Task 1: Add failing structured-diagnostics tests

Files:
- Create: src/cutpoint_lab/studio/diagnostics.py
- Modify: tests/test_studio_app.py

- [ ] Step 1: Write failing tests for the data boundary. Add tests that import build_diagnostics, selected_diagnostics, and diagnostics_extra_json, then assert:

    def test_diagnostics_drop_log_message_and_keep_metadata(self):
        logging.getLogger("studio.test").warning(
            "字幕回显内容",
            extra={"diagnostic_code": "llm_invalid_output", "http_status": 502},
        )
        payload = build_diagnostics(
            started_at=time.time(),
            env_store=EnvStore(Path(tmp) / ".env"),
            api_vault_path=Path(tmp) / "vault.env",
        )
        serialized = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("字幕回显内容", serialized)
        self.assertEqual(payload["recent_errors"][-1]["code"], "llm_invalid_output")
        self.assertEqual(payload["recent_errors"][-1]["http_status"], 502)
        self.assertNotIn("message", payload["recent_errors"][-1])

    def test_selected_diagnostics_distinguishes_none_from_empty_list(self):
        snapshot = {
            "schema": "paper-edit-diagnostics/v1",
            "generated_at": "now",
            "product": {"version": "1"},
            "privacy": {},
        }
        self.assertIn("product", selected_diagnostics(snapshot, None))
        self.assertEqual(selected_diagnostics(snapshot, []), {})

    def test_diagnostics_json_is_valid_after_long_records(self):
        snapshot = {
            "schema": "paper-edit-diagnostics/v1",
            "generated_at": "now",
            "recent_errors": [{"code": "x" * 1000, "component": "y" * 1000}],
            "privacy": {},
        }
        encoded = diagnostics_extra_json(snapshot)
        self.assertEqual(json.loads(encoded)["recent_errors"][0]["code"], "x" * 80)

- [ ] Step 2: Run the focused tests and verify the failure is about the missing module/behavior.

Run: python3 -m unittest tests.test_studio_app -v

Expected: FAIL with an import error for cutpoint_lab.studio.diagnostics (the existing suite remains otherwise runnable).

- [ ] Step 3: Keep the test-only red phase in the working tree and continue to the minimal implementation. The final task commits all changes together as requested by the user.

### Task 2: Implement bounded structured diagnostics

Files:
- Create: src/cutpoint_lab/studio/diagnostics.py

- [ ] Step 1: Implement the minimal allowlisted model. Define DiagnosticLogBuffer, attach it once to the studio logger, and implement these public functions:

    def build_diagnostics(*, started_at: float, env_store: EnvStore,
                          api_vault_path: str | Path,
                          service_port: int | None = None) -> dict[str, Any]
    def selected_diagnostics(diagnostics: dict[str, Any],
                             sections: list[str] | None) -> dict[str, Any]
    def diagnostics_logs_text(diagnostics: dict[str, Any]) -> str
    def diagnostics_extra_json(diagnostics: dict[str, Any]) -> str

The handler records only at, level, validated token code, validated token component, and valid 100–599 http_status; it never calls getMessage(). Use field limits before storing, a bounded deque, fixed privacy metadata, and resolve_secret_key / resolve_llm_api_key for configuration booleans. selected_diagnostics(snapshot, []) returns {}; None selects all sections; JSON helpers serialize structured records without post-serialization slicing.

- [ ] Step 2: Run the focused tests and verify green.

Run: python3 -m unittest tests.test_studio_app -v

Expected: the new diagnostics tests pass; unrelated feedback tests are not added until the application wiring task.

### Task 3: Add failing application/transport regression tests

Files:
- Modify: tests/test_studio_app.py

- [ ] Step 1: Add tests for application behavior. Cover this contract:

    snapshot = app.diagnostics(service_port=8765)
    calls = []

    def transport(url, payload):
        calls.append((url, payload))
        return {"ok": True, "ticketId": "t-1", "ticketUrl": "javascript:alert(1)"}

    result = app.submit_feedback(
        {
            "title": "导出失败",
            "diagnostic_snapshot": snapshot,
            "diagnostic_sections": None,
        },
        service_port=9999,
    )
    assert json.loads(calls[0][1]["extra"]["diagnostics"])["service"]["port"] == 8765
    assert "ticketUrl" not in result

Add separate tests for diagnostic_sections=[], a product-only subset, a transport that raises ValueError, and an .env containing DASHSCOPE_API_KEY while the process environment is cleared. Assert /api/plan-intents still resolves and both feedback routes are present.

- [ ] Step 2: Run only the new tests to verify the expected red failures.

Run: python3 -m unittest tests.test_studio_app.FeedbackConfigTests -v

Expected: FAIL because StudioApplication does not yet accept a transport/snapshot or expose diagnostics routes.

### Task 4: Wire server application and routes

Files:
- Modify: src/cutpoint_lab/studio/server.py

- [ ] Step 1: Add the feedback transport helpers and application methods. Import the diagnostics functions, add FEEDBACK_RESPONSE_LIMIT, _feedback_api_url, _post_feedback_json, and a strict _safe_ticket_url. Keep URL derivation behavior unchanged. Store self.feedback_transport, self.started_at, self.env_store, and self.api_vault_path; implement behavior equivalent to:

    def diagnostics(self, *, service_port: int | None = None) -> dict[str, Any]:
        return build_diagnostics(
            started_at=self.started_at,
            service_port=service_port,
            env_store=self.env_store,
            api_vault_path=self.api_vault_path,
        )

    def submit_feedback(self, payload: dict[str, Any],
                        *, service_port: int | None = None) -> dict[str, Any]:
        snapshot = payload.get("diagnostic_snapshot")
        if not isinstance(snapshot, dict):
            raise ValueError("diagnostic_snapshot 必须是对象")
        sections = payload.get("diagnostic_sections")
        if sections is not None and not isinstance(sections, list):
            raise ValueError("diagnostic_sections 必须是数组")
        diagnostics = selected_diagnostics(
            snapshot,
            [str(item) for item in sections] if sections is not None else None,
        )
        title = str(payload.get("title") or "").strip()
        body = str(payload.get("body") or "").strip()
        contact = str(payload.get("contact") or "").strip()[:500]
        outgoing = {
            "type": str(payload.get("type") or "bug").strip()[:40],
            "title": title[:200],
            "body": body[:20000],
            "contact": contact,
            "appVersion": " ".join(str(part).strip() for part in [product.get("version"), product.get("commit")] if part),
            "os": " ".join(str(part).strip() for part in [system.get("os"), system.get("release"), system.get("architecture")] if part),
            "logs": diagnostics_logs_text(diagnostics),
            "extra": {
                "diagnostics": diagnostics_extra_json(diagnostics),
                "source": "paper-edit-studio/local-feedback",
            },
        }
        result = self.feedback_transport(_feedback_api_url(self.feedback_url), outgoing)
        response = {"ok": True, "ticketId": result.get("ticketId")}
        ticket_url = _safe_ticket_url(result.get("ticketUrl"))
        if ticket_url is not None:
            response["ticketUrl"] = ticket_url
        return response

Ensure appVersion/os are empty for an empty selection and never derive from a newly collected snapshot.

- [ ] Step 2: Add route entries and handlers without replacing plan-intents. Add GET /api/diagnostics and POST /api/feedback/submit beside the existing config and plan-intents routes, then dispatch to app.diagnostics(service_port=int(self.server.server_address[1])) and app.submit_feedback(self._read_json_body(), service_port=int(self.server.server_address[1])).

- [ ] Step 3: Run application regressions and fix only production code.

Run: python3 -m unittest tests.test_studio_app.FeedbackConfigTests -v

Expected: all feedback/config/diagnostics tests pass, including failed transport propagation and ticketUrl filtering.

### Task 5: Add rail dialog and frozen snapshot client

Files:
- Modify: src/cutpoint_lab/studio/static/index.html
- Modify: src/cutpoint_lab/studio/static/shared.js
- Modify: src/cutpoint_lab/studio/static/main.js
- Create: src/cutpoint_lab/studio/static/feedback.js
- Modify: src/cutpoint_lab/studio/static/style.css
- Modify: tests/test_studio_app.py

- [ ] Step 1: Add static contract tests before editing the UI. Assert the current index contains a rail button#feedbackLink, a dialog#feedbackDialog, and no old sidebar-only feedback selector; assert main imports ./feedback.js.

- [ ] Step 2: Implement the dialog and module. Register all feedback DOM nodes in shared.js. In feedback.js, deep-copy the GET response with JSON.parse(JSON.stringify(payload)) once in openFeedback, render only selected sections from that object, send diagnostic_snapshot: frozenSnapshot plus the current checkbox list, and call event.preventDefault() for the click handler. Make all diagnostic checkboxes checked initially; when none are selected render {}. Do not fetch diagnostics again during submit.

- [ ] Step 3: Keep config semantics and rail UI intact. Change only the feedback anchor to a button and retain loadConfig() validation of an HTTP/HTTPS configured feedback URL for visibility. Preserve existing rail, drawer, and plan-intents code.

- [ ] Step 4: Run static and focused tests.

Run: python3 -m unittest tests.test_studio_app.FeedbackConfigTests -v

Expected: backend regressions and static contract tests pass.

### Task 6: Document behavior and run the complete verification suite

Files:
- Modify: README.md
- Modify: docs/vibeloop-cloud-ops.md

- [ ] Step 1: Update user-facing documentation. Describe the rail feedback button, preview/default-all/empty-selection semantics, structured diagnostic metadata, same-snapshot submission, configured URL behavior, new endpoints, and HTTP/HTTPS ticket URL filtering. State behavior plainly without absolute privacy promises.

- [ ] Step 2: Run formatting and the full suite.

Run: git diff --check && python3 scripts/run_tests.py

Expected: exit 0, all tests pass, and the command prints the full test count/statistics.

- [ ] Step 3: Inspect the final diff for forbidden scope and commit everything.

Run: git status --short && git diff --stat && git diff --name-only

Confirm no vibeloop.yaml, bin/, .github/, prompts/, span_match.py, or fillersweep.js changes. Then run:

    git add README.md docs/vibeloop-cloud-ops.md docs/superpowers/specs/2026-07-24-local-feedback-diagnostics-design.md docs/superpowers/plans/2026-07-24-local-feedback-diagnostics.md src/cutpoint_lab/studio/diagnostics.py src/cutpoint_lab/studio/server.py src/cutpoint_lab/studio/static/index.html src/cutpoint_lab/studio/static/shared.js src/cutpoint_lab/studio/static/main.js src/cutpoint_lab/studio/static/feedback.js src/cutpoint_lab/studio/static/style.css tests/test_studio_app.py
    git commit -m "feat: add local diagnostics feedback flow"
    git status --short

Expected: commit succeeds and the final git status --short prints no uncommitted paths.
