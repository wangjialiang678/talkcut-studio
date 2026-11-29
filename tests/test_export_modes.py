from __future__ import annotations

import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cutpoint_lab import video_exporter
from cutpoint_lab import cli as cli_module
from cutpoint_lab.cli import _build_parser
from cutpoint_lab.export import direct_copy
from cutpoint_lab.export.direct_copy import SourceMedia, VideoPacket


def _plan(*, include_actual_ranges: bool = False) -> dict:
    plan = {
        "strategy": "hybrid_valley",
        "ranges": [{"start_ms": 600, "end_ms": 1400}],
    }
    if include_actual_ranges:
        plan["actual_ranges"] = [{"start_ms": 0, "end_ms": 1000}]
    return plan


def _shift_media() -> SourceMedia:
    packets = tuple(
        VideoPacket(
            pts=pts,
            dts=pts,
            duration=1000,
            flags="K_",
            nal_types=(19,),
        )
        for pts in (0, 1000, 2000)
    )
    return SourceMedia(
        video_packets=packets,
        video_time_base=(1, 1000),
        video_duration_ticks=3000,
        frame_rate=(1, 1),
        audio_time_base=None,
        nal_length_size=4,
        max_gop_ticks=1000,
    )


class ExportModeDispatchTest(unittest.TestCase):
    def _call(
        self,
        *,
        mode: str | None = None,
        encoder: str | None = None,
        env: dict[str, str] | None = None,
        plan: dict | None = None,
    ) -> tuple[dict, object, object, object]:
        smart_manifest = {"export_mode": "smartcut", "range_count": 1}
        direct_manifest = {"export_mode": "direct_copy", "range_count": 1}
        reencode_manifest = {"export_mode": "reencode", "range_count": 1}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, env or {}, clear=True),
            patch.object(video_exporter, "_required_tool", return_value="ffmpeg"),
            patch.object(video_exporter, "ffprobe_duration_ms", return_value=3000),
            patch.object(
                video_exporter,
                "_export_with_smart_fallback",
                return_value=smart_manifest,
            ) as smart,
            patch.object(
                direct_copy,
                "export_direct_copy_plan",
                return_value=direct_manifest,
            ) as direct,
            patch.object(
                video_exporter,
                "_export_with_hardware_fallback",
                return_value=reencode_manifest,
            ) as reencode,
        ):
            kwargs = {
                "work_dir": Path(tmp) / "work",
                "encoder": encoder,
            }
            if mode is not None:
                kwargs["mode"] = mode
            result = video_exporter.export_video_plan(
                "source.mov",
                plan or _plan(),
                Path(tmp) / "out.mp4",
                **kwargs,
            )
        return result, smart, direct, reencode

    def test_default_without_parameter_or_environment_uses_smartcut(self) -> None:
        result, smart, direct, reencode = self._call()

        self.assertEqual(result["export_mode"], "smartcut")
        smart.assert_called_once()
        direct.assert_not_called()
        reencode.assert_not_called()

    def test_function_mode_overrides_environment_mode(self) -> None:
        result, smart, direct, reencode = self._call(
            mode="reencode",
            env={"PE_EXPORT_MODE": "direct_copy"},
        )

        self.assertEqual(result["export_mode"], "reencode")
        reencode.assert_called_once()
        smart.assert_not_called()
        direct.assert_not_called()

    def test_new_mode_ignores_legacy_encoder_environment(self) -> None:
        with (
            patch.object(
                video_exporter,
                "pick_video_encoder",
                return_value="h264_videotoolbox",
            ) as pick,
            patch.object(video_exporter, "_probe_source_video") as probe,
        ):
            result, smart, direct, reencode = self._call(
                mode="smartcut",
                env={"PE_EXPORT_ENCODER": "auto"},
            )

        self.assertEqual(result["export_mode"], "smartcut")
        smart.assert_called_once()
        direct.assert_not_called()
        reencode.assert_not_called()
        pick.assert_not_called()
        probe.assert_not_called()

    def test_environment_mode_is_used_when_function_mode_is_absent(self) -> None:
        result, smart, direct, reencode = self._call(
            env={"PE_EXPORT_MODE": "direct_copy"},
        )

        self.assertEqual(result["export_mode"], "direct_copy")
        direct.assert_called_once()
        smart.assert_not_called()
        reencode.assert_not_called()

    def test_explicit_copy_encoder_remains_a_direct_copy_alias(self) -> None:
        result, smart, direct, reencode = self._call(encoder="copy")

        self.assertEqual(result["export_mode"], "direct_copy")
        direct.assert_called_once()
        smart.assert_not_called()
        reencode.assert_not_called()

    def test_invalid_mode_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unsupported export mode"):
            self._call(mode="turbo")

    def test_non_direct_mode_clears_stale_actual_ranges(self) -> None:
        plan = _plan(include_actual_ranges=True)

        self._call(mode="smartcut", plan=plan)

        self.assertNotIn("actual_ranges", plan)

    def test_non_direct_mode_persists_stale_actual_range_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan_path = root / "clip_plan.json"
            plan_path.write_text(
                json.dumps(_plan(include_actual_ranges=True)),
                encoding="utf-8",
            )
            with (
                patch.dict(os.environ, {}, clear=True),
                patch.object(video_exporter, "_required_tool", return_value="ffmpeg"),
                patch.object(video_exporter, "ffprobe_duration_ms", return_value=3000),
                patch.object(
                    video_exporter,
                    "_export_with_smart_fallback",
                    return_value={"export_mode": "smartcut", "range_count": 1},
                ),
            ):
                video_exporter.export_video_plan(
                    "source.mov",
                    plan_path,
                    root / "out.mp4",
                    work_dir=root / "work",
                    mode="smartcut",
                )

            persisted = json.loads(plan_path.read_text(encoding="utf-8"))

        self.assertNotIn("actual_ranges", persisted)


