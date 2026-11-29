---
name: talkcut
description: "口播、专访与课程实录的文字精剪、前置诊断清洗与广电声学导出工作台（Paper Edit Studio CLI + Web）。支持毫秒级素材探针、iPhone HDR 转 SDR、暗光提亮、茶歇死区粗砍、外录麦音画同步与快捷压缩/抽音频/换封装；支持云端默认与本机零 PyTorch 双模词级 ASR、多遍重读择优、死气压实、1h+ 长视频切主题、独立语义反审、48kHz PCM 6ms 微淡与 -16 LUFS 静态母带导出（1.0–1.5× 微加速）及接缝防吃字回检，输出 edited.mp4 + edited.srt + handoff.json (v1)。当用户要剪口播视频、去口癖停顿、多遍重读择优、长实录切主题、清洗 HDR/暗光/音画不同步原片，或快捷压缩/转码/提取音频时使用。关键词：剪视频、口播剪辑、去口癖、去赘语、重读择优、压死气、文字剪视频、长视频切主题、HDR转SDR、音画同步、压缩视频、提取音频、talkcut、paper edit。NOT：给已剪好成片加章节进度条/字幕特效/动效卡片/双人切特写/BGM音效/封面/离线看板或导剪映/FCPXML工程（用 video-polish）；给视频配空镜、搜画面素材、截网页例证或管理本地空镜库（用 video-broll）；纯语音转写会议纪要不做视频剪辑（用 audio-asr）。"
version: "2.0.0"
platform: universal
category: media
author: superbrain
tags: "视频剪辑,口播,字幕精剪,ASR,去口癖,音频预处理"
metadata:
  display_name: "TalkCut 口播文字精剪台"
  description_zh: "自研云/本地双模词级字幕精剪引擎，含自动预处理、重读择优、语义反审与广电响度导出。"
  why_install: "把拍废的口播、访谈和长课程按文字精准剪干净，无 API Key 也能用本机离线 ASR 全流程跑通。"
  features:
    - "自动检测 iPhone HDR/暗光/茶歇死区并无损预处理，兼带快捷压缩与抽音频"
    - "默认百炼云端词级 ASR，无 Key 自动切换本机 MLX Qwen3 / Sherpa Paraformer 离线转写"
    - "多遍重读自动择优、10ms 死气压实与只捞不改的独立语义反审员"
    - "48kHz PCM 6ms 微淡拼接、-16 LUFS 静态响度校准、1.0–1.5× 保音高微加速与切点回检"
    - "内置轻量确认页与完整 Paper Edit Studio，输出下游标准 handoff.json (v1) 契约"
  cautions:
    - "首次离线转写会按需通过 uv 下载约 260MB–1.4GB 本地语音模型（默认走国内镜像）"
    - "需要本机已安装 ffmpeg 与 uv（macOS 执行 brew install ffmpeg uv）"
---

# talkcut — 口播/访谈/实录文字精剪与声学母带台

核心链路：**自动探针清洗 → 双模词级转写 → 读稿挑段 / 重读择优 / 长片切主题 → 独立语义反审 + Gate 1 人工锁稿 → 广电声学导出（`handoff.json` v1）→ 接缝防吃字回检**。

> **编辑态忠实铁律（绝不可破）**：本技能**只能删词、删句、调顺序、压死气，绝不改写、润色或增造原话**。所有取舍通过 `order` + `rows[].cuts` 驱动真实原声拼接。

## 0. 运行入口与零密钥自检

设 `PE="bash <本skill目录>/scripts/pe.sh"`（默认工作区 `~/talkcut-workspace`，可通过 `TALKCUT_WORKSPACE` 或 `--workspace` 覆写）。首次使用或排障先跑：

```bash
$PE doctor --json
```

- **零 API Key 离线可用**：`pe.sh` 已解除 `DASHSCOPE_API_KEY` 前置硬拦。有百炼 Key 时默认走云端词级 ASR；无 Key 或隐私敏感素材直接加 `--asr-mode local`（或 `--asr-mode auto`）自动切换本机零 PyTorch 引擎（Apple Silicon 走 `mlx-qwen3-asr`，Intel/CPU 走 `sherpa-onnx` Paraformer）。
- 团队品牌配置统一由 `$PE brand init|show|set|sync|audit` 管理（不含任何密钥）。

## 1. 动手前先对齐 3 件事

1. **输入素材**：单/多条视频路径，是否附带提词稿（重读择优）或外录音频（互相关对齐）。
2. **剪辑目标与节奏**：单人口播精剪 / 多遍重读择优 / 1h+ 实录切多主题？目标时长与语速（默认 `1.0×`，常用 `1.1–1.25×`）？
3. **ASR 与确认页偏好**：云端默认还是本地离线？默认开启 Gate 1 网页确认页。

