# Direct Copy Export Implementation Plan

> 历史实验计划：本文描述 C 分支的独立实现。生产集成后的模式、护栏与回退链以
> [`docs/export-pipeline.md`](../../export-pipeline.md) 为准。

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a verified HEVC/AAC stream-copy export mode that snaps all 73 ranges to keyframes, selectively removes entry RASL, and writes effective ranges for subtitles.

**Architecture:** A focused `export/direct_copy.py` owns packet probing, snapping, FFmpeg command construction, per-segment validation, concat, and writeback. `video_exporter.py` only routes explicit copy mode, while `subtitle_exporter.py` consumes successful `actual_ranges`.

**Tech Stack:** Python 3.11+ standard library, FFmpeg/ffprobe 8-compatible CLI, unittest/pytest.

---

### Task 1: Specify direct-copy behavior with failing tests

**Files:**
- Create: `tests/test_direct_copy.py`

- [ ] Add fixtures for key packets and HEVC NAL types.
- [ ] Test `nearest`, `before`, and `after`, including nearest tie-break to the earlier key.
- [ ] Test a collapsed short range expands to one nearest GOP and preserves input order/count.
- [ ] Test only lower-PTS type 8/9 packets immediately after an entry CRA are classified as entry RASL.
- [ ] Test duration self-check success and failure at a one-frame boundary.
- [ ] Test successful manifest/writeback contains metadata-preserving `actual_ranges`.
- [ ] Run `uv run pytest tests/test_direct_copy.py -q` and confirm collection/import fails because the module is absent.

### Task 2: Implement packet analysis and snapping

**Files:**
- Create: `src/cutpoint_lab/export/direct_copy.py`
- Test: `tests/test_direct_copy.py`

- [ ] Add immutable packet/stream/range records.
- [ ] Parse ffprobe JSON and HEVC length-prefixed packet NAL types.
- [ ] Implement three endpoint strategies and one-GOP short handling.
- [ ] Compute dynamic entry RASL duration, end DTS threshold, effective presentation end, and expected packet count.
- [ ] Run focused tests until these pure behaviors pass.

### Task 3: Implement copy, validation, concat, and writeback

**Files:**
- Modify: `src/cutpoint_lab/export/direct_copy.py`
- Test: `tests/test_direct_copy.py`

- [ ] Build one FFmpeg segment command with video/audio copy, entry RASL removal, first-DTS repair, and decode-order end filtering.
- [ ] Export segments concurrently while preserving concat order.
- [ ] Probe each segment and reject packet-count or one-frame duration violations.
- [ ] Concat with explicit per-segment duration, cap output to summed actual duration, and run final duration validation.
- [ ] Mutate dict plans or atomically persist path plans only after success.
- [ ] Run `uv run pytest tests/test_direct_copy.py -q`.

### Task 4: Route export and subtitles

**Files:**
- Modify: `src/cutpoint_lab/video_exporter.py`
- Modify: `src/cutpoint_lab/subtitle_exporter.py`
- Test: `tests/test_direct_copy.py`

- [ ] Route `encoder="copy"` and `PE_EXPORT_ENCODER=copy` before encoder probing.
- [ ] Preserve the existing function signature and reencode behavior for all other values.
- [ ] Prefer `actual_ranges` in subtitle generation while retaining the legacy fallback.
- [ ] Add integration assertions that SRT cursor timing follows actual ranges.
- [ ] Run focused export and subtitle tests.

### Task 5: Real-media acceptance and report

**Files:**
- Create outside repository at the user-authorized destination:
  - `<repo_root>/outputs/compare-20260725/variant-c.mp4`
  - `<repo_root>/outputs/compare-20260725/variant-c.srt`
  - `<repo_root>/outputs/compare-20260725/variant-c.md`

- [ ] Run `uv run pytest` and record exact statistics.
- [ ] Time the 73-range copy export.
- [ ] Generate SRT from the in-memory plan containing `actual_ranges`.
- [ ] Run full decode and record accepted/failed HEVC diagnostics.
- [ ] Compare output duration with summed actual durations and decoded frames with duration × frame rate.
- [ ] Hash source-selected and output VCL NAL payloads in order and require equality.
- [ ] Write all per-range endpoint displacements plus median/max and known limits to the report.

### Task 6: Review, final verification, and commit

**Files:**
- Review all changed source, tests, docs, and report outputs.

- [ ] Dispatch a read-only independent reviewer and fix all critical/important findings.
- [ ] Re-run focused tests, full `uv run pytest`, real-media decode, duration/frame/hash checks.
- [ ] Run `git diff --check` and inspect `git diff`.
- [ ] Remove only task-created temporary probe files.
- [ ] Run `git add` and `git commit`.
- [ ] Confirm `git status --short` is empty.
