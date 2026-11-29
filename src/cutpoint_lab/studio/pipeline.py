from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from ..contracts import file_sha256
from ..export.video import ffprobe_duration_ms
from ..features import extract_audio
from ..io import write_json
from ..quality import (
    CorrectionSet,
    apply_corrections,
    load_report,
    merge_report,
    preview_corrections,
    save_changeset,
    save_report,
    scan_confidence,
)
from .asr_runner import AsrRunner
from .workspace import Project

logger = logging.getLogger("studio.pipeline")


class PipelineManager:
    """导入后的后台流水线：probe → 提取分析音频 → ASR → （可选）AI 建议 → ready。

    每个项目一个线程；阶段进度写入 state.json，前端轮询展示。
    """

    def __init__(
        self,
        asr_runner: AsrRunner,
        *,
        auto_ai: Callable[[Project], None] | None = None,
    ):
        self.asr_runner = asr_runner
        self.auto_ai = auto_ai
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()

    def start(self, project: Project, *, force: bool = False) -> None:
        with self._lock:
            existing = self._threads.get(project.id)
            if existing and existing.is_alive():
                raise RuntimeError(f"项目 {project.id} 的流水线已在运行")
            thread = threading.Thread(
                target=self._run,
                args=(project, force),
                daemon=True,
                name=f"pipeline-{project.id}",
            )
            self._threads[project.id] = thread
        thread.start()

    def is_running(self, project: Project) -> bool:
        with self._lock:
            thread = self._threads.get(project.id)
        return bool(thread and thread.is_alive())

    def _run(self, project: Project, force: bool = False) -> None:
        source = project.source_path
        try:
            if source is None or not source.exists():
                raise RuntimeError(f"源媒体不存在：{source}")

            project.set_stage("probing", "读取媒体信息")
            duration_ms = ffprobe_duration_ms(source)
            project.update_state(duration_ms=duration_ms)
            logger.info("pipeline %s: probed %sms", project.id, duration_ms)

            project.set_stage("extracting_audio", "提取 16kHz 分析音频")
            if not project.analysis_wav_path.exists():
                extract_audio(source, project.analysis_wav_path)

            asr_label = str(getattr(self.asr_runner, "display_name", "DashScope qwen-audio-3.1-asr-flash-filetrans"))
            prev_transcript_sha: str | None = (
                file_sha256(project.transcript_path)
                if project.transcript_path.is_file()
                else (project.read_state().get("asr") or {}).get("transcript_sha256")
            )
            project.set_stage("transcribing", f"语音识别中（{asr_label}，长视频可能需要数分钟）")
            if force:
                converted = self.asr_runner.transcribe(
                    source,
                    project.asr_dir,
                    source_video=str(source),
                    force=True,
                )
            else:
                converted = self.asr_runner.transcribe(
                    source,
                    project.asr_dir,
                    source_video=str(source),
                )
            quality_message = self._postprocess_quality(project, converted["transcript"])
            write_json(project.transcript_path, converted["transcript"])
            write_json(project.vad_path, converted["vad"])
            new_transcript_sha = file_sha256(project.transcript_path)
            self._invalidate_stale_edls(
                project,
                converted["transcript"],
                prev_sha=prev_transcript_sha,
                new_sha=new_transcript_sha,
            )
            segment_count = len(converted["transcript"].get("segments") or [])
            asr_state: dict[str, Any] = {
                "segment_count": segment_count,
                "transcript_sha256": new_transcript_sha,
            }
            if converted.get("cache") is not None:
                asr_state["cache"] = converted["cache"]
            project.update_state(asr=asr_state)
            logger.info(
                "pipeline %s: transcribed %s segments cache=%s force=%s",
                project.id,
                segment_count,
                converted.get("cache", "miss"),
                force,
            )

            if self.auto_ai is not None:
                project.set_stage("ai_suggesting", "AI 正在生成保留建议")
                try:
                    self.auto_ai(project)
                except Exception as exc:  # noqa: BLE001 - AI 失败不阻塞主流程，默认全选兜底。
                    logger.warning("pipeline %s: auto AI failed: %s", project.id, exc)
                    project.update_state(ai_warning=f"AI 建议失败（已默认全部保留）：{exc}")

            ready_message = quality_message or (
                "复用已有字幕（内容指纹命中）"
                if converted.get("cache") == "hit"
                else "字幕就绪，可以开始剪辑"
            )
            project.set_stage("ready", ready_message)
        except Exception as exc:  # noqa: BLE001 - 后台线程需把异常落到 state 供前端展示。
            logger.exception("pipeline %s failed", project.id)
            project.set_stage("error", "处理失败", error=str(exc))

    @staticmethod
    def _invalidate_stale_edls(
        project: Project,
        transcript_payload: dict[str, Any],
        *,
        prev_sha: str | None,
        new_sha: str,
    ) -> None:
        """转写指纹变化时，自动重建所有失配 Cut 的 EDL 并清除旧切点计划，避免旧索引错套新分句。"""

        transcript_changed = prev_sha is not None and prev_sha != new_sha
        segments = transcript_payload.get("segments") if isinstance(transcript_payload, dict) else None
        if not isinstance(segments, list):
            return
        cut_names = [str(item["name"]) for item in project.list_cuts() if isinstance(item, dict) and item.get("name")]
        if "default" not in cut_names:
            cut_names.insert(0, "default")

        for cut_name in cut_names:
            try:
                edl = project.read_edl(cut_name)
            except ValueError:
                continue
            if not edl:
                continue
            edl_sha = edl.get("transcript_sha256")
            if not transcript_changed and not (isinstance(edl_sha, str) and edl_sha and edl_sha != new_sha):
                continue
            rebuilt: dict[str, Any] = {
                "rows": [
                    {
                        "id": str(seg.get("id") or ""),
                        "checked": True,
                        "text": str(seg.get("text") or ""),
                    }
                    for seg in segments
                    if isinstance(seg, dict) and seg.get("id") is not None
                ],
                "order": [],
                "transcript_sha256": new_sha,
                "transcript_reset": True,
                "reset_reason": "retranscribed",
            }
            for meta_key in ("label", "brief", "pacing", "gap_compact"):
                if meta_key in edl:
                    rebuilt[meta_key] = edl[meta_key]
            project.write_edl(cut_name, rebuilt)
            clip_plan_path = project.cut_clip_plan_path(cut_name)
            if clip_plan_path.is_file():
                clip_plan_path.unlink(missing_ok=True)
            logger.info(
                "pipeline %s: reset stale EDL for cut=%s (old_sha=%s new_sha=%s)",
                project.id,
                cut_name,
                str(edl_sha or prev_sha or "")[:12],
                new_sha[:12],
            )

    def _postprocess_quality(
        self,
        project: Project,
        transcript: dict[str, Any],
    ) -> str | None:
        """ASR 后做确定性词典纠错与免费置信度扫描；失败不阻塞字幕使用。"""
        try:
            segments = transcript.get("segments")
            if not isinstance(segments, list):
                raise ValueError("ASR transcript 缺少 segments")
            message: str | None = None
            correction_set = CorrectionSet.load(
                project.dir.parent / "_settings" / "corrections.json"
            )
            if correction_set.pairs:
                preview = preview_corrections(segments, correction_set)
                replacement_count = sum(int(item["count"]) for item in preview)
                if replacement_count:
                    corrected, changeset = apply_corrections(segments, correction_set)
                    transcript["segments"] = corrected
                    segments = corrected
                    save_changeset(project.dir, changeset)
                    message = f"已按纠错词典替换 {replacement_count} 处"
                    logger.info(
                        "pipeline %s: dictionary corrected %s replacements changeset=%s",
                        project.id,
                        replacement_count,
                        changeset["change_id"],
                    )
            report = merge_report(
                load_report(project.dir),
                scan_confidence(segments),
            )
            save_report(project.dir, report)
            return message
        except Exception as exc:  # noqa: BLE001 - 质检失败不应让可用字幕整体失败。
            logger.warning("pipeline %s: quality postprocess failed: %s", project.id, exc)
            project.update_state(quality_warning=f"字幕质检失败：{exc}")
            return None