## 2. 按场景选择工作流

### 路径 A：标准口播 / 专访精剪（最常用）
```bash
# 1) 转写（自动毫秒探针：检出 iPhone Dolby Vision HDR 自动转 bt709 SDR 且保留原片音轨）
$PE transcribe 视频.mp4 --asr-mode auto --json
# 2) 读 ~/talkcut-workspace/<id>/transcript.json，写 selection.json（order + rows[].cuts）
#    或由 CLI 自动初选：$PE select <id> --brief "保留高光，去口癖重复" --redline --json
# 3) 独立语义反审防断章取义（只允许最小捞回原句 ID，绝不改字）
$PE semantic-review <id> --json
# 4) Gate 1 人工锁稿（二选一：轻量确认页 / 完整 Studio 看画面听接缝精修）
$PE review <id> --serve --open
$PE studio <id> --open
# 5) 广电声学导出（48kHz PCM 6ms 微淡 + -16 LUFS/-3 dBTP + handoff.json v1）
$PE export <id> --max-gap 280 --speed 1.1 --json
# 6) 导出后秒级空解码 + 响度校验 + 接缝 ±1.5s 防吃字 ASR 回检
$PE qa <id> --asr-mode auto --json
```

### 路径 B：多遍重读口播（有提词稿 / 无提词稿均可）
```bash
$PE transcribe 视频.mp4 --asr-mode auto --json
$PE retake-align <id> [--script 提词稿.md] --cut retake --max-gap 280 --json
$PE review <id> --cut retake --serve --open
$PE export <id> --cut retake --json && $PE qa <id> --cut retake --json
```

### 路径 C：1 小时+ 课程 / 访谈实录切多主题
```bash
$PE prep 实录.mp4 --strip-deadzones --dry-run --json   # 可选：先看茶歇/黑屏死区
$PE transcribe 实录.mp4 --asr-mode auto --json
$PE plan <id> --duration 3-5 --intent cut_fillers,hook_first --json
# 分步精细控：content-map → quotes → cuts --create <name> --from topic:<tid> → budget → compose
```

### 路径 D：前置清洗与快捷媒体运维（不剪内容）
```bash
$PE prep 视频.mp4 --probe --luma --json                # 毫秒探针 + 亮度诊断
$PE prep 视频.mp4 --hdr auto --out sdr.mov             # HDR→SDR (avconvert 优先)
$PE prep 视频.mp4 --brighten bright-documentary --preview 10 --out preview.mp4
$PE prep 视频.mp4 --sync 外录麦.wav --out synced.mp4   # 互相关音画对齐 (-c:v copy)
$PE prep 视频.mp4 --compress --target-mb 50 --out small.mp4
$PE prep 视频.mp4 --extract-audio --format m4a --out audio.m4a
$PE prep 视频.mp4 --remux --to mp4 --out clean.mp4
```

### 路径 E：无人值守一键批处理
```bash
$PE run 视频.mp4 --asr-mode auto --brief "去口癖保留核心观点" --redline --json
```

## 3. 核心契约与下游交接

- **`selection.json` / `cuts/<cut>/edl.json`**：`{"order": ["sentence_0003", ...], "rows": [{"id": "sentence_0003", "cuts": [{"start_token": 4, "end_token": 5}]}]}`。
- **交付产物**（位于 `cuts/<cut>/exports/`）：`edited-*.mp4`、`edited-*.srt` 与 **`handoff.json` (`talkcut.handoff/v1`)**。
- **下游衔接**：
  - 加章节进度条、高亮字幕、透明动效、双人自动切特写、BGM/音效、三画幅封面、离线看板或导剪映/FCPXML → 交接 `handoff.json` 给 **`video-polish`**。
  - 配本地私房空镜、免版权素材、Playwright 网页/代码例证或图解卡 → 交接 `handoff.json` 给 **`video-broll`**。

## 4. 完整命令手册与专题参考（按需读取）

- 全 24 个 CLI 子命令参数速查（含 `prep / transcribe / retake-align / semantic-review / export / qa / brand / doctor`）：[references/commands.md](references/commands.md)
- 前置诊断清洗、HDR→SDR 原声隔离、死区粗砍、外录同步与快捷运维：[references/prep-and-multicam.md](references/prep-and-multicam.md)
- 云端/本地双模 ASR 路由、零 PyTorch 插件、国内镜像与缓存隔离：[references/asr-dual-mode.md](references/asr-dual-mode.md)
- 重读择优、长视频规划、字幕纠错、语义反审与 `pe qa` 防吃字回检：[references/selection-and-qa.md](references/selection-and-qa.md)