class DirectCopyShiftFallbackTest(unittest.TestCase):
    def test_shift_above_default_tolerance_falls_back_to_smartcut(self) -> None:
        smart_manifest = {"export_mode": "smartcut", "range_count": 1}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                {
                    "PE_EXPORT_MODE": "direct_copy",
                    "PE_DIRECT_COPY_MAX_SHIFT_SECONDS": "0.5",
                },
                clear=True,
            ),
            patch.object(video_exporter, "_required_tool", return_value="ffmpeg"),
            patch.object(video_exporter, "ffprobe_duration_ms", return_value=3000),
            patch.object(direct_copy, "_required_tool", side_effect=lambda name: name),
            patch.object(
                direct_copy,
                "probe_direct_copy_source",
                return_value=_shift_media(),
            ),
            patch.object(direct_copy, "_export_direct_copy_with_work_dir") as direct_export,
            patch.object(
                video_exporter,
                "_export_with_smart_fallback",
                return_value=smart_manifest,
            ) as smart,
            self.assertLogs("cutpoint_lab.video_exporter", level="WARNING") as logs,
        ):
            result = video_exporter.export_video_plan(
                "source.mov",
                _plan(),
                Path(tmp) / "out.mp4",
                work_dir=Path(tmp) / "work",
            )

        self.assertEqual(result["export_mode"], "smartcut")
        direct_export.assert_not_called()
        smart.assert_called_once()
        self.assertIn("direct_copy", "\n".join(logs.output))
        self.assertIn("smartcut", "\n".join(logs.output))

    def test_direct_copy_then_smartcut_failure_reaches_reencode(self) -> None:
        from cutpoint_lab.export.smart_cut import SmartCutError

        def reencode(*args, **_kwargs):
            self.assertTrue(args[5].is_dir())
            return {"encoder": "libx264", "range_count": 1, "duration_ms": 800}

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {}, clear=True),
            patch.object(
                direct_copy,
                "export_direct_copy_plan",
                side_effect=RuntimeError("copy failed"),
            ),
            patch.object(video_exporter, "_required_tool", return_value="ffmpeg"),
            patch.object(video_exporter, "ffprobe_duration_ms", return_value=3000),
            patch.object(
                video_exporter,
                "export_smart_cut",
                side_effect=SmartCutError("smartcut failed"),
            ),
            patch.object(
                video_exporter,
                "_export_with_hardware_fallback",
                side_effect=reencode,
            ) as fallback,
        ):
            result = video_exporter.export_video_plan(
                "source.mov",
                _plan(),
                Path(tmp) / "out.mp4",
                work_dir=Path(tmp) / "work",
                mode="direct_copy",
            )

        fallback.assert_called_once()
        self.assertEqual(result["export_mode"], "reencode")
        self.assertEqual(result["fallback_from"], "smart_cut")
        self.assertEqual(result["requested_export_mode"], "direct_copy")

    def test_direct_copy_fallback_persists_stale_actual_range_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan_path = root / "clip_plan.json"
            plan_path.write_text(
                json.dumps(_plan(include_actual_ranges=True)),
                encoding="utf-8",
            )
            with (
                patch.dict(os.environ, {}, clear=True),
                patch.object(
                    direct_copy,
                    "export_direct_copy_plan",
                    side_effect=RuntimeError("copy failed"),
                ),
                patch.object(video_exporter, "_required_tool", return_value="ffmpeg"),
                patch.object(video_exporter, "ffprobe_duration_ms", return_value=3000),
                patch.object(
                    video_exporter,
                    "_export_with_smart_fallback",
                    return_value={"export_mode": "smartcut", "range_count": 1},
                ),
            ):
                video_exporter.export_video_plan(
                    "source.mov",
                    plan_path,
                    root / "out.mp4",
                    work_dir=root / "work",
                    mode="direct_copy",
                )

            persisted = json.loads(plan_path.read_text(encoding="utf-8"))

        self.assertNotIn("actual_ranges", persisted)


class ExportModeCliTest(unittest.TestCase):
    def test_export_and_run_accept_mode(self) -> None:
        parser = _build_parser()

        export = parser.parse_args(["export", "project", "--mode", "direct_copy"])
        run = parser.parse_args(["run", "video.mov", "--mode", "reencode"])

        self.assertEqual(export.mode, "direct_copy")
        self.assertEqual(run.mode, "reencode")

    def test_cli_enables_info_logs_on_stderr(self) -> None:
        with (
            patch.object(cli_module.logging, "basicConfig") as basic_config,
            self.assertRaises(SystemExit),
        ):
            cli_module.main(["--help"])

        basic_config.assert_called_once_with(
            level=logging.INFO,
            format="%(levelname)s %(name)s %(message)s",
        )


if __name__ == "__main__":
    unittest.main()
