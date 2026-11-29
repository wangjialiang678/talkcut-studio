---
name: video-polish
description: "成片视觉包装、动态章节进度条与高亮字幕、双后端透明动效、三档横转竖导播切镜、BGM/音效终混、多画幅封面、可编辑 NLE 工程导出与零服务离线 HTML 四态验收看板。直接承接 talkcut 的 handoff.json (v1) 或任意外部 MP4+SRT 成片，单遍 FFmpeg 复杂滤镜直出节目级成品，内置品牌配置与文案门禁。当用户要给视频加章节进度条、高亮字幕、花字冲击大字、提问卡/人名条、跳切推近、双人访谈竖屏自动切特写、铺 BGM 与转场音效、做 3:4/4:3/16:9 封面、导出剪映/达芬奇/FCP 工程、配置品牌视觉模板或生成离线批量审片看板时使用。关键词：视频包装、章节进度条、字幕特效、花字、动效、人名条、提问卡、双人切镜、横转竖、加BGM、加音效、做封面、剪映草稿、达芬奇工程、FCPXML、审片看板、品牌风格、video-polish。NOT：删减口播句子/去口癖/重排文稿顺序或做原片转码压缩（用 talkcut）；搜索外部空镜素材、截网页/代码例证或维护本地空镜素材库（用 video-broll）；纯 AI 文生视频画面。"
version: "2.0.0"
platform: universal
category: media
author: superbrain
tags: "视频包装,字幕特效,动效,导播切镜,音效,封面,剪映草稿"
metadata:
  display_name: "Video-Polish 视觉包装与导播验收台"
  description_zh: "一站式完成章节条、字幕动效、双人自动切特写、音效混音、三画幅封面与离线批次看板。"
  why_install: "把干净裸片一次单遍渲染成节目级成品，同时产出多平台封面和可进剪映/达芬奇精修的工程文件。"
  features:
    - "Track A（Pillow+ASS）10× 极速动态金色章节进度条与像素测宽防溢屏双行高亮字幕"
    - "Track B 透明动效双后端（本机 rk / Apache-2.0 HyperFrames），覆盖 14 类字幕与剪辑动画"
    - "三档横转竖构图与双人/多人访谈自动切特写（纯 FFmpeg 轻导播 / YuNet+Light-ASD 重导播）"
    - "内置 CC0 核心拟音包、BGM 侧链压低、macOS Vision 抠图三画幅封面与 OTIO/剪映 6.0+ 草稿导出"
    - "Gate 2 文案锁版 + 渲染前静帧目检 + Gate 3 零服务离线 HTML 四态批次验收看板"
  cautions:
    - "Track B 透明动效与重导播/NLE 插件会在首次使用时由 uv 在隔离缓存环境按需懒加载"
    - "品牌配置存于 ~/.talkcut/brands/，严禁在配置中写入任何 API Key 或密钥"
---

# video-polish — 视觉导演、导播切镜与交付验收台

> 导演态定位：接管已定稿底片（`talkcut` 的 `handoff.json` 或任意外部 `MP4 + 可选 SRT`），在不删改一字口播的前提下，以单遍 FFmpeg 合成完成视觉包装、智能切镜、声学终混、三画幅封面、NLE 工程与离线看板交付。

## 四条硬护栏（不可违反）

1. **绝不篡改底片口播**：只做视觉/构图/声学包装；发现口播漏剪或吃字必须退回 `talkcut`，绝不在此硬裁正文。
2. **Gate 2 先锁文案再出片**：任何正式渲染前必须先导出 `画面文字编订.md`（汇总主副标题、章节、高亮词、动效卡片与封面文案）交用户确认；**沉默不是同意**，未写 `copy-status: user-confirmed` 且无 `--approval` 依据禁止正式渲染。
3. **渲染前必做静帧目检**：凡启用 Track B 透明动效、新品牌配色或新封面，全片渲染前必须先抽关键帧静帧 PNG 并目检，确认标题/字幕/动效/水印无压脸、无遮挡、无溢屏。
4. **Gate 3 四态分离，绝不替人勾选**：`machine_qc` 通过绝不等于 `human_review` 通过；AI 与脚本严禁自动把 `human_review` 置为 `approved`。

## 0. 入口与品牌初始化

设 `PE="bash <talkcut_skill目录>/scripts/pe.sh"`（或已全局注册的 `pe`）。支持两种输入：`handoff.json` 目录（主路径）或任意外部 `.mp4` + `--srt`（独立模式，无 SRT 可 `--auto-transcribe` 或 `--visual-only`）。

