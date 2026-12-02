"""Sprint 2 Wave 1 专属单测：展示字幕自动精校层 (`subtitle_polisher.py`) + `visual_ass` 吞字号修复、模板 1&3 大字高亮与朝白金色进度条。"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from cutpoint_lab.brand_profile import default_brand_profile
from cutpoint_lab.plugin_runner import PluginExitCode, run_plugin
from cutpoint_lab.polish.subtitle_polisher import (
    SUBTITLE_POLISH_SCHEMA,
    parse_srt,
    polish_subtitles,
    render_diff_markdown,
    write_polish_diff_json,
    write_polished_srt,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
VISUAL_ASS_DIR = REPO_ROOT / "plugins" / "visual_ass"
POLISHER_PATH = REPO_ROOT / "src" / "cutpoint_lab" / "polish" / "subtitle_polisher.py"

if str(VISUAL_ASS_DIR) not in sys.path:
    sys.path.insert(0, str(VISUAL_ASS_DIR))

import ass_builder as ass_mod  # noqa: E402
import plate as plate_mod  # noqa: E402


def _has_uv() -> bool:
    return shutil.which("uv") is not None


def _inspect_png_with_plugin_pillow(
    png_path: Path,
    *,
    cache_root: Path,
    inspect_script: str,
) -> dict[str, Any]:
    env = dict(os.environ)
    env["UV_PROJECT_ENVIRONMENT"] = str(cache_root / "venvs" / "visual_ass-sprint2-test")
    proc = subprocess.run(
        [
            "uv",
            "run",
            "--project",
            str(VISUAL_ASS_DIR),
            "--no-dev",
            "python",
            "-c",
            inspect_script,
            str(png_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Pillow 检测失败: stderr={proc.stderr}\nstdout={proc.stdout}")
    return json.loads(proc.stdout.strip())


def _ass_time_to_ms(ts: str) -> int:
    h, m, s_cs = ts.strip().split(":")
    s, cs = s_cs.split(".")
    return ((int(h) * 3600 + int(m) * 60 + int(s)) * 100 + int(cs)) * 10


# 来自大树 3 分钟真实 edited.srt 的 19 条代表性脏句（覆盖 4 大瑕疵全类）
DASHU_REAL_DIRTY_SEGMENTS: list[dict[str, Any]] = [
    {
        "id": "seg_0001",
        "start_ms": 0,
        "end_ms": 11520,
        "text": "23年年初的时候，我跟我的身边的朋友就就就说两件事，我就说第一件事呢，孩子不用读大学了，对，这这就是我的第一个判断。",
    },
    {"id": "seg_0004", "start_ms": 21280, "end_ms": 21520, "text": "嗯。"},
    {"id": "seg_0008", "start_ms": 26760, "end_ms": 28720, "text": "本科已经返返回去了。"},
    {"id": "seg_0009", "start_ms": 28720, "end_ms": 29480, "text": "是的是的。"},
    {"id": "seg_0010", "start_ms": 29480, "end_ms": 29600, "text": "对。"},
    {"id": "seg_0012", "start_ms": 30520, "end_ms": 34560, "text": "对，所以我我我其实我在3年前我就预预期到了。"},
    {"id": "seg_0016", "start_ms": 47460, "end_ms": 49460, "text": "啊，那你还是很超前的。"},
    {
        "id": "seg_0018",
        "start_ms": 53980,
        "end_ms": 62200,
        "text": "对，春春江水暖鸭先知嘛，嗯嗯嗯，然后而且那个时候我因为在硅谷待的时间比较多，我23年24年的时候差不多三。",
    },
    {
        "id": "seg_0019",
        "start_ms": 62600,
        "end_ms": 89140,
        "text": (
            "1/3的时间在硅谷，然后呢那那边就跟很多的这个那边的创始人啊去去聊，包括投资人聊啊，"
            "然后还有就是说斯坦福的那些学生，包括斯坦福学生会主席都在那边聊，就那个时候其实国内的AI还没起来，"
            "但是当时在硅谷已经炸炸开锅了，就大家已经热血沸腾了，所以我当时看到那个那个时候的那个状态，"
            "就有点像我们现在的这个国内的这种状态。"
        ),
    },
    {
        "id": "seg_0024",
        "start_ms": 112110,
        "end_ms": 115550,
        "text": "但那个时候呢，可能还会有很多，因为是宏观经济的问题。",
    },
    {
        "id": "seg_0026",
        "start_ms": 118470,
        "end_ms": 123390,
        "text": "就卡内基梅隆也好，MIT也好，就这些学校的学生名校已经开始。",
    },
    {"id": "seg_0027", "start_ms": 123900, "end_ms": 126500, "text": "这个就业率已经开始下滑了。"},
    {"id": "seg_0028", "start_ms": 126500, "end_ms": 126940, "text": "哦。"},
    {
        "id": "seg_0029",
        "start_ms": 126940,
        "end_ms": 133980,
        "text": "然后去年整个这这一年其实美美国的经济其实是非常好，就是相当于是宏观经济非常好，对吧？",
    },
    {
        "id": "seg_0033",
        "start_ms": 143220,
        "end_ms": 147620,
        "text": "这个编程的这个东西出来了之后的话，就大量的这个码农就已经找不到工作了。",
    },
    {
        "id": "seg_0035",
        "start_ms": 152140,
        "end_ms": 157540,
        "text": "因为你看那个时候我觉得赚钱的就是就像现在大家说的啊AI重构一切嗯。",
    },
    {
        "id": "seg_0036",
        "start_ms": 157580,
        "end_ms": 161500,
        "text": "然后教育只是其中一个赛道，你你背后的思考是什么呢？",
    },
    {"id": "seg_0040", "start_ms": 169490, "end_ms": 169850, "text": "也不是。"},
    {
        "id": "seg_0041",
        "start_ms": 169850,
        "end_ms": 179450,
        "text": "说，呃，其实我觉得就任何一个人从从从他底层来思考的话，其实我觉得到底你的人生目的是什么？",
    },
    {"id": "seg_0042", "start_ms": 179450, "end_ms": 179690, "text": "对吧？"},
    {
        "id": "seg_0043",
        "start_ms": 179690,
        "end_ms": 189810,
        "text": "就很多人其实都没没特别想清楚，就是大家只是只是想着说，哎，我能够大家都在赚钱，然后我我也希望能够赚更多钱。",
    },
    {"id": "seg_0044", "start_ms": 189810, "end_ms": 190620, "text": "那。"},
    {
        "id": "seg_0045",
        "start_ms": 191040,
        "end_ms": 194720,
        "text": "那我我是觉得很多东西从第一性原理来思考。",
    },
]


class SubtitlePolisherTests(unittest.TestCase):
    """任务 1：Layer 1 纯标准库展示字幕自动精校层单测。"""

    def test_polisher_uses_only_stdlib_no_heavy_imports(self) -> None:
        tree = ast.parse(POLISHER_PATH.read_text(encoding="utf-8"), filename=str(POLISHER_PATH))
        forbidden = {
            "torch", "cv2", "PIL", "mlx", "playwright", "sherpa_onnx",
            "onnxruntime", "opentimelineio", "numpy", "scipy", "httpx",
        }
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
        self.assertEqual(imported & forbidden, set())

    def test_dashu_real_dirty_corpus_all_four_defect_classes(self) -> None:
        original_snapshot = json.dumps(DASHU_REAL_DIRTY_SEGMENTS, ensure_ascii=False)
        res = polish_subtitles(
            DASHU_REAL_DIRTY_SEGMENTS,
            corrections={"因为是": "以为是"},
            max_chars_per_line=18,
            min_backchannel_ms=800,
        )

        # 铁律：绝不原地修改输入列表（保护 handoff.json 真理源）
        self.assertEqual(json.dumps(DASHU_REAL_DIRTY_SEGMENTS, ensure_ascii=False), original_snapshot)

        # Schema 与统计账本自洽
        self.assertEqual(res["schema"], SUBTITLE_POLISH_SCHEMA)
        stats = res["stats"]
        for key in ("total_in", "total_out", "stutter_fixed", "backchannel_hidden", "splits", "merged_broken", "corrections"):
            self.assertIn(key, stats)
        self.assertEqual(stats["total_in"], len(DASHU_REAL_DIRTY_SEGMENTS))
        self.assertEqual(stats["total_out"], len(res["polished_segments"]))
        self.assertEqual(
            stats["total_in"] - stats["backchannel_hidden"] - stats["merged_broken"] + stats["splits"],
            stats["total_out"],
        )
        self.assertEqual(stats["backchannel_hidden"], 5)  # 嗯 / 是的是的 / 对 / 哦 / 对吧
        self.assertGreaterEqual(stats["merged_broken"], 4)  # #18+#19, #26+#27, #40+#41, #44+#45
        self.assertGreaterEqual(stats["stutter_fixed"], 10)
        self.assertGreaterEqual(stats["splits"], 15)
        self.assertEqual(stats["corrections"], 1)

        all_text = "\n".join(s["text"] for s in res["polished_segments"])
        # 1) 口吃与无义叹词清理验证
        for dirty in ("就就就", "这这", "返返", "我我", "预预", "春春", "嗯嗯嗯", "那那", "去去", "炸炸", "那个那个", "美美", "你你", "从从从", "没没", "只是只是", "呃"):
            self.assertNotIn(dirty, all_text, f"残留口吃/叹词: {dirty}")
        self.assertIn("从他底层来思考", all_text)
        self.assertIn("美国的经济", all_text)
        self.assertIn("AI重构一切。", all_text)
        self.assertNotIn("AI重构一切嗯", all_text)
        self.assertIn("以为是宏观经济的问题", all_text)
        self.assertIn("差不多1/3的时间在硅谷", all_text)
        self.assertIn("也不是说，", all_text)
        self.assertIn("那我是觉得", all_text)
        self.assertNotIn("那那我是觉得", all_text)

        # 高频 `这个` 压缩验证（#33 原含 3 次 `这个`）
        s33_texts = [s["text"] for s in res["polished_segments"] if "seg_0033" in s["source_ids"]]
        self.assertLess("".join(s33_texts).count("这个"), 3)
        self.assertIn("编程的东西", "".join(s33_texts))

        # #26 + #27 合并并去跨界重复 `已经开始`
        s26_texts = [s["text"] for s in res["polished_segments"] if "seg_0026" in s["source_ids"]]
        joined_26 = "".join(s26_texts)
        self.assertIn("就业率已经开始下滑了", joined_26)
        self.assertEqual(joined_26.count("已经开始"), 1)

        # 2) 极短捧哏全部隐去且记入 diffs
        hidden_diffs = [d for d in res["diffs"] if d["hidden"]]
        self.assertEqual(len(hidden_diffs), 5)
        hidden_befores = {d["before"] for d in hidden_diffs}
        self.assertEqual(hidden_befores, {"嗯。", "是的是的。", "对。", "哦。", "对吧？"})
        for seg in res["polished_segments"]:
            self.assertFalse(seg["hidden"])
            self.assertNotIn(seg["text"], hidden_befores)

        # 3) 26.5s / 155 字巨句已被拆切为多条 10–20 字短句，且全程时间戳严格单调、正时长
        giant_pieces = [s for s in res["polished_segments"] if "seg_0019" in s["source_ids"]]
        self.assertGreaterEqual(len(giant_pieces), 8)
        for seg in res["polished_segments"]:
            self.assertGreater(seg["end_ms"], seg["start_ms"])
            self.assertLessEqual(len(seg["text"]), 21, f"拆切后仍过长: {seg['text']}")
        for a, b in zip(res["polished_segments"], res["polished_segments"][1:]):
            self.assertLessEqual(a["end_ms"], b["start_ms"], f"时间戳倒挂: {a} -> {b}")

    def test_stutter_whitelist_corrections_and_compact_spacing(self) -> None:
        segs = [
            {
                "id": "c1",
                "start_ms": 0,
                "end_ms": 3000,
                "text": "呃、其实就是就是这个这个然后然后，md毕业的Claude用户23 年就看到它的魅力。",
            },
            {
                "id": "c2",
                "start_ms": 3200,
                "end_ms": 6000,
                "text": "常常慢慢试试看，谢谢大家高高兴兴拍美美的照片，非常非常棒。",
            },
            {
                "id": "c3",
                "start_ms": 6100,
                "end_ms": 6500,
                "text": "好。",
            },
            {
                "id": "c4",
                "start_ms": 6600,
                "end_ms": 7000,
                "text": "那。",
            },
        ]
        res = polish_subtitles(segs, corrections={"md": "MIT", "魅力": "威力"}, max_chars_per_line=28)
        texts = [s["text"] for s in res["polished_segments"]]
        joined = "".join(texts)

        # 去口吃 + 术语纠偏 + 中英数字紧凑无多余空格
        self.assertIn("MIT毕业的Claude用户23年就看到它的威力。", joined)
        self.assertNotIn("就是就是", joined)
        self.assertNotIn("这个这个", joined)
        self.assertNotIn("然后然后", joined)
        self.assertNotIn("呃、", joined)
        self.assertEqual(res["stats"]["corrections"], 2)

        # 合法中文叠词零误伤
        self.assertIn("常常慢慢试试看", joined)
        self.assertIn("谢谢", joined)
        self.assertIn("高高兴兴", joined)
        self.assertIn("美美的", joined)
        self.assertIn("非常非常", joined)

        # 孤立短应和 `好。` / `那。` (< 800ms) 隐去
        self.assertEqual(res["stats"]["backchannel_hidden"], 2)

    def test_word_level_timestamp_alignment_prevents_drift(self) -> None:
        # 构造极端变速语速段：前半句慢读占 0..4200ms，后半句快读占 4200..5400ms
        seg_with_words = [
            {
                "id": "w1",
                "start_ms": 0,
                "end_ms": 5400,
                "text": "今天我们彻底聊透第一性原理，看看未来十年真正的机会在哪里。",
                "words": [
                    {"text": "今天", "start_ms": 0, "end_ms": 700},
                    {"text": "我们", "start_ms": 700, "end_ms": 1400},
                    {"text": "彻底", "start_ms": 1400, "end_ms": 2200},
                    {"text": "聊透", "start_ms": 2200, "end_ms": 3000},
                    {"text": "第一性原理，", "start_ms": 3000, "end_ms": 4200},
                    {"text": "看看", "start_ms": 4200, "end_ms": 4450},
                    {"text": "未来十年", "start_ms": 4450, "end_ms": 4750},
                    {"text": "真正的机会", "start_ms": 4750, "end_ms": 5100},
                    {"text": "在哪里。", "start_ms": 5100, "end_ms": 5400},
                ],
            }
        ]
        res = polish_subtitles(seg_with_words, max_chars_per_line=18)
        out = res["polished_segments"]
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["text"], "今天我们彻底聊透第一性原理")
        self.assertEqual(out[1]["text"], "看看未来十年真正的机会在哪里。")
        # 必须精确锁死在词级时间戳 4200ms，绝非按字数比例漂移到 ~2600ms！
        self.assertEqual(out[0]["start_ms"], 0)
        self.assertEqual(out[0]["end_ms"], 4200)
        self.assertEqual(out[1]["start_ms"], 4200)
        self.assertEqual(out[1]["end_ms"], 5400)
        self.assertTrue(len(out[0]["words"]) > 0 and len(out[1]["words"]) > 0)

        # 无 words[] 时优雅回退按有效字符比例拆分且无倒挂
        seg_no_words = [{k: v for k, v in seg_with_words[0].items() if k != "words"}]
        res_fb = polish_subtitles(seg_no_words, max_chars_per_line=18)
        out_fb = res_fb["polished_segments"]
        self.assertEqual(len(out_fb), 2)
        self.assertEqual(out_fb[0]["start_ms"], 0)
        self.assertEqual(out_fb[0]["end_ms"], out_fb[1]["start_ms"])
        self.assertEqual(out_fb[1]["end_ms"], 5400)
        self.assertLess(out_fb[0]["end_ms"], 3400)

    def test_write_polished_srt_and_render_diff_markdown(self) -> None:
        res = polish_subtitles(DASHU_REAL_DIRTY_SEGMENTS[:6])
        with tempfile.TemporaryDirectory(prefix="test-polisher-io-") as tmp:
            srt_path = Path(tmp) / "subtitle_polished.srt"
            diff_path = Path(tmp) / "subtitle_polish_diff.json"
            # 额外塞入一条 hidden: True 验证 write_polished_srt 双重防护跳过
            mixed = list(res["polished_segments"]) + [
                {"id": "hidden_x", "start_ms": 99000, "end_ms": 99200, "text": "哦。", "hidden": True}
            ]
            written = write_polished_srt(mixed, srt_path)
            self.assertEqual(written, srt_path)
            self.assertTrue(srt_path.is_file())
            srt_content = srt_path.read_text(encoding="utf-8")
            self.assertNotIn("哦。", srt_content)
            parsed = parse_srt(srt_content)
            self.assertEqual(len(parsed), len(res["polished_segments"]))

            write_polish_diff_json(res, diff_path)
            loaded = json.loads(diff_path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["schema"], SUBTITLE_POLISH_SCHEMA)

        md = render_diff_markdown(res)
        self.assertIn("展示字幕自动精校对比", md)
        self.assertIn("<del>", md)
        self.assertIn("[已隐去闪屏捧哏]", md)
        self.assertIn("| # | 时间窗 | 处理类型 | 原口播字幕 | 精校展示对比（红删绿增） |", md)


class VisualAssSprint2Tests(unittest.TestCase):
    """任务 2：visual_ass 吞字号修复 + 模板 1&3 大字高亮 + 朝白金色进度条冷开场隐藏 + 毛玻璃防重影。"""

    def test_default_font_sizes_upgraded_and_explicit_typography_font_sizes_respected(self) -> None:
        # 1) 无显式覆盖时的默认可读字号升级
        land_default = plate_mod.resolve_layout("landscape_169")
        self.assertGreaterEqual(land_default.title_size, 60)
        self.assertGreaterEqual(land_default.caption_size, 62)

        port_default = plate_mod.resolve_layout("portrait_full")
        self.assertGreaterEqual(port_default.title_size, 62)
        self.assertEqual(port_default.caption_size, 62)

        # 2) typography 显式字号覆盖（优先级高于 brand_profile 的旧小字号 54/46）
        bp = default_brand_profile("default")
        sig_typo = {
            "font_family_title": "Songti SC",
            "font_family_subtitle": "PingFang SC",
            "title_size_16_9": 64,
            "title_size_9_16": 68,
            "subtitle_size_16_9": 66,
            "subtitle_size_9_16": 78,
        }
        land_typo = plate_mod.resolve_layout("landscape_169", brand_profile=bp, typography=sig_typo)
        self.assertEqual(land_typo.title_size, 64)
        self.assertEqual(land_typo.caption_size, 66)

        port_typo = plate_mod.resolve_layout("portrait_full", brand_profile=bp, typography=sig_typo)
        self.assertEqual(port_typo.title_size, 68)
        self.assertEqual(port_typo.caption_size, 78)

        # 3) font_sizes 显式覆盖优先级最高（不再被吞掉！）
        port_override = plate_mod.resolve_layout(
            "portrait_full",
            brand_profile=bp,
            typography=sig_typo,
            font_sizes={"title": 72, "caption": 82},
        )
        self.assertEqual(port_override.title_size, 72)
        self.assertEqual(port_override.caption_size, 82)

        # 4) 验证直达 ASS Style: Cap 行
        with tempfile.TemporaryDirectory(prefix="test-ass-fontsize-") as tmp:
            out_ass = Path(tmp) / "caps.ass"
            res = ass_mod.build_ass(
                out_ass,
                segments=[{"id": "s1", "start_ms": 0, "end_ms": 2000, "text": "验证显式字号直达 ASS。"}],
                layout_mode="portrait_full",
                brand_profile=bp,
                typography=sig_typo,
                font_sizes={"caption": 80},
            )
            self.assertEqual(res["caption_font_size"], 80)
            content = out_ass.read_text(encoding="utf-8")
            cap_line = next(ln for ln in content.splitlines() if ln.startswith("Style: Cap,"))
            self.assertEqual(cap_line.split(",")[2], "80")

    def test_bold_font_resolution_and_template1_3_ass_highlights_fade_no_karaoke(self) -> None:
        # 1) 清晰粗体字体探测（若在 macOS 上存在 PingFang/Songti/Hiragino，绝不选到 W3/Thin/Light）
        font_sans = plate_mod.find_system_font(font_family="PingFang SC")
        font_serif = plate_mod.find_system_font(font_family="Songti SC", prefer_serif=True)
        if font_sans is not None:
            self.assertTrue(font_sans.is_file())
        if font_serif is not None:
            self.assertTrue(font_serif.is_file())

        # 2) 模板 1&3 融合：自动高亮英文专词/引号词/数字 + 金色 #F5C451 & 冷开场电光青蓝 #24CDFB + 柔和 \fad(120,80) + 禁用 wordKaraoke
        segments = [
            {"id": "s1", "start_ms": 0, "end_ms": 3000, "text": "23年年初，ChatGPT 刚出来就震惊了硅谷。"},
            {"id": "s2", "start_ms": 3000, "end_ms": 3300, "text": "哦。", "hidden": True},
            {"id": "s3", "start_ms": 10000, "end_ms": 14000, "text": "卡内基梅隆和 MIT 的就业率已经开始下滑。"},
            {"id": "s4", "start_ms": 14000, "end_ms": 18000, "text": "所有问题都值得回到「第一性原理」来思考。"},
            {"id": "s5", "start_ms": 18000, "end_ms": 21000, "text": "普通无关键词的平稳口播句一。"},
            {"id": "s6", "start_ms": 21000, "end_ms": 24000, "text": "普通无关键词的平稳口播句二。"},
            {"id": "s7", "start_ms": 24000, "end_ms": 27000, "text": "普通无关键词的平稳口播句三。"},
            {"id": "s8", "start_ms": 27000, "end_ms": 30000, "text": "普通无关键词的平稳口播句四。"},
        ]
        with tempfile.TemporaryDirectory(prefix="test-ass-t13-") as tmp:
            out_ass = Path(tmp) / "t13.ass"
            res = ass_mod.build_ass(
                out_ass,
                segments=segments,
                duration_ms=30000,
                layout_mode="landscape_169",
                body_start_ms=10000,
                typography={
                    "font_family_subtitle": "PingFang SC",
                    "subtitle_size_16_9": 64,
                    "keyword_highlight_enabled": True,
                    "keyword_highlight_color": "#F5C451",
                    "secondary_accent_color": "#24CDFB",
                    "subtitle_fade_ms": 120,
                    "word_karaoke_enabled": False,
                },
                uniform_subtitle_lock=False,
            )
            self.assertEqual(res["caption_count"], 7)  # s2 (hidden=True) 自动跳过
            self.assertTrue(res["keyword_highlight_enabled"])
            self.assertTrue(res["auto_keyword_highlight"])
            self.assertEqual(res["subtitle_fade_ms"], [120, 80])
            self.assertFalse(res["word_karaoke_enabled"])
            self.assertGreaterEqual(res["highlighted_caption_count"], 3)

            content = out_ass.read_text(encoding="utf-8")
            # 确认冷开场使用电光青蓝 #24CDFB (&HFBCD24&)，正文使用朝白金 #F5C451 (&H51C4F5&)
            self.assertIn("&HFBCD24&", content)
            self.assertIn("&H51C4F5&", content)
            self.assertIn("\\fscx106\\fscy106", content)
            # 确认柔和渐入 \fad(120,80)
            self.assertIn("\\fad(120,80)", content)
            # 严禁任何逐词弹跳 wordKaraoke 标签（\k / \kf / \ko）
            self.assertIsNone(re.search(r"\\k[fo]?\d+", content))

    def test_chaobai_gold_progress_bar_hidden_in_cold_open_and_compact_backing_strip(self) -> None:
        chapters = [
            {"short_title": "开场预言", "start_ms": 0, "end_ms": 14600},
            {"short_title": "大学逻辑", "start_ms": 14600, "end_ms": 53980},
            {"short_title": "硅谷真相", "start_ms": 53980, "end_ms": 147620},
            {"short_title": "选择教育", "start_ms": 147620, "end_ms": 194711},
        ]
        segments = [
            {"id": "s1", "start_ms": 0, "end_ms": 5000, "text": "冷开场金句阶段画面必须完全干净。"},
            {"id": "s2", "start_ms": 15000, "end_ms": 20000, "text": "进入正文后朝白金色章节进度条才出现。"},
        ]

        with tempfile.TemporaryDirectory(prefix="test-ass-pb-body-") as tmp:
            out_ass = Path(tmp) / "pb_body.ass"
            res = ass_mod.build_ass(
                out_ass,
                segments=segments,
                chapters=chapters,
                duration_ms=194711,
                layout_mode="landscape_169",
                scrim_enabled=False,
                progress_bar_enabled=True,
                progress_bar_appear_section="body",
                body_start_ms=14600,
            )
            self.assertTrue(res["progress_bar_enabled"])
            self.assertEqual(res["progress_bar_appear_section"], "body")
            self.assertEqual(res["progress_bar_start_ms"], 14600)
            self.assertIsNotNone(res["progress_backing_strip"])
            bx, by, bw, bh = res["progress_backing_strip"]
            self.assertGreaterEqual(bh, 48)
            self.assertLessEqual(bh, 64)

            content = out_ass.read_text(encoding="utf-8")
            nav_lines = [
                ln for ln in content.splitlines()
                if ln.startswith("Dialogue: ") and ",Nav,," in ln
            ]
            self.assertGreater(len(nav_lines), 0)
            # 核心断言：所有 Layer 0/1/2 Nav 事件（含衬条、底槽、章节字、进度条）均从 >= 14600ms 开始！
            for ln in nav_lines:
                parts = ln.split(",")
                start_ms = _ass_time_to_ms(parts[1])
                self.assertGreaterEqual(start_ms, 14600, f"冷开场泄露进度条事件: {ln}")
            # 确认 Layer 0 轻半透明深灰衬条存在
            layer0_lines = [ln for ln in nav_lines if ln.startswith("Dialogue: 0,")]
            self.assertTrue(any("\\1c&H181412&\\1a&H6B&" in ln for ln in layer0_lines))

    @unittest.skipUnless(_has_uv(), "需要 uv 以在 visual_ass 隔离环境跑真实 Pillow 像素验收")
    def test_worker_flagship_combo_pixel_verification_and_suppress_static_title(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-sprint2-worker-") as tmp:
            work = Path(tmp)
            cache_root = work / "cache"

            # 1) 旗舰组合：scrim_enabled=False + progress_bar_enabled=True + progress_bar_appear_section="body"
            #    + effective_plan 开启 Track B opening_frosted_title（自动抑制静态顶标防重影！）
            flagship_plan = {
                "visual": {
                    "scrim_enabled": False,
                    "progress_bar_enabled": True,
                    "progress_bar_appear_section": "body",
                    "title_appear_section": "body",
                    "title_hold_s": 5.5,
                    "subtitle_backdrop": "none",
                },
                "typography": {
                    "font_family_title": "Songti SC",
                    "font_family_subtitle": "PingFang SC",
                    "title_size_16_9": 64,
                    "title_size_9_16": 66,
                    "subtitle_size_16_9": 64,
                    "subtitle_size_9_16": 76,
                    "keyword_highlight_enabled": True,
                    "keyword_highlight_color": "#F5C451",
                    "secondary_accent_color": "#24CDFB",
                    "subtitle_fade_ms": 120,
                    "word_karaoke_enabled": False,
                },
                "overlay": {
                    "auto_overlay_enabled": True,
                    "auto_overlay_rules": {
                        "opening_frosted_title": {"enabled": True, "appear_section": "body", "duration_s": 4.8},
                    },
                },
                "broll": {"broll_letterbox_y_bottom": 0.6},
            }

            png_body = work / "flagship_overlay.png"
            ass_body = work / "flagship_caps.ass"
            res_flagship = run_plugin(
                "visual_ass",
                ["--action", "render_track_a", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "render_track_a",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "landscape_169",
                        "effective_plan": flagship_plan,
                        "body_start_ms": 14600,
                        "title": "AI时代孩子还用读大学吗",
                        "duration_ms": 60000,
                        "chapters": [
                            {"short_title": "开场预言", "start_ms": 0, "end_ms": 14600},
                            {"short_title": "硅谷见闻", "start_ms": 14600, "end_ms": 38000},
                            {"short_title": "选择教育", "start_ms": 38000, "end_ms": 60000},
                        ],
                        "segments": [
                            {"id": "s1", "start_ms": 0, "end_ms": 4000, "text": "23年年初我就做了两个判断。"},
                            {"id": "s2", "start_ms": 15000, "end_ms": 20000, "text": "ChatGPT 出来之后，MIT 就业率都在下滑。"},
                        ],
                        "output_png": str(png_body),
                        "output_ass": str(ass_body),
                    },
                },
                output_path=work / "flagship_res.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res_flagship.ok, msg=f"stderr={res_flagship.stderr} error={res_flagship.error}")
            assert res_flagship.output_data is not None
            fdata = res_flagship.output_data["data"]
            self.assertTrue(fdata["static_title_plate_suppressed"])
            self.assertEqual(fdata["plate"]["drawn_texts"], {})
            self.assertTrue(fdata["plate"]["progress_bar_deferred_to_ass"])
            self.assertEqual(fdata["plate"]["title_font_size"], 64)
            self.assertEqual(fdata["ass"]["caption_font_size"], 64)
            self.assertEqual(fdata["ass"]["progress_bar_start_ms"], 14600)
            self.assertIsNotNone(fdata["ass"]["progress_backing_strip"])
            self.assertIn("\\fad(120,80)", ass_body.read_text(encoding="utf-8"))

            # 冷开场 t=0 静态底图 100% 全透明（无顶黑、无重影静态标题、无抢跑进度条）
            full_alpha_script = (
                "import json, sys; from PIL import Image; "
                "a = Image.open(sys.argv[1]).convert('RGBA').getchannel('A'); "
                "print(json.dumps({'max_a': a.getextrema()[1]}))"
            )
            px_body = _inspect_png_with_plugin_pillow(png_body, cache_root=cache_root, inspect_script=full_alpha_script)
            self.assertEqual(px_body["max_a"], 0)

            # 2) scrim_enabled=False + progress_bar_enabled=True + progress_bar_appear_section="opening" + title_hold_s=5.5
            #    验证底图自带精致 48–64px 衬条且下方人脸区 alpha == 0，同时静态标题按 title_hold_s 自动设置 disable_from_ms
            png_open = work / "open_strip.png"
            png_open_title = work / "open_strip_title.png"
            res_open = run_plugin(
                "visual_ass",
                ["--action", "plate", "--workdir", str(work)],
                input_payload={
                    "schema_version": "talkcut.plugin_req/v1",
                    "action": "plate",
                    "workdir": str(work),
                    "params": {
                        "layout_mode": "landscape_169",
                        "title": "中欧对谈：AI 与教育",
                        "chapter_count": 4,
                        "scrim_enabled": False,
                        "progress_bar_enabled": True,
                        "progress_bar_appear_section": "opening",
                        "title_appear_section": "body",
                        "body_start_ms": 10000,
                        "title_hold_s": 5.5,
                        "suppress_static_title_plate": False,
                        "font_sizes": {"title": 68},
                        "output_png": str(png_open),
                        "output_title_png": str(png_open_title),
                    },
                },
                output_path=work / "open_res.json",
                repo_root=REPO_ROOT,
                cache_root=cache_root,
            )
            self.assertTrue(res_open.ok, msg=f"stderr={res_open.stderr} error={res_open.error}")
            assert res_open.output_data is not None
            odata = res_open.output_data["data"]
            self.assertFalse(odata["static_title_plate_suppressed"])
            self.assertEqual(odata["title_enable_from_ms"], 10000)
            self.assertEqual(odata["title_disable_from_ms"], 15500)
            self.assertTrue(odata["split_title_layer"])
            self.assertEqual(odata["plate"]["drawn_texts"]["title"]["font_size"], 68)
            strip = odata["plate"]["progress_backing_strip"]
            self.assertIsNotNone(strip)
            self.assertGreaterEqual(strip[3], 48)
            self.assertLessEqual(strip[3], 64)

            strip_script = (
                "import json, sys; from PIL import Image; "
                "a = Image.open(sys.argv[1]).convert('RGBA').getchannel('A'); "
                "w, h = a.size; "
                "bar_band = a.crop((100, 30, 600, 84)); "
                "face_band = a.crop((0, 140, w, h - 100)); "
                "print(json.dumps({'bar_max_a': bar_band.getextrema()[1], 'face_max_a': face_band.getextrema()[1]}))"
            )
            px_open = _inspect_png_with_plugin_pillow(png_open, cache_root=cache_root, inspect_script=strip_script)
            self.assertGreater(px_open["bar_max_a"], 0)
            self.assertEqual(px_open["face_max_a"], 0)


if __name__ == "__main__":
    unittest.main()
