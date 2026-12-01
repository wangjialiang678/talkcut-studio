---
name: talkcut
description: "口播、专访与课程实录的文字精剪、物理多机位导播、5 类声道级口癖微切、前置清洗（HDR/暗光/音画同步/压缩）与广电声学导出工作台（云端/零密钥本地双模词级 ASR），输出 edited.mp4 + handoff.json (v1)。NOT：加视觉模板/字幕精校/动效/BGM/封面/看板或导包装 NLE（用 video-polish）；配空镜或管空镜库（用 video-broll）；纯会议转写（用 audio-asr）。"
version: "3.1.0"
platform: universal
category: media
author: superbrain
tags: "视频剪辑,口播,多机位导播,字幕精剪,ASR,去口癖,音频预处理"
metadata:
  display_name: "TalkCut 口播与多机位文字精剪台"
  description_zh: "自研云/本地双模词级字幕精剪与物理多机位导播引擎，含 5 类全口癖 RMS 谷底微切、自动预处理与广电响度导出。"
  why_install: "把拍废的单机口播与多机位访谈按文字精准剪干净并物理切除声道口癖，无 API Key 也能用本机离线 ASR 全流程跑通。"
  features:
    - "自动检测 iPhone HDR/暗光/茶歇死区并无损预处理，兼带快捷压缩与抽音频"
    - "默认百炼云端词级 ASR，无 Key 自动切换本机 MLX Qwen3 / Sherpa Paraformer 离线转写"
    - "物理 2–4 机位自动同步、导播切镜、跳切遮罩与默认开启的 5 类声道级口癖 RMS 谷底微切"
    - "多遍重读自动择优、10ms 死气压实与只捞不改的独立语义反审员"
    - "内置紧凑 Gate 1 确认页与免 state.json 兼容多机位的 Paper Edit Studio，输出 handoff.json (v1)"
  cautions:
    - "首次离线转写会按需通过 uv 下载约 260MB–1.4GB 本地语音模型（默认走国内镜像）"
    - "macOS 建议安装 ffmpeg-full（含 libass）并前置其 bin 到 PATH，便于下游硬烧字幕与高质量滤镜"
---

# talkcut — 口播/访谈/多机位文字精剪与声学母带台

核心链路：**自动探针清洗 → 双模词级转写 → 读稿挑段 / 多机位导播 / 重读择优 → 独立语义反审 + Gate 1 人工锁稿 → 声道级 5 类口癖微切 + 广电声学导出（`handoff.json` v1）→ 接缝防吃字回检**。

> **编辑态忠实铁律（绝不可破）**：本技能**只能删词、删句、调顺序、压死气与切口癖，绝不改写、润色或增造原话**。所有取舍驱动真实原声拼接。

## 0. 运行入口、环境前置与零密钥自检

设 `PE="bash <本skill目录>/scripts/pe.sh"`（默认工作区 `~/talkcut-workspace`，可通过 `TALKCUT_WORKSPACE` 或 `--workspace` 覆写）。首次使用或排障先跑：

```bash
$PE doctor --json
```

- **macOS `ffmpeg-full` 前置提示**：Homebrew 默认 `ffmpeg` 不含 `libass`；建议安装 `brew install ffmpeg-full` 并将 `/opt/homebrew/opt/ffmpeg-full/bin` 前置至 `PATH`，确保全链路滤镜与下游字幕烧录就绪。
- **零 API Key 离线可用**：有百炼 Key 时默认走云端词级 ASR；无 Key 或隐私敏感素材加 `--asr-mode local`（或 `auto`）自动切本机零 PyTorch 引擎（Apple Silicon 走 `mlx-qwen3-asr`，Intel/CPU 走 `sherpa-onnx` Paraformer）。
- **Studio 免 `state.json` 打开多机位项目**：`$PE studio <id> --open` 已原生兼容无 `state.json` 的物理多机位项目，可直接加载 `handoff.json` 审看并衔接 Gate 2 包装。

## 1. 动手前先对齐 3 件事

1. **输入素材**：单机口播 / 2–4 机位物理多机位访谈？是否附带提词稿（重读择优）或外录麦（互相关对齐）？
2. **剪辑目标与节奏**：标准精剪 / 多机位切镜 / 多遍重读 / 1h+ 实录切多主题？是否开启默认声道级口癖微切（`--trim-fillers`）？
3. **ASR 与确认页偏好**：云端默认还是本地离线？Gate 1 默认紧凑纯文字确认页（不批量抽 45 张大图拖慢审片）。

## 2. 按场景选择工作流