```bash
$PE brand show --json                                 # 查看生效品牌模板（配色/字体/安全区/水印）
$PE polish init <handoff_or_mp4> --aspect 9:16 --json # 初始化并自动探测旁路契约与双人切镜
```

`pe polish init` 按优先级自动发现 `brand_profile.json`、`camera_plan.json`、`broll_plan.json`（仅合入 `status == "locked"`）、`overlay_spec.json`、`sfx_plan.json`；缺失即零开销跳过。

## 1. 标准 5 步交付工作流

### Step 1 · 双人/多人自动切特写探测与构图选档
- 当源片为横屏（`ar >= 1.2`）→ 目标 `9:16` 竖屏且检出 ≥2 位有效说话人（占比 ≥8% 且 ≥3s）：
  - 若品牌开启 `interview_auto_camera: true`，自动激活默认导播档；否则输出 `interview_camera_prompt` 请用户确认三选一：
    - `center`：横片居中 + 上下渐变（零 CV，保 PPT/代码演示）；
    - `light-director`：固定机位双人纯 FFmpeg 嘴部帧差切特写（默认推荐，20s 级出片）；
    - `heavy-director`：变机位/走动/2–4 人 YuNet + Light-ASD 唇音导播（`uv` 隔离插件）。
- 生成可审可改的镜头表：`$PE polish camera <dir> --framing <tier> --json`。

### Step 2 · Track A / Track B 视觉与声学规划（按需）
- **Track A（80% 日常默认，10× 速）**：Pillow 渐变底图 + ASS `\p1+\t(\clip)` 动态金色章节条 + 像素测宽防溢屏双行高亮字幕，默认套用 `universal_cn` 三端防遮挡安全区。
- **Track B（20% 高光增强）**：按 `overlay_spec.json` (`talkcut.overlay_spec/v1`) 仅渲染稀疏动效窗口（`rk` / Apache-2.0 `HyperFrames` 双后端），渲染前先出静帧目检：`$PE overlay still <dir> --json`。
- **声学与封面**：按需执行 `$PE sfx plan <dir>`（内置 CC0 拟音包 + BGM 侧链压低）与 `$PE cover generate <dir>`（3:4 / 4:3 / 16:9 三画幅 + macOS Vision 抠图）。

### Step 3 · Gate 2 文案编订锁版（强制停顿）
```bash
$PE polish copy export <dir> --out 画面文字编订.md
# 待用户审阅修改并将 copy-status 改为 user-confirmed（或明确口头授权）后执行：
$PE polish copy apply <dir> 画面文字编订.md --approval "<用户确认依据>"
```

### Step 4 · 单遍合成、抽样目检与机器质检
```bash
$PE polish render <dir> --encoder auto --json
```
- 单遍 FFmpeg 复杂滤镜图直出 `bt709` + `+faststart` 成片，自动执行 `-xerror` 全片空解码与 `-16 LUFS / <= -3.0 dBTP` 声学复测；仅改 BGM/SFX 时自动走 `-c:v copy` 秒级音频快路径。
- 目检输出的 `frames/opening.jpg`、`frames/middle.jpg`、`frames/tail.jpg` 与三画幅封面图，确认零遮挡后交付。

### Step 5 · Gate 3 零服务离线看板与 NLE 工程导出
```bash
$PE polish review <dir> --out <review_dir> --open            # 双击 index.html 离线验收，导出 review_decisions.json
$PE polish review <dir> --import review_decisions.json       # 将人工验收结论写回 polish_manifest.json
$PE polish export-nle <dir> --format fcpxml|otio|jianying|all --json  # 导出保留原片时间码余量的 7 轨工程
```

## 2. 专题参考手册（按需读取）

- Track A 安全区/配色/ASS 进度条与 Track B 14 类动效双后端 DSL：[references/visual-tracks-and-fx.md](references/visual-tracks-and-fx.md)
- 三档横转竖构图、双人轻/重导播状态机与 `camera_plan.json` 微调：[references/framing-and-director.md](references/framing-and-director.md)
- 自研 CC0 音效混音、Vision 抠图三画幅封面与 OTIO/FCPXML/剪映 6.0+ 导出：[references/sfx-cover-and-nle.md](references/sfx-cover-and-nle.md)
- 品牌模板与密钥防火墙、Gate 2 文案锁版、SHA-256 增量缓存与 Gate 3 离线看板：[references/qa-and-branding.md](references/qa-and-branding.md)
