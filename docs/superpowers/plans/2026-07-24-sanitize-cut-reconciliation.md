# 气口 AI 防误删收编 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 收编气口规则层与 AI 层叠加修复，并让 `sanitize_cut()` 在 token 边界、ASCII 重复和合法叠词场景下宁可漏剪也不误删。

**Architecture:** 保留 stash 已引入的 server 调用替换、前端 `flushPlanNow()` 和 prompt；在 `span_match.py` 中把 sanitizer 的字符命中映射限制为完整 token 边界，重复收缩必须再次通过同一安全边界检查。重复检测同时支持无分隔符文本与 `join_tokens()` 在 ASCII 词之间生成的单空格，并根据命中位置两侧的原文保护合法单字叠词。

**Tech Stack:** Python 3.11+ 标准库、`unittest`、项目现有 `scripts/run_tests.py`；前端改动仅保留现有原生 JavaScript。

---

### Task 1: 建立 sanitizer 高危场景回归

**Files:**
- Modify: `tests/test_span_match.py`

- [ ] **Step 1: Add failing tests for token safety and protocol-minimal spans**

在 `SanitizeCutTests` 中增加以下断言：

```python
def test_rejects_two_repetitions_inside_one_token(self):
    self.assertIsNone(
        self._sanitize([{"text": "极其极其"}], "极其极其")
    )

def test_rejects_three_repetitions_inside_one_token(self):
    self.assertIsNone(
        self._sanitize([{"text": "那那那"}], "那那那")
    )

def test_rejects_minimal_span_that_splits_a_token(self):
    tokens = [{"text": "极其极"}, {"text": "其"}]
    self.assertIsNone(self._sanitize(tokens, "极其极其"))

def test_accepts_protocol_minimal_copy_on_full_token_boundary(self):
    tokens = [{"text": "极其"}, {"text": "极其"}, {"text": "庞大"}]
    self.assertEqual(self._sanitize(tokens, "极其"), (0, 0))

def test_rejects_legal_reduplication_when_ai_returns_minimal_span(self):
    tokens = [{"text": "往"}, {"text": "往"}, {"text": "前走"}]
    self.assertIsNone(self._sanitize(tokens, "往"))

def test_contracts_ascii_repetition_with_join_tokens_space(self):
    tokens = [
        {"text": "Open"},
        {"text": "AI"},
        {"text": "Open"},
        {"text": "AI"},
        {"text": "项目"},
    ]
    self.assertEqual(self._sanitize(tokens, "Open AI Open AI"), (0, 1))
```

- [ ] **Step 2: Run the focused tests and confirm the new cases fail**

Run: `PYTHONPATH=src python3 -m unittest tests.test_span_match`

Expected: the existing stash cases run, while the one-token duplicate, partial contraction, minimal `往`, and ASCII repeat cases fail against the unpatched sanitizer.

### Task 2: Make `sanitize_cut()` token-safe

**Files:**
- Modify: `src/cutpoint_lab/studio/span_match.py`

- [ ] **Step 1: Require exact token boundaries for sanitizer matches**

After `_locate_span()` returns `(span_start, span_end, matched, token_ranges)`, reject the match unless the first covered token starts at `span_start` and the last covered token ends at `span_end`. Keep `match_span()` unchanged so its existing partial-character behavior remains valid.

- [ ] **Step 2: Support `join_tokens()` ASCII-space repetition and safe contraction**

Extend `_shortest_repeat()` to detect repeated word groups split by single spaces, build contracted text using the same ASCII-letter boundary rule, and pass the contracted character range through the exact-boundary helper. Return `None` when either edge would cut through a token.

- [ ] **Step 3: Protect legal reduplication from neighboring source text**

For a one-character deletion unit that is a legal reduplication character or digit, inspect the nearest non-punctuation token on both sides of the matched token range. If either side is the same character, return `None`; retain the existing occupied-copy guard for actual stutter characters.

- [ ] **Step 4: Run the focused span and API tests**

Run: `PYTHONPATH=src python3 -m unittest tests.test_span_match tests.test_filler_sweep_api`

Expected: all focused tests pass, including the existing server-level rule/AI occupied-copy regression.

### Task 3: Full verification and commit

**Files:**
- Verify: `prompts/filler-sweep.md`
- Verify: `src/cutpoint_lab/studio/server.py`
- Verify: `src/cutpoint_lab/studio/static/fillersweep.js`
- Verify: `docs/superpowers/plans/2026-07-24-sanitize-cut-reconciliation.md`

- [ ] **Step 1: Check the scope and required retained behavior**

Run `git diff --check` and confirm the final diff does not touch `intro.html`, `bin/`, `.github/`, `CLAUDE.md`, `vibeloop.yaml`, or `scripts/vibeloop_notify_relay.py`; confirm `server.py` uses `sanitize_cut` and `fillersweep.js` retains `await flushPlanNow()`.

- [ ] **Step 2: Run the full project suite**

Run: `python3 scripts/run_tests.py`

Expected: exit code 0, all tests pass, with the final pass count reported (baseline was 382).

- [ ] **Step 3: Review and commit all changes**

Run:

```bash
git status --short
git diff --stat
git add docs/superpowers/plans/2026-07-24-sanitize-cut-reconciliation.md prompts/filler-sweep.md src/cutpoint_lab/studio/server.py src/cutpoint_lab/studio/span_match.py src/cutpoint_lab/studio/static/fillersweep.js tests/test_filler_sweep_api.py tests/test_span_match.py
git commit -m "fix: guard filler sweep cuts at token boundaries"
git status --short
```

Expected: commit succeeds and the final `git status --short` is empty.