### 路径 A：标准单机口播 / 专访精剪（默认 3–5 分钟 + 金句置顶）
```bash
$PE transcribe 视频.mp4 --asr-mode auto --json
# 默认启用全套 3–5 分钟短视频筛选与金句置顶（hook_first + 6 条默认意图；纯保守顺叙删句才改用 select）
$PE plan <id> --no-split --duration 3-5 --json
$PE semantic-review <id> --cut ai-plan --auto-apply --json
# Gate 1 硬规矩：必须拉起交互网页并自动打开浏览器让用户逐条勾选，严禁只发静态 HTML 路径
$PE studio <id> --open                   # 或 $PE review <id> --cut ai-plan --serve --open
$PE export <id> --cut ai-plan --max-gap 280 --speed 1.1 --json
$PE qa <id> --cut ai-plan --asr-mode auto --json
```

### 路径 B：物理 2–4 机位双人访谈自动导播（v3.1 主路径）
```bash
# 1) 分卷拼接与自适应漂移同步 -> multicam_sync.json
$PE multicam sync --cam cam_a:host=a.mp4 --cam cam_b:guest=b.mp4 --project <id> --json
# 2) 确定性导播规划（支持桥接 Paper Edit handoff 隐藏跳切 + 扫描敏感红区）-> multicam_plan.json
$PE multicam plan <id> --handoff handoff.json --transcript transcript.json --cut multicam --json
# 3) Gate 1 紧凑纯文字审看与切镜（默认不批量抽 45 张缩略图，秒开审片）
$PE multicam review multicam_plan.json --out multicam_review.html --open --json
# 4) 锁死母带渲染（默认开启 5 类声道级全口癖 RMS 谷底微切 --trim-fillers，可 --no-trim-fillers 关闭）
$PE multicam render multicam_plan.json --out final.mp4 --handoff-out handoff.json --json
# 5) 独立快捷命令：先 --dry-run 预演，再输出新 Cut（不覆盖原 Cut；微切后须重验 NLE 与空镜锚点）
$PE multicam trim-fillers <project_id> --cut <cut> --dry-run --json
$PE multicam trim-fillers <project_id> --cut <cut> --out-cut <new_cut> --json
```

### 路径 C：多遍重读择优（有/无提词稿均可）
```bash
$PE transcribe 视频.mp4 --asr-mode auto --json
$PE retake-align <id> [--script 提词稿.md] --cut retake --apply --json
$PE review <id> --cut retake --serve --open
$PE export <id> --cut retake --max-gap 280 --json && $PE qa <id> --cut retake --json
```

### 路径 D：1 小时+ 实录切多主题 & 前置清洗运维
```bash
$PE prep 实录.mp4 --strip-deadzones --dry-run --json
$PE transcribe 实录.mp4 --asr-mode auto --json
$PE plan <id> --duration 3-5 --intent cut_fillers,hook_first --json
# 快捷运维：--probe / --hdr auto / --brighten / --sync 外录麦.wav / --compress / --extract-audio / --remux
```

## 3. 核心契约与下游交接

- **当前 Cut / Gate 状态与上下游交接**：通过 `$PE studio <id> --open` 统一核对当前 Cut 版本与 Gate 1/B/2/3 状态；本阶段只负责原话精剪与声学母带定稿（Gate 1），定稿并完成 `trim-fillers` 后向下游交接 `handoff.json`。
- **交付产物**（位于 `cuts/<cut>/exports/`）：`edited-*.mp4`、`edited-*.srt` 与 **`handoff.json` (`talkcut.handoff/v1`)**（物理多机位带 `picture_locked: true` 防下游二次虚拟裁切）。
- **下游衔接**：
  - 加旗舰风格模板（`signature-interview-v1`）、毛玻璃人名条、金句动效、BGM/SFX、三画幅封面与离线看板 → 交接 `handoff.json` 给 **`video-polish`**。
  - 配私房空镜、免版权素材或网页实证 → 交接**已定稿且完成 `trim-fillers` 后的 `handoff.json`** 给 **`video-broll`**（时间轴收缩后须重新锚定空镜防抢拍）。

## 4. 完整命令手册与专题参考（按需读取）

- 全 CLI 子命令参数速查：[references/commands.md](references/commands.md)
- 前置诊断清洗、HDR→SDR 与物理多机位导播（含 `trim-fillers`）：[references/prep-and-multicam.md](references/prep-and-multicam.md)
- 云端/本地双模 ASR 路由、零 PyTorch 插件、国内镜像与缓存隔离：[references/asr-dual-mode.md](references/asr-dual-mode.md)
- 重读择优、长视频规划、字幕纠错、语义反审与 `pe qa` 防吃字回检：[references/selection-and-qa.md](references/selection-and-qa.md)
