"""多机位 Gate 1 创作者审片台（review_html.py）单元测试。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from cutpoint_lab.multicam.review_html import (
    generate_multicam_review_html,
    render_multicam_review_html,
)
from cutpoint_lab.prep.probe import resolve_media_tool


def _make_sample_plan(cameras: list[str] | None = None) -> dict:
    cams = cameras or ["cam_guest", "cam_host"]
    return {
        "schema_version": "talkcut.multicam_plan/v1",
        "project_id": "demo-interview",
        "cut_name": "default",
        "edit_sha256": "e" * 64,
        "plan_revision": 2,
        "fps_num": 30,
        "fps_den": 1,
        "output_duration_ms": 6000,
        "target_size": [1920, 1080],
        "package_mode": "trusted-edit",
        "available_cameras": cams,
        "speaker_camera_map": {
            "0": cams[0],
            "1": cams[1] if len(cams) > 1 else cams[0],
        },
        "shots": [
            {
                "shot_id": "shot_000",
                "camera_id": cams[0],
                "output_start_ms": 0,
                "output_end_ms": 2500,
                "cut_type": "speaker",
                "sync_mode": "locked",
                "locked_by_human": False,
                "pieces": [],
            },
            {
                "shot_id": "shot_001",
                "camera_id": cams[1] if len(cams) > 1 else cams[0],
                "output_start_ms": 2500,
                "output_end_ms": 4200,
                "cut_type": "jumpcut_reaction",
                "sync_mode": "locked",
                "locked_by_human": False,
                "pieces": [],
            },
            {
                "shot_id": "shot_002",
                "camera_id": cams[0],
                "output_start_ms": 4200,
                "output_end_ms": 6000,
                "cut_type": "speaker",
                "sync_mode": "locked",
                "locked_by_human": False,
                "pieces": [],
            },
        ],
        "redaction_zones": [],
    }


def _make_sample_handoff() -> dict:
    return {
        "schema_version": "talkcut.handoff/v1",
        "project_id": "demo-interview",
        "cut_name": "default",
        "edited": {
            "video_rel_path": "edited.mp4",
            "srt_rel_path": "edited.srt",
            "duration_ms": 6000,
        },
        "speakers": [],
        "segments": [
            {
                "id": "seg_0000",
                "start_ms": 0,
                "end_ms": 2400,
                "text": "第一句由嘉宾讲核心观点，测试时间对齐。",
                "speaker_id": "0",
            },
            {
                "id": "seg_0001",
                "start_ms": 2600,
                "end_ms": 4100,
                "text": "第二句主持人追问，同时命中跳切过渡镜头。",
                "speaker_id": "1",
            },
            {
                "id": "seg_0002",
                "start_ms": 4300,
                "end_ms": 5900,
                "text": "第三句嘉宾继续补充案例细节。",
                "speaker_id": "0",
            },
        ],
    }


def _generate_test_mp4(dst: Path, duration_sec: float = 6.0) -> None:
    ffmpeg = resolve_media_tool("ffmpeg")
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration={duration_sec}:size=320x180:rate=15",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(dst),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"生成测试视频失败: {proc.stderr}")


class TestMulticamReviewHtml(unittest.TestCase):
    def test_dialogue_camera_alignment_and_plain_chinese_ui(self) -> None:
        """验证自动加载同目录 handoff.json、对白与机位对齐、仅展示真实机位与去黑话文案。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = _make_sample_plan(cameras=["cam_guest", "cam_host"])
            (root / "handoff.json").write_text(
                json.dumps(_make_sample_handoff(), ensure_ascii=False),
                encoding="utf-8",
            )
            out_html = root / "multicam_review.html"
            rendered = generate_multicam_review_html(plan, out_path=out_html, extract_thumbs=False)

            self.assertTrue(out_html.is_file())
            self.assertIn('data-theme="light"', rendered)
            # 对白内容与人话说话人/机位映射
            self.assertIn("第一句由嘉宾讲核心观点，测试时间对齐。", rendered)
            self.assertIn("第二句主持人追问，同时命中跳切过渡镜头。", rendered)
            self.assertIn("嘉宾特写", rendered)
            self.assertIn("主持人特写", rendered)
            # 两机位视频不得出现不存在的“双人全景”按钮
            self.assertNotIn("双人全景", rendered)
            # 跳切过渡温和徽章
            self.assertIn("跳切过渡", rendered)
            # 主界面顶部与对白区不含底层工程黑话
            main_part = rendered.split('<details class="advanced-drawer"', 1)[0]
            self.assertNotIn("trusted-edit", main_part)
            self.assertNotIn("jumpcut_mask", main_part)
            self.assertNotIn("pieces[]", main_part)

            # 校验客户端 JSON 对齐结果
            seg_match = re.search(
                r'<script id="multicam-segments-data" type="application/json">(.*?)</script>',
                rendered,
                re.DOTALL,
            )
            self.assertIsNotNone(seg_match)
            segs = json.loads(seg_match.group(1))
            self.assertEqual(len(segs), 3)
            self.assertEqual(segs[0]["camera_id"], "cam_guest")
            self.assertEqual(segs[0]["primary_shot_idx"], 0)
            self.assertEqual(segs[1]["camera_id"], "cam_host")
            self.assertEqual(segs[1]["primary_shot_idx"], 1)
            self.assertTrue(segs[1]["has_jumpcut"])
            self.assertEqual(segs[2]["camera_id"], "cam_guest")
            self.assertEqual(segs[2]["primary_shot_idx"], 2)

    def test_auto_extracts_real_video_thumbnails_and_player(self) -> None:
        """验证存在真实 edited.mp4 时自动抽出 review_thumbs/ 轻量 JPEG 缩略图并挂载播放器。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = _make_sample_plan(cameras=["cam_guest", "cam_host"])
            (root / "handoff.json").write_text(
                json.dumps(_make_sample_handoff(), ensure_ascii=False),
                encoding="utf-8",
            )
            _generate_test_mp4(root / "edited.mp4", duration_sec=6.0)

            out_html = root / "multicam_review.html"
            rendered = render_multicam_review_html(plan, out_path=out_html, extract_thumbs=True)

            thumbs_dir = root / "review_thumbs"
            self.assertTrue(thumbs_dir.is_dir())
            for i in range(1, 4):
                jpg = thumbs_dir / f"seg_{i:03d}.jpg"
                self.assertTrue(jpg.is_file(), msg=f"缺少自动抽取缩略图: {jpg}")
                self.assertGreater(jpg.stat().st_size, 500)
                self.assertIn(f'src="review_thumbs/seg_{i:03d}.jpg"', rendered)

            self.assertIn('<video id="mc-video-player"', rendered)
            self.assertIn('src="edited.mp4"', rendered)

    def test_inline_js_syntax_and_dual_export_payload(self) -> None:
        """验证内联 JS 语法 0 错误，且导出 JSON 同时含文字留删与机位覆写字段。"""
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("未安装 node，跳过内联 JS 运行时校验")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = _make_sample_plan(cameras=["cam_guest", "cam_host"])
            (root / "handoff.json").write_text(
                json.dumps(_make_sample_handoff(), ensure_ascii=False),
                encoding="utf-8",
            )
            out_html = root / "multicam_review.html"
            rendered = render_multicam_review_html(plan, out_path=out_html, extract_thumbs=False)

            js_match = re.search(r"<script>\s*(.*?)\s*</script>", rendered, re.DOTALL)
            self.assertIsNotNone(js_match)
            js_code = js_match.group(1)

            js_file = root / "check.js"
            js_file.write_text(js_code, encoding="utf-8")
            chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True)
            self.assertEqual(chk.returncode, 0, msg=f"JS 语法错误: {chk.stderr}")

            def _extract_json_tag(tag_id: str) -> str:
                m = re.search(
                    rf'<script id="{tag_id}" type="application/json">(.*?)</script>',
                    rendered,
                    re.DOTALL,
                )
                self.assertIsNotNone(m, msg=f"缺少 {tag_id}")
                return m.group(1)

            harness = (
                "const window = globalThis;\n"
                "let clickHandler = null;\n"
                "let changeHandler = null;\n"
                "const elems = {\n"
                f"  'multicam-plan-data': {{ textContent: {json.dumps(_extract_json_tag('multicam-plan-data'))} }},\n"
                f"  'multicam-cameras-data': {{ textContent: {json.dumps(_extract_json_tag('multicam-cameras-data'))} }},\n"
                f"  'multicam-cam-labels-data': {{ textContent: {json.dumps(_extract_json_tag('multicam-cam-labels-data'))} }},\n"
                f"  'multicam-meta-data': {{ textContent: {json.dumps(_extract_json_tag('multicam-meta-data'))} }},\n"
                f"  'multicam-segments-data': {{ textContent: {json.dumps(_extract_json_tag('multicam-segments-data'))} }},\n"
                "};\n"
                "const document = {\n"
                "  documentElement: { getAttribute: () => 'light', setAttribute: () => {} },\n"
                "  getElementById: (id) => elems[id] || null,\n"
                "  querySelector: () => null,\n"
                "  querySelectorAll: () => [],\n"
                "  createElement: () => ({ style: {}, setAttribute: () => {}, appendChild: () => {}, click: () => {} }),\n"
                "  body: { appendChild: () => {}, removeChild: () => {} },\n"
                "  addEventListener: (ev, fn) => { if (ev === 'click') clickHandler = fn; if (ev === 'change') changeHandler = fn; },\n"
                "};\n"
                f"{js_code}\n"
                # 1) 取消勾选第 2 句（index=1 -> seg_0001）
                "changeHandler({ target: { checked: false, getAttribute: (k) => ({ 'data-action': 'toggle-keep', 'data-row-idx': '1' }[k] || null) } });\n"
                # 2) 将第 1 句（index=0 -> shot_000）的机位切换为 cam_host
                "const rowCamBtn = {\n"
                "  id: '',\n"
                "  classList: { contains: () => false },\n"
                "  closest: () => rowCamBtn,\n"
                "  getAttribute: (k) => ({ 'data-action': 'set-row-cam', 'data-row-idx': '0', 'data-cam': 'cam_host' }[k] || null),\n"
                "};\n"
                "clickHandler({ target: rowCamBtn });\n"
                "process.stdout.write(JSON.stringify(window.__talkcutBuildOverridesPayload()));\n"
            )
            exec_proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True)
            self.assertEqual(exec_proc.returncode, 0, msg=f"JS 执行失败: {exec_proc.stderr}")
            payload = json.loads(exec_proc.stdout)

            self.assertEqual(payload["schema_version"], "talkcut.multicam_overrides/v1")
            self.assertEqual(payload["kept_segment_ids"], ["seg_0000", "seg_0002"])
            self.assertEqual(payload["deleted_segment_ids"], ["seg_0001"])
            self.assertEqual(payload["keep_spans_ms"], [[0, 2400], [4300, 5900]])
            by_shot = {ov["shot_id"]: ov for ov in payload["overrides"]}
            self.assertIn("shot_000", by_shot)
            self.assertEqual(by_shot["shot_000"]["camera_id"], "cam_host")
            self.assertTrue(by_shot["shot_000"]["locked_by_human"])

    def test_graceful_degradation_without_subtitle_or_video(self) -> None:
        """验证无字幕、无视频、甚至仅传 plan dict 时完全向后兼容不报错。"""
        plan = _make_sample_plan(cameras=["cam_guest", "cam_host", "cam_wide"])
        rendered = render_multicam_review_html(plan, title="仅方案降级测试")
        self.assertIn("仅方案降级测试", rendered)
        self.assertIn("未检测到字幕文件", rendered)
        self.assertIn("双人全景", rendered)
        self.assertIn("frame-placeholder", rendered)
        self.assertNotIn('<video id="mc-video-player"', rendered)
        scrubbed = rendered.replace("http://www.w3.org/2000/svg", "")
        self.assertIsNone(re.search(r"https?://", scrubbed))

    def test_srt_only_fallback_when_no_handoff(self) -> None:
        """验证仅有 edited.srt 无 handoff.json 时自动解析 SRT 生成对白审片行。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = _make_sample_plan(cameras=["cam_guest", "cam_host"])
            (root / "edited.srt").write_text(
                "1\n00:00:00,000 --> 00:00:02,200\n纯 SRT 字幕第一句。\n\n"
                "2\n00:00:02,600 --> 00:00:04,000\n纯 SRT 字幕第二句。\n",
                encoding="utf-8",
            )
            out_html = root / "multicam_review.html"
            rendered = render_multicam_review_html(plan, out_path=out_html, extract_thumbs=False)
            self.assertIn("纯 SRT 字幕第一句。", rendered)
            self.assertIn("纯 SRT 字幕第二句。", rendered)
            self.assertNotIn("未检测到字幕文件", rendered)


if __name__ == "__main__":
    unittest.main()
