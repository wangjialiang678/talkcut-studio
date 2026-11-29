# 01 · 总契约与平台架构详细设计（100% 自研 · 零外部 Skill 依赖版）

> **角色**：总契约与平台架构设计师  
> **适用范围**：`AI视频剪辑工具`（`cutpoint_lab` / `pe` CLI）全栈自研视频剪辑套件  
> **运行目标**：Michael + 超脑小团队（主力 macOS Apple Silicon，全面兼容 Intel Mac 与无 API Key 离线成员）  
> **硬性红线**：**零外部 Skill 依赖**（不引用任何 LovStudio `lov-*`、开源第三方 Skill 或未受控外部 CLI 包装）；全部核心能力内化重构为统一单仓、四层物理隔离、版本化文件契约驱动的自研体系。

---

## 目录

1. [零外部依赖的最终 Skill 拓扑确认](#1-零外部依赖的最终-skill-拓扑确认)
2. [完整单仓目录树与四层隔离边界](#2-完整单仓目录树与四层隔离边界)
3. [全部 6 份版本化 JSON Schema（v1 精确字段定义 + 完整示例）](#3-全部-6-份版本化-json-schemav1-精确字段定义--完整示例)
4. [SHA-256 增量缓存与失效 DAG](#4-sha-256-增量缓存与失效-dag)
5. [插件子进程调用协议（`plugin_runner.py` 规范）](#5-插件子进程调用协议plugin_runnerpy-规范)
6. [团队成员零门槛安装与升级指南](#6-团队成员零门槛安装与升级指南)

---

## 1. 零外部依赖的最终 Skill 拓扑确认

### 1.1 为什么全部能力 100% 内化后依然只需且仅需 3 个自研 Skill？

按 2026 Agent Skills 开放标准（AAIF）三阶段披露模型，**代码模块粒度 ≠ Skill 粒度**：
- **常驻上下文税**：每个 Skill 的 `name + description` 永久占用所有会话的路由表预算；每多拆一个视频相关 Skill，触发词碰撞概率呈 $O(N^2)$ 上升。
- **真正决定拆分边界的只有 3 件事**：① **用户独立意图正交**、② **AI 认知护栏方向相反**、③ **存在跨会话人工拍板墙（HITL Gate）且墙前产物独立可交付**。

基于此，即使把原本依赖的外部能力（前置清洗与常用 FFmpeg 运维、品牌规范与文案门禁、音效库与混音、多画幅封面与人像抠图、双后端透明动效、`clipify` 轻切镜与 YuNet/Light-ASD 重导播、NLE 工程导出）**100% 内化自研**，系统依然严格收敛为 **3 个自研 Skill**：

| 序号 | 自研 Skill | 认知范式（对 AI 的核心铁律） | 核心交付物与 HITL 断点 | 为何吸收原外挂能力而不新拆 Skill |
|---|---|---|---|---|
| **1** | **`talkcut`** | **编辑态（保守忠实）**：绝不改写原口播一字，只删词/删句/重排，按声学/时间戳精准下刀 | `edited.mp4` + `edited.srt` + `handoff.json (v1)`<br>**Gate 1**：轻量确认页 / Paper Edit Studio + 语义反审 | `pe prep`（HDR 转 SDR / 提亮 / 去茶歇死区 / 音画对齐 / 快捷转码压缩抽音频）均作用在「粗素材入库与基础运维」阶段，与剪口播共享原始视频输入且纯 FFmpeg 确定性执行，拆独立 Skill 必与 `talkcut` 抢词或漏触发 |
| **2** | **`video-polish`** | **导演态（主动审美创作）**：主动提炼章节/金句、审图文安全区、配动效/切镜/音效/封面、保品牌一致 | `final.mp4` + `covers/` + `index.html` + NLE 工程 + `polish_manifest.json (v1)`<br>**Gate 2**：`copy_sheet.md` 锁字 + 静帧目检<br>**Gate 3**：离线 HTML 四态看板 | 品牌配置（`pe brand`）、字幕/章节条（Track A）、动效双后端（Track B）、三档构图与双人切镜、BGM+SFX 混音、三画幅封面与 NLE 导出**全部共享同一套 `brand_profile.json` + `copy_sheet.md` + 单遍 FFmpeg 合成管线**；拆成「音效 Skill / 封面 Skill / 品牌 Skill」会导致多次重编码、配色/文案撕裂以及跨 Skill 隐蔽依赖（手工川踩过的最大工程坑） |
| **3** | **`video-broll`** | **素材编导态（视觉外延检索）**：严格锁死触发词时间戳、四源择优、防跑题/防水印/防抢镜 | `broll_plan.json (v1)` + 归档素材 + 可选 `overlay_spec.json` 图解事件<br>**Gate B**：离线 Contact Sheet 静帧选片确认表 | **必须独立**：① 80% 课程/访谈/日更口播不加外部空镜，独立后日常链路零负担；② 意图完全正交（“配空镜 / 搜画面 / 截网页例证 / 建本地空镜库”）；③ 唯一引入外部图库 API + VLM 审美打分 + Playwright 浏览器取证与独立选片闸门的模块 |

```mermaid
flowchart LR
    RAW["原始素材<br/>MP4 / MOV / iPhone HDR / 1h+实录"] --> TC["Skill 1: talkcut<br/>自动探针清洗 · 快捷媒体运维<br/>云/本地双模ASR · 重读择优 · 语义反审<br/>声学精剪导出 · 切点回检"]
    TC -->|"edited.mp4 + edited.srt<br/>+ handoff.json (v1)"| VP["Skill 2: video-polish<br/>品牌体系 · 文案锁版 · Track A(ASS)<br/>Track B(rk/HyperFrames) · 三档导播切镜<br/>内置SFX/BGM混音 · 三画幅封面 · NLE · 离线看板"]
    EXT["任意外部成片<br/>(剪映 / 录屏 MP4 + 可选 SRT)"] --> VP
    TC -.->|"按需附加"| VB["Skill 3: video-broll<br/>本地私房空镜库(SQLite FTS5)<br/>免版权API+VLM复审 · Playwright网页取证<br/>图解卡片 · Contact Sheet选片闸门"]
    EXT -.->|"按需附加"| VB
    VB -.->|"broll_plan.json (v1)<br/>+ 可选 overlay_spec 图解事件"| VP
    BRAND["~/.talkcut/brands/*.json<br/>+ brand_override.json"] -.->|"全局读 · 零密钥"| TC
    BRAND -.-> VP
    BRAND -.-> VB
```

---

### 1.2 三个自研 Skill 的精确 YAML Frontmatter（AAIF 标准 + SkillHub 兼容 + 零触发重叠）

严格遵守 `skill-creator` 规范：**三段式描述（做什么 + 何时用 + 何时别用）、触发词前置、第三人称、不写流程摘要、完整填充 SkillHub `metadata`**。

#### Skill 1：`skills/talkcut/SKILL.md`
```yaml
---
name: talkcut
description: "口播/访谈/课程视频的文字精剪与原始素材预处理台：通过词级时间戳字幕进行去口癖、删赘语、多遍重读择优、长视频切主题、自动 HDR 转 SDR/提亮/音画同步与广电响度导出，并附带快捷转码压缩抽音频命令。当用户要剪口播视频、去口癖停顿、长实录切片、处理多遍重录、清洗 iPhone HDR/暗光/音画不同步原片，或快速压缩/转码/提取视频音频时使用。关键词：剪视频、口播剪辑、去口癖、去停顿、重读择优、文字剪视频、长视频切片、HDR转SDR、压缩视频、提取音频、talkcut、paper edit。NOT：给已剪好的视频加动态章节条/字幕特效/动效卡片/双人切特写/BGM音效/封面/离线看板或导剪映/达芬奇工程（用 video-polish）；给视频配空镜、检索画面素材、截网页例证或管理本地空镜库（用 video-broll）；纯语音转写会议纪要不做视频剪辑（用 audio-asr）。"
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
    - "多遍重读自动择优、10ms 死气压缩与只增不改的独立语义反审员"
    - "48kHz PCM 6ms 微淡拼接、-16 LUFS 静态响度校准、1.0–1.5x 保音高微加速与切点回检"
    - "内置轻量确认页与完整 Paper Edit Studio，输出下游标准 handoff.json 契约"
  cautions:
    - "首次离线转写会按需通过 uv 下载约 230MB–1.4GB 本地语音模型（默认走国内镜像）"
    - "需要本机已安装 ffmpeg 与 uv（macOS 执行 brew install ffmpeg uv）"
---
```

#### Skill 2：`skills/video-polish/SKILL.md`
```yaml
---
name: video-polish
description: "成片视觉包装、字幕与剪辑动效、三档横转竖导播切镜、BGM/音效混音、多画幅封面、NLE 工程导出与四态离线验收台。直接承接 talkcut 的 handoff.json 或任意外部 MP4+SRT 成片，提供纯 FFmpeg+ASS 极速轻包装与双后端透明动效（rk/HyperFrames），内置品牌视觉与文案门禁。当用户要给视频加章节进度条、高亮字幕、花字冲击大字、提问卡/人名条、跳切推近、双人访谈竖屏自动切特写、铺 BGM 与转场音效、做 3:4/4:3/16:9 封面、导出剪映/达芬奇/FCP 工程，或生成离线批量审片看板时使用。关键词：视频包装、章节进度条、字幕特效、花字、动效、人名条、提问卡、双人切镜、横转竖、加BGM、加音效、做封面、剪映草稿、达芬奇工程、审片看板、品牌风格、video-polish。NOT：删减口播句子/去口癖/重排文稿顺序或做原片转码压缩（用 talkcut）；搜索外部空镜素材、截网页/代码例证或维护本地空镜素材库（用 video-broll）；纯 AI 文生视频画面。"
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
    - "A 档 Pillow+ASS 10 倍极速动态金色章节进度条与防溢屏双行高亮字幕"
    - "B 档透明动效双后端（本机 rk / Apache-2.0 HyperFrames），覆盖 14 类字幕与剪辑动画"
    - "三档横转竖构图与双人访谈自动切特写（纯 FFmpeg 轻导播 / YuNet+Light-ASD 重导播）"
    - "自带 CC0 核心拟音包、BGM 侧链压低、macOS Vision 抠图三画幅封面与 OTIO/剪映草稿导出"
    - "渲染前文案编订锁版 + 静帧目检 + 零服务离线 HTML 四态批次验收看板"
  cautions:
    - "透明动效（Track B）与重导播/NLE 插件会在首次使用时由 uv 在隔离缓存环境懒加载"
    - "品牌配置存于 ~/.talkcut/brands/，严禁在配置中写入任何 API Key 或密钥"
---
```

#### Skill 3：`skills/video-broll/SKILL.md`
```yaml
---
name: video-broll
description: "口播与课程视频的自动空镜检索、本地私房素材库管理、真实网页/代码例证取证与抽象图解编排台。基于词级时间戳锁定空镜触发点，按本地库→免版权图库 API（Pexels/Pixabay/Coverr/Unsplash）+ VLM 质检→Playwright 网页录屏→图解卡片四源分流，经离线 Contact Sheet 人工选片锁定后输出 broll_plan.json 供 video-polish 无损合入。当用户要给视频配空镜、插 B-roll 画面、自动搜配图素材、截取网页/GitHub/文档画面做例证，或扫描归档检索自己的本地空镜库时使用。关键词：配空镜、加空镜、B-roll、broll、插画面、搜视频素材、空镜库、私房素材库、网页取证、录屏例证、选片表、video-broll。NOT：剪辑口播内容/去口癖/转写字幕（用 talkcut）；加章节条/字幕样式/BGM音效/双人切镜/封面或最终成片渲染导出（用 video-polish）。"
version: "2.0.0"
platform: universal
category: media
author: superbrain
tags: "空镜,B-roll,素材库,Playwright取证,VLM选片"
metadata:
  display_name: "Video-Broll 空镜与例证编排台"
  description_zh: "本地 SQLite FTS5 私房库 + 免版权多源 API + Playwright 网页取证 + 静帧选片闸门。"
  why_install: "让空镜不抢拍、不跑题、无水印，且每次选定的在线素材自动沉淀进本地私房库越用越快。"
  features:
    - "本地私房空镜库增量扫描（SHA-256 去重 + 双模 VLM 打标 + SQLite FTS5 秒级检索）"
    - "四源智能分流：本地库 / 在线免版权图库 / Playwright 网页例证 / 抽象概念图解卡片"
    - "词级时间戳硬锁防抢拍（start_ms >= trigger_word.start_ms），3 种铺放模式自动避让正脸"
    - "渲染前离线 Contact Sheet 选片确认页，支持无外网 Key 纯本地库 + 网页取证 + 图解降级运行"
  cautions:
    - "在线素材检索需要配置 Pexels / Pixabay 等免费 Key（缺 Key 时自动降级至本地库 + Playwright + 图解）"
    - "所有空镜均强制静音原声并记录素材署名元数据"
---
```

#### 触发与反触发正交验证矩阵（零撞车检验）

| 典型用户原话 | 命中 Skill | 排除原因验证 |
|---|---|---|
| 「帮我把这段 40 分钟口播剪成 5 分钟，去口癖和重录」 | `talkcut` | 明确涉及删句/重读择优；`video-polish` / `video-broll` 反触发 |
| 「iPhone 拍的 HDR 视频发灰，先转 SDR 再把声音对齐」 | `talkcut` | `pe prep` 预处理归属 `talkcut` |
| 「把这个 1.2GB 视频压缩到 100MB 发微信群 / 提取音频」 | `talkcut` | `pe prep --compress / --extract-audio` 快捷运维，无独立 `ffmpeg-skill` |
| 「给刚剪好的成片加金色章节条、双行高亮字幕、BGM 和 3:4 封面」 | `video-polish` | 裸片已完成，纯包装/封面/混音 |
| 「这是一段剪映导出的双人专访 MP4+SRT，帮我切 9:16 竖屏自动特写」 | `video-polish` | 独立吃外部 MP4+SRT，走三档导播切镜 |
| 「给这期视频里关键数据加盖章冲击大字和人名条，再导一份剪映草稿」 | `video-polish` | Track B 透明动效 + NLE 导出 |
| 「把我们超脑的默认配色、字体、安全区保存成品牌模板」 | `video-polish`（或任意 CLI `pe brand`） | 品牌管理统一由 `pe brand` 承接，在 `video-polish` 包装链路生效 |
| 「帮这段成片自动配空镜，提到 GitHub 仓库的地方直接截真实网页」 | `video-broll` | 四源空镜 + Playwright 取证 + 选片表；完成后交 `video-polish` 合成 |
| 「把我硬盘里的 200 条航拍和办公室素材扫描入库建索引」 | `video-broll` | `pe broll-lib scan` 专属本地空镜库管理 |
| 「把昨天录的 2 小时会议录音转成文字纪要」 | `audio-asr`（既有独立技能） | `talkcut` 显式反触发「纯转写会议纪要不做剪辑」 |

---

### 1.3 原外部能力 100% 内化归属映射表（零外部 Skill 依赖）

| 原外部来源 / Skill | 核心精华能力 | 处置策略 | 归属自研 Skill | 落位模块 / 插件 | 自研 CLI 入口 |
|---|---|---|---|---|---|
| **`lov-branding-consistency`** + `profile_store.py` | 品牌偏好持久化、`--confirm` 原子写回、密钥字段禁写、受众视角可见性防火墙、冷读者检查 | **彻底重构内化** | 全套件共享（主控 `video-polish`） | Layer 1: `src/cutpoint_lab/brand/` (`store.py`, `copy_gate.py`) | `pe brand init/show/set/sync/audit` |
| **`lov-media-preprocessor`** | HDR→SDR (`avconvert`/FFmpeg)、暗光提亮、稀疏抽帧+静音去大段死区 | **彻底重构内化** | `talkcut` | Layer 1: `src/cutpoint_lab/prep/` | `pe prep`（+ `transcribe` 自动探针） |
| **`kajisho5/ffmpeg-skill`** | 零散转码、体积压缩、抽音频、无损 remux、抽帧 | **精简重构内化** | `talkcut` | Layer 1: `src/cutpoint_lab/prep/media_ops.py` | `pe prep --compress/--extract-audio/--remux/--frame` |
| **`lov-koubo-media-creator`** | `difflib` DP 多遍重读择优、PCM 6ms 微淡拼接、`-16 LUFS/-3 dBTP` 静态响度、跳切 `1.0↔1.14` 推近、Playwright 网页取证、`Stamp/Equation/QACard/LowerThird`、`cutout.swift` | **拆解彻底重构内化** | `talkcut` + `video-polish` + `video-broll` | Layer 1: `retake/`, `audio/`<br>Layer 2: `overlay_bridge/`, `vision_cutout/`, `broll_engine/` | `pe retake` / `pe export` / `pe overlay` / `pe cover` / `pe broll` |
| **`lov-video-chapter`** | 自动章节划分与章节标题规范 | **合并既有能力内化** | `talkcut` + `video-polish` | Layer 1: `planning/content_map.py` → `handoff.json.chapters[]` | `pe content-map` → `pe polish` |
| **`chaobai-interview-skill`** | Pillow 渐变/标题底图、`suggest_palette` 自动取色、ASS `\p1+\t(\clip)` 动态金色章节条、像素宽度双行字幕、`画面文字编订.md`、离线 HTML 批次看板 | **彻底重构内化** | `video-polish` | Layer 1: `polish/copy_sheet.py`, `polish/review_board.py`<br>Layer 2: `plugins/visual_ass/` | `pe polish copy-sheet` / `pe polish render` / `pe polish board` |
| **`yupeng-live-clip-studio`** | 语义反审员、`1.0–1.5x` 保音高微加速、切点 ±1.5s ASR 回检、音画互相关偏移、`ImpactWord` `slam` 冲击大字、Light-ASD 唇音导播状态机 | **彻底重构内化** | `talkcut` + `video-polish` | Layer 1: `qa/`, `prep/audio_sync.py`, `audio/pacing.py`<br>Layer 2: `overlay_bridge/`, `camera_cv/` | `pe semantic-review` / `pe qa` / `pe export --speed` / `pe camera` |
| **`louisedesadeleer/clipify`** (MIT) | 50 行纯 FFmpeg 左右嘴部区域帧差双人切特写 | **算法重构内化** | `video-polish` | Layer 1: `src/cutpoint_lab/polish/light_director.py`（零 CV 依赖） | `pe camera --framing light-director` |
| **`lov-interview-media-creator`** / **`lov-group-interview-media-creator`** | 2–4 人访谈切镜呼吸感（0.8s 先全景后特写、20s 回切全景、重叠说话退全景）、提问卡/人名条 | **重构内化为三档导播 + 卡片组件** | `video-polish` | Layer 2: `plugins/camera_cv/` (YuNet + Light-ASD 2–4 人)、`plugins/overlay_bridge/` | `pe camera --framing heavy-director` |
| **`remotion-video` (`rk`)** + **`heygen-com/hyperframes`** | 透明动效叠层双后端（≤3 人走本机 `remotion-kit` 扩展；≥4 人商用一键切 Apache-2.0 HyperFrames HTML+CSS+GSAP） | **抽象封装内化** | `video-polish`（+ `video-broll` 图解输出） | Layer 2: `plugins/overlay_bridge/`（`rk_adapter.py` + `hyperframes_adapter.py`） | `pe overlay plan/still/render` |
| **`vibe-motion/sound`** + **`Leonxlnx/earshot`** | CC0 拟音音效包、Freesound CC0 检索、尾音衰减测算、事件自动绑点与 BGM 侧链压低 | **彻底重构内化** | `video-polish` | Layer 2: `plugins/sfx_engine/`（内置 10 个 CC0 核心 WAV） | `pe sfx plan/search/mix` |
| **`oil-oil/oil-cover`** | 3:4 / 4:3 / 16:9 三画幅封面、清晰稳态帧评分、人像抠图、安全区防压脸 | **彻底重构内化** | `video-polish` | Layer 2: `plugins/cover_engine/` + `plugins/vision_cutout/` | `pe cover generate` |
| **`OpenTimelineIO`** + **`pyJianYingDraft`** | 导出 FCPXML / Resolve / EDL 与剪映 6.0+ 多轨草稿（保留原片时间码余量） | **插件化内化** | `video-polish` | Layer 2: `plugins/nle_export/` | `pe nle export --format otio\|fcpxml\|jianying` |
| **`lov-3d-motion`** / **`lov-media-cloner`** / **`lov-media-creator`** (多曲 FFT) / **`lov-promo`** | 纯 3D 无实拍场景、Demucs 扒竞品风格、纪录片多曲 FFT 频段闪避 | **明确剔除（不引入外部依赖）** | 无（低 ROI 鸡肋项） | 仅保留 `plugins/` 标准扩展位；常规需求由 `overlay_spec` + 单曲 `sidechaincompress` 覆盖 | 无 |

---

## 2. 完整单仓目录树与四层隔离边界

### 2.1 四层物理架构总览

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│ Layer 4 · 极薄 Agent Skill 认知壳 (skills/ → scripts/sync_skills.py 分发)     │
│   skills/talkcut/         (SKILL.md <=180行 + scripts/pe.sh + references/)   │
│   skills/video-polish/    (SKILL.md <=180行 + scripts/pe.sh + references/)   │
│   skills/video-broll/     (SKILL.md <=180行 + scripts/pe.sh + references/)   │
└──────────────┬───────────────────────┬───────────────────────┬───────────────┘
               │ 统一 pe CLI (--json)   │ 统一 pe CLI (--json)   │ 统一 pe CLI
┌──────────────▼───────────────────────▼───────────────────────▼───────────────┐
│ Layer 3 · 版本化文件契约总线 + SHA-256 增量缓存                               │
│   全局用户态: ~/.talkcut/{config.json,runtime.json,brands/*.json,broll-library,cache/} │
│   项目工作区: ~/talkcut-workspace/<project_id>/cuts/<cut>/                    │
│     ├─ handoff.json (v1)      ├─ broll_plan.json (v1)   ├─ sfx_plan.json (v1)│
│     ├─ camera_plan.json (v1)  ├─ overlay_spec.json (v1) ├─ polish_manifest.json (v1) │
│     └─ cache_state.json       └─ copy_sheet.md          └─ index.html        │
└──────────────┬──────────────────────────────────────────┬────────────────────┘
               │ 唯一稳定门面 engine.py                    │ 子进程 JSON 协议 (plugin_runner.py)
┌──────────────▼───────────────────────┐ ┌────────────────▼────────────────────┐
│ Layer 1 · 纯净零重依赖内核            │ │ Layer 2 · uv 隔离按需插件池 (plugins/) │
│ src/cutpoint_lab/                    │ │  1. plugins/asr_local/              │
│ 仅 Python 3.11+ stdlib + ffmpeg      │ │  2. plugins/visual_ass/             │
│ (smartcut 保持可选懒导入 + FFmpeg 兜底)│ │  3. plugins/overlay_bridge/         │
│ • engine.py / cli.py / models.py     │ │  4. plugins/camera_cv/              │
│ • contracts/ brand/ prep/ audio/     │ │  5. plugins/vision_cutout/          │
│ • retake/ qa/ planning/ paper_edit/  │ │  6. plugins/sfx_engine/             │
│ • polish/ broll/ plugins/ studio/    │ │  7. plugins/cover_engine/           │
│ (单测零重依赖、秒级全绿)              │ │  8. plugins/broll_engine/           │
│                                      │ │  9. plugins/nle_export/             │
└──────────────────────────────────────┘ └─────────────────────────────────────┘
```

### 2.2 完整单仓目录树（`AI视频剪辑工具/`）

```text
AI视频剪辑工具/
├── AGENTS.md                           # AI 编码代理规范
├── README.md                           # 人类使用与团队入门文档
├── pyproject.toml                      # Layer 1 主包定义（pe = cutpoint_lab.cli:main）
├── uv.lock                             # Layer 1 锁文件
├── .env.example                        # 环境变量模板（绝不含真实密钥）
│
├── bin/                                # 既有三平台 vendored mp4-md 二进制
│   ├── mp4-md-darwin-arm64
│   ├── mp4-md-linux-amd64
│   └── mp4-md-windows-amd64.exe
│
├── assets/                             # 随仓/随包分发的轻量只读资产（纯文本/小音频/模板）
│   ├── brands/                         # 团队默认品牌模板（无任何个人密钥或绝对路径）
│   │   ├── default.json
│   │   ├── michael-personal.json
│   │   └── superbrain-org.json
│   └── sfx/
│       └── core_cc0/                   # 内置 10 个 CC0 高频拟音 WAV（合计 < 1.5MB）
│           ├── manifest.json
│           ├── whoosh_soft.wav
│           ├── whoosh_fast.wav
│           ├── pop_clean.wav
│           ├── stamp_thud.wav
│           ├── ding_warm.wav
│           ├── typewriter_tick.wav
│           ├── subtle_riser.wav
│           ├── camera_click.wav
│           ├── chime_chapter.wav
│           └── swoosh_out.wav
│
├── prompts/                            # 既有 + 新增 LLM Prompt 模板
│   ├── content-map.md
│   ├── filler-sweep.md
│   ├── highlight-remix.md
│   ├── koubo-tighten.md
│   ├── quality-review.md
│   ├── quote-candidates.md
│   ├── semantic-review.md              # [新增] 独立语义反审员 Prompt（只捞回原 ID）
│   ├── broll-plan.md                   # [新增] 空镜四源分流 + 英文动作词翻译 Prompt
│   └── polish-copy.md                  # [新增] 章节短标题/封面文案/关键词标注 Prompt
│
├── src/cutpoint_lab/                   # ============ Layer 1：零重依赖核心内核 ============
│   ├── __init__.py
│   ├── __main__.py
│   ├── version.py                      # 单一版本号源（与 3 个 SKILL.md 锁步校验）
│   ├── engine.py                       # 唯一稳定门面（CLI / Studio 只从此模块导入）
│   ├── cli.py                          # 主 CLI 路由分发
│   ├── cli_commands/                   # [新增] 模块化子命令（避免 cli.py 膨胀）
│   │   ├── __init__.py
│   │   ├── brand_cmd.py                # pe brand ...
│   │   ├── prep_cmd.py                 # pe prep ...
│   │   ├── polish_cmd.py               # pe polish / camera / overlay / sfx / cover / nle
│   │   ├── broll_cmd.py                # pe broll / broll-lib
│   │   ├── qa_cmd.py                   # pe qa / semantic-review / retake
│   │   └── doctor_cmd.py               # pe doctor / config / cache
│   ├── models.py                       # 既有核心数据模型（Transcript / CutRange / SpeakerData）
│   ├── io.py                           # 原子 JSON 读写与路径工具
│   ├── asr_cache.py                    # 分命名空间 SHA-256 字幕缓存（补齐 backfill namespace）
│   ├── dashscope.py / video2md.py / features.py / strategies.py / hw_encoder.py
│   ├── contracts/                      # [新增] 6+1 份版本化契约 dataclass + 校验器 + DAG
│   │   ├── __init__.py
│   │   ├── common.py                   # schema_version 校验、canonical_json_sha256、原子写
│   │   ├── handoff.py                  # talkcut.handoff/v1
│   │   ├── brand.py                    # talkcut.brand_profile/v1
│   │   ├── overlay.py                  # talkcut.overlay_spec/v1
│   │   ├── broll.py                    # talkcut.broll_plan/v1
│   │   ├── sfx.py                      # talkcut.sfx_plan/v1
│   │   ├── polish.py                   # talkcut.polish_manifest/v1
│   │   ├── camera.py                   # talkcut.camera_plan/v1 (轻/重导播通用)
│   │   └── dag_cache.py                # SHA-256 增量失效 DAG 判定器与 cache_state.json
│   ├── brand/                          # [新增] 重构自手工川品牌一致性的干净实现
│   │   ├── __init__.py
│   │   ├── store.py                    # 多层继承解析 + --confirm 原子写 + 密钥防火墙
│   │   └── copy_gate.py                # 可见性防火墙 + 冷读者检查 + 禁用词审计
│   ├── prep/                           # [新增] 自动前置诊断清洗 + 常用 FFmpeg 运维
│   │   ├── __init__.py
│   │   ├── probe.py                    # 毫秒级 ffprobe（HDR/编码/音轨/分辨率）
│   │   ├── hdr.py                      # avconvert 优先 / FFmpeg zscale+tonemap 兜底
│   │   ├── enhance.py                  # 暗光 curves 提亮
│   │   ├── dead_zone.py                # 稀疏抽帧 + 静音能量粗砍茶歇死区（带时间映射）
│   │   ├── audio_sync.py               # 纯 stdlib/FFmpeg 音频互相关偏移 + adelay
│   │   └── media_ops.py                # compress / extract-audio / remux / frame
│   ├── retake/                         # [新增] 纯 stdlib difflib DP 多遍重读择优
│   │   ├── __init__.py
│   │   └── align.py
│   ├── audio/                          # [新增] 广电声学管线
│   │   ├── __init__.py
│   │   ├── gap_compress.py             # 10ms RMS 句间/句内死气压实
│   │   ├── pcm_splice.py               # 48kHz PCM 样本级拼轨 + 6ms 切点微淡
│   │   ├── loudness.py                 # 两遍 ebur128 + 静态线性增益 (-16 LUFS / -3 dBTP)
│   │   └── pacing.py                   # 1.0–1.5x 保音高微加速 + 全量重定时
│   ├── qa/                             # [新增] 导出回检与语义反审
│   │   ├── __init__.py
│   │   ├── decode_check.py             # ffmpeg -v error -xerror 秒级坏帧检
│   │   ├── seam_asr_check.py           # 切点 ±1.5s 防吃字回检
│   │   └── semantic_review.py          # 只允许最小捞回原 ID 的反审器
│   ├── plugins/                        # [新增] Layer 1 → Layer 2 唯一合法桥梁
│   │   ├── __init__.py
│   │   ├── runner.py                   # plugin_runner.py：统一子进程协议 + uv 懒加载
│   │   ├── registry.py                 # 扫描 plugins/*/plugin.toml 与版本管理
│   │   ├── mirrors.py                  # 国内镜像自动注入（PyPI/HF/ModelScope/Playwright/npm）
│   │   └── doctor.py                   # pe doctor 全维度环境与插件诊断
│   ├── polish/                         # [新增] video-polish Layer 1 编排（零重依赖）
│   │   ├── __init__.py
│   │   ├── orchestrator.py             # 单遍合成总控 + DAG 缓存调度 + 音频快路径 remux
│   │   ├── filtergraph.py              # FFmpeg complex_filtergraph 编译器（构图/跳切/B-roll/ASS/透明MOV/混音）
│   │   ├── light_director.py           # Tier 1 纯 FFmpeg 左右嘴部帧差轻导播（重构自 clipify）
│   │   ├── copy_sheet.py               # Gate 2: copy_sheet.md 生成与回写解析
│   │   └── review_board.py             # Gate 3: 零服务离线单文件 HTML 四态批次看板
│   ├── broll/                          # [新增] video-broll Layer 1 编排（零重依赖）
│   │   ├── __init__.py
│   │   ├── planner.py                  # 四源分流规划 + 硬时间锁校验
│   │   └── contact_sheet.py            # Gate B: 离线 Contact Sheet 选片确认页
│   ├── export/                         # 既有导出模块（升级写入 handoff.json v1）
│   ├── paper_edit/                     # 既有纸上剪辑状态与轻量确认页
│   ├── planning/                       # 既有 content-map / quotes / budget / plan
│   ├── quality/                        # 既有字幕质检与对齐
│   └── studio/                         # 既有 Paper Edit Studio Web 层（新增本地 ASR 选项）
│
├── plugins/                            # ============ Layer 2：uv 隔离按需插件池 ============
│   ├── asr_local/                      # [插件 1] 本地词级 ASR（零 PyTorch）
│   │   ├── plugin.toml
│   │   ├── pyproject.toml              # mlx-qwen3-asr (arm64) + sherpa-onnx (通用)
│   │   ├── uv.lock
│   │   ├── worker.py
│   │   ├── mlx_qwen3.py
│   │   ├── sherpa_paraformer.py
│   │   └── campp_diarize.py
│   ├── visual_ass/                     # [插件 2] Track A 极速轻包装（Pillow + libass）
│   │   ├── plugin.toml
│   │   ├── pyproject.toml              # pillow
│   │   ├── uv.lock
│   │   ├── worker.py
│   │   ├── palette.py                  # 自动画面取色 + 品牌融合
│   │   ├── backdrop.py                 # 9:16 / 16:9 渐变底图与蒙版
│   │   ├── ass_builder.py              # \p1 + \t(\clip) 动态金色章节进度条
│   │   └── subtitle_wrap.py            # 像素级真实宽度双行断句 + 关键词高亮
│   ├── overlay_bridge/                 # [插件 3] Track B 透明动效双后端（rk / HyperFrames）
│   │   ├── plugin.toml
│   │   ├── pyproject.toml              # 轻量编排 + 可选 node/playwright 调度
│   │   ├── uv.lock
│   │   ├── worker.py
│   │   ├── rk_adapter.py               # 转换 overlay_spec → rk spec + 稀疏窗口渲染
│   │   ├── hyperframes_adapter.py      # Apache-2.0 HTML+CSS+GSAP → ProRes4444/VP9 alpha
│   │   ├── still_qc.py                 # 渲染前逐事件关键帧静帧 PNG 抽取
│   │   └── templates/                  # HyperFrames 原生模板 + rk 扩展组件源码
│   ├── camera_cv/                      # [插件 4] Tier 2 重导播（变机位 / 2–4 人访谈）
│   │   ├── plugin.toml
│   │   ├── pyproject.toml              # opencv-python-headless, onnxruntime, numpy
│   │   ├── uv.lock
│   │   ├── worker.py
│   │   ├── yunet_tracker.py            # 人脸追踪与平滑防抖
│   │   ├── light_asd.py                # 唇音激活检测
│   │   └── state_machine.py            # 防抽风 / 0.8s先全景 / 20s呼吸状态机
│   ├── vision_cutout/                  # [插件 5] macOS 原生 Vision 人像抠图（零 pip 重依赖）
│   │   ├── plugin.toml
│   │   ├── worker.py                   # 首次自动 swiftc 编译缓存至 ~/.talkcut/cache/bin/
│   │   └── portrait_cutout.swift       # 全新干净实现（VNGenerateForegroundInstanceMaskRequest）
│   ├── sfx_engine/                     # [插件 6] 自研音效绑定、Freesound 补充与尾音测算
│   │   ├── plugin.toml
│   │   ├── pyproject.toml              # 纯 stdlib（可选 numpy 加速尾音 RMS 测算）
│   │   ├── uv.lock
│   │   ├── worker.py
│   │   ├── binder.py                   # 按 cuts/overlay/broll 自动生成克制 sfx_plan.json
│   │   ├── freesound_client.py         # 可选 CC0 检索 + 本地归档
│   │   └── tail_meter.py               # -48dB 尾音衰减测算
│   ├── cover_engine/                   # [插件 7] 智能挑帧 + 三画幅（3:4/4:3/16:9）封面
│   │   ├── plugin.toml
│   │   ├── pyproject.toml              # pillow
│   │   ├── uv.lock
│   │   ├── worker.py
│   │   ├── frame_scorer.py             # 清晰度/曝光/稳态帧打分
│   │   └── layout_renderer.py          # 3:4 / 4:3 / 16:9 排版 + 人脸安全区防遮挡
│   ├── broll_engine/                   # [插件 8] 本地私房空镜库 + 在线四源 + Playwright 取证
│   │   ├── plugin.toml
│   │   ├── pyproject.toml              # httpx, pillow, playwright
│   │   ├── uv.lock
│   │   ├── worker.py
│   │   ├── library.py                  # SQLite FTS5 私房空镜索引 + 团队挂载库
│   │   ├── vlm_tagger.py               # 云端 Qwen-VL / 本地 MLX-VLM / Ollama 双模打标复审
│   │   ├── stock_providers.py          # Pexels / Pixabay / Coverr / Unsplash 并发限流器
│   │   └── proof_capture.py            # 2x 高 DPI 网页截屏 + 框选高亮 + 平滑滚动录屏
│   └── nle_export/                     # [插件 9] 可编辑 NLE 工程导出
│       ├── plugin.toml
│       ├── pyproject.toml              # opentimelineio, pyJianYingDraft
│       ├── uv.lock
│       ├── worker.py
│       ├── otio_exporter.py            # .otio / .fcpxml / .edl（保原片时间码余量）
│       └── jianying_exporter.py        # 剪映 6.0+ 多轨草稿包
│
├── skills/                             # ============ Layer 4：三个薄壳 Skill 源文件 ============
│   ├── talkcut/
│   │   ├── SKILL.md                    # <= 180 行
│   │   ├── scripts/pe.sh               # 统一运行时定位器（不硬拦 DASHSCOPE_API_KEY）
│   │   └── references/
│   │       ├── cli-commands.md         # 完整 20+ 子命令速查
│   │       ├── prep-and-media-ops.md   # HDR/提亮/音画同步/快捷压缩运维
│   │       ├── local-asr-and-retake.md # 本地双模 ASR 与多遍重读择优
│   │       └── long-video-planning.md  # 1h+ 实录 content-map/quotes/budget/plan
│   ├── video-polish/
│   │   ├── SKILL.md                    # <= 180 行
│   │   ├── scripts/pe.sh               # 共享定位逻辑（与 talkcut 一致）
│   │   └── references/
│   │       ├── brand-and-copy-gate.md  # 品牌配置、可见性防火墙与 copy_sheet.md
│   │       ├── motion-and-overlays.md  # 14 类字幕/动效 DSL 与 rk/HyperFrames 切换
│   │       ├── framing-and-camera.md   # 三档构图、双人轻/重导播与 camera_plan.json
│   │       └── sfx-cover-nle-board.md  # 音效、三画幅封面、NLE 导出与四态看板
│   └── video-broll/
│       ├── SKILL.md                    # <= 180 行
│       ├── scripts/pe.sh               # 共享定位逻辑
│       └── references/
│           ├── local-library.md        # 私房空镜库入库、打标与团队共享挂载
│           ├── stock-and-proof.md      # 四源分流、英文视觉动作词与 Playwright 取证
│           └── placement-and-review.md # 3 种铺放模式、人脸避让与 Contact Sheet 锁版
│
├── scripts/
│   ├── pe.py                           # CLI 开发入口
│   ├── studio_web.py                   # Studio 启动入口
│   ├── run_tests.py                    # Layer 1 零重依赖快速单测入口
│   └── sync_skills.py                  # [新增] 一键同步本机多客户端 + SkillHub 校验打包发布
│
└── tests/
    ├── test_layer_isolation.py         # [新增] AST 静态门禁：禁止 Layer 1 import 任何重依赖
    ├── test_contracts_schema.py        # [新增] 6 份 v1 Schema 校验 + 往返序列化测试
    ├── test_dag_cache.py               # [新增] SHA-256 增量失效 DAG 精准命中/穿透测试
    ├── test_plugin_runner.py           # [新增] 子进程协议、退出码、密钥白名单、镜像注入测试
    ├── test_brand_store.py             # [新增] 品牌继承、--confirm 原子写、密钥防火墙测试
    └── ...                             # 既有 40+ 核心测试（100% 保持绿灯）
```

### 2.3 Layer 3 运行时目录树（全局 `~/.talkcut/` + 项目工作区）

```text
~/.talkcut/                             # 用户级配置、品牌、私房空镜库与所有隔离缓存
├── config.json                         # 全局非敏感偏好（active_brand, mirror_mode, default_workspace, team_broll_mounts[]）
├── runtime.json                        # 开发模式单仓路径指针（{"repo_root": "...", "version": "2.0.0"}）
├── brands/
│   ├── default.json                    # 默认品牌配置（talkcut.brand_profile/v1）
│   ├── michael-personal.json
│   └── superbrain-org.json
├── broll-library/                      # 个人私房空镜库（SQLite FTS5 + 缩略图 + 归档原片）
│   ├── index.sqlite
│   ├── thumbs/<asset_id>_{15,50,85}.jpg
│   └── assets/<sha256_prefix>/<asset_id>.mp4
└── cache/
    ├── transcripts/<cache_namespace>/<source_sha256>/{transcript.json,vad.json}
    ├── venvs/<plugin_name>-<lock_sha8>/ # uv 隔离虚拟环境（永不写进技能目录或 git 仓）
    ├── models/{hf,modelscope}/          # 本地 ASR / YuNet / Light-ASD 模型权重
    ├── sfx/freesound/                   # Freesound CC0 本地缓存
    └── bin/portrait_cutout-<swift_sha8> # swiftc 编译缓存的 macOS Vision 可执行文件

~/talkcut-workspace/<project_id>/       # 项目工作区（与 Paper Edit Studio 双向互通）
├── state.json
├── prep_manifest.json                  # 可选：HDR/提亮/死区/音画同步记录
├── brand_override.json                 # 可选：项目级品牌覆盖补丁
├── analysis_16k.wav
├── transcript.json
├── vad.json
├── content_map.json
├── quote_candidates.json
└── cuts/<cut_name>/                    # 默认 default，支持一源多切片
    ├── edl.json                        # 选段、词级删改与顺序
    ├── clip_plan.json
    ├── handoff.json                    # ★ 契约 1：talkcut → 下游唯一真理源
    ├── exports/
    │   ├── edited.mp4
    │   └── edited.srt
    ├── broll/
    │   ├── broll_plan.json             # ★ 契约 4：空镜编排与锁版状态
    │   ├── broll_contact_sheet.html    # Gate B 静帧选片页
    │   ├── previews/
    │   └── fetched/
    └── polish/
        ├── copy_sheet.md               # Gate 2 人工文案编订表
        ├── camera_plan.json            # 导播切镜时间轴
        ├── overlay_spec.json           # ★ 契约 3：双后端动效统一 DSL
        ├── sfx_plan.json               # ★ 契约 5：音效事件与 BGM 压低方案
        ├── cache_state.json            # SHA-256 增量缓存账本
        ├── work/                       # 中间产物（backdrop.png, styled.ass, overlays/win_*.mov, stills/*.png）
        ├── final.mp4                   # 终片
        ├── covers/                     # cover_3x4.png, cover_4x3.png, cover_16x9.png
        ├── nle/                        # project.otio, project.fcpxml, jianying_draft/
        ├── index.html                  # Gate 3 零服务离线四态验收看板
        └── polish_manifest.json        # ★ 契约 6：终片与四态验收总清单
```

> **独立外部视频模式（Standalone Polish / B-roll）**：当用户直接传入剪映/录屏导出的 `/path/to/demo.mp4`（+ 可选 `demo.srt`）而不经过 `talkcut` 项目时，`pe polish` / `pe broll` 自动在其旁创建 `<video_stem>.talkcut/`（或 `--workdir` 指定目录），自动生成一个轻量合成 `handoff.json`（`mode: "standalone_video"`，`cuts: []`），下游全部契约与缓存机制 **100% 同构复用**。

### 2.4 四层硬隔离不变量（CI 自动校验）

1. **Layer 1 零重依赖红线**：`tests/test_layer_isolation.py` 用 Python `ast` 扫描 `src/cutpoint_lab/**/*.py`，强制拦截任何顶层或函数内 `import` 以下包：`mlx`、`mlx_qwen3_asr`、`torch`、`torchaudio`、`sherpa_onnx`、`onnxruntime`、`cv2`、`numpy`、`scipy`、`PIL`、`playwright`、`httpx`、`opentimelineio`、`pyJianYingDraft`。例外：既有 `export/smart_cut.py` 对 `smartcut` 的可选懒导入，且缺省必能回退纯 FFmpeg。
2. **单向调用方向**：`Layer 4 (skills)` → `pe CLI` → `Layer 1 (engine.py)` → `Layer 2 (plugin_runner.py 子进程)`；严禁插件反向 import `cutpoint_lab` 内部模块（插件只认契约 JSON，彻底消除循环依赖与环境污染）。
3. **Skill 瘦身红线**：`skills/*/SKILL.md` 硬上限 **≤ 180 行**；低频细节全沉入 `references/*.md`。
4. **`scripts/sync_skills.py` 运行时定位与分发规范**：
   - **开发模式**（`python3 scripts/sync_skills.py --mode dev`）：将 `skills/{talkcut,video-polish,video-broll}` 复制或软链到本机已存在的 Skill 目录（自动探测 `~/.agents/skills`、`~/.claude/skills`、`~/.workbuddy/skills`、`~/.codex/skills`，也支持 `--targets` 显式指定），并写入 `~/.talkcut/runtime.json` 指向当前 Git 单仓根目录。
   - **SkillHub 打包模式**（`python3 scripts/sync_skills.py --mode bundle --out dist/skills/`）：
     - 为避免 3 份重复拷贝 `src/` 与 `plugins/`，**仅 `talkcut` 包携带共享轻量运行时** `assets/{src,prompts,bin,assets,plugins}`（仅源码 + `pyproject.toml` + `uv.lock` + 1.5MB CC0 拟音，**排除** `.venv` / `node_modules` / `__pycache__` / `.env` / 模型权重 / 测试素材，整包控制在 **≤ 8MB**）；`video-polish` 与 `video-broll` 保持超薄壳（**< 80KB**）。
     - 3 个 Skill 共用同一份 `scripts/pe.sh`，按确定性优先级定位运行时根目录 `RUNTIME_ROOT`：
       1. 环境变量 `TALKCUT_HOME`
       2. `~/.talkcut/runtime.json` 的 `repo_root`（开发模式）
       3. 本 Skill 自身的 `../assets`（`talkcut` 独立包）
       4. 同级兄弟目录 `../../talkcut/assets`（SkillHub 同目录安装 `talkcut` + `video-polish` + `video-broll`，**不硬编码 `~/.agents/skills/`**，因此兼容 WorkBuddy / Claude Code / Codex / Antigravity 任意目录！）
       5. `PATH` 上已安装的 `pe` 可执行文件
     - 打包前强制执行 5 项发布门禁：① `SKILL.md` ≤ 180 行；② frontmatter 必填字段与 `version.py` 锁步一致；③ 零硬编码个人路径（如本机家目录绝对路径）与零真实密钥正则扫描；④ AAIF 5 类供应链安全审计（禁止 `curl|sh`、`rm -rf`、`chmod 777`、`sudo`、擅改 dotfile）；⑤ macOS 设 `COPYFILE_DISABLE=1` 排除 `.DS_Store` 和 `._*`。
   - **一键发布模式**（`python3 scripts/sync_skills.py --publish`）：通过门禁后依次调用 `skillhub.sh upload`（或带 `X-Write-Token` 的 Hub API）推送 3 个包，保证三者同版本原子上线。

---

## 3. 全部 6 份版本化 JSON Schema（v1 精确字段定义 + 完整示例）

### 3.0 跨契约通用约定

| 规则项 | 强制标准 |
|---|---|
| **版本字段** | 所有顶层必含 `schema_version: "talkcut.<name>/v1"`。新增可选字段保持 `/v1`；破坏性改名/删字段/语义变更必升 `/v2` 并在 `contracts/` 提供迁移函数 |
| **时间戳单位** | 全部时间轴字段**一律使用整数毫秒（`*_ms: int`，`>= 0`）**，杜绝浮点舍入漂移；仅在最终渲染边界（FFmpeg / ASS / rk / OTIO）按需换算为秒或帧 |
| **路径可移植性** | 项目内产物路径存**相对项目/切片目录的 POSIX 相对路径**；全局共享资产（如私房空镜库、品牌 Logo）支持 `~/.talkcut/...` 或绝对路径，且在计算缓存 SHA-256 时以文件内容指纹替代路径字符串 |
| **写盘原子性** | 全部契约文件通过 `write_json_atomic`（同目录临时文件 → `fsync` → `os.replace`）落盘，绝不产生半截损坏 JSON |
| **未知字段兼容** | 读取器默认忽略顶层及子对象中的未知扩展键（`x_*`），保证旧版插件读取新版 `/v1` 增量字段时不崩溃 |

---

### 3.1 `handoff.json`（`talkcut.handoff/v1`）— `talkcut` → 下游唯一真理源

#### 精确字段定义

| 字段路径 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `schema_version` | `string` | 是 | 固定 `"talkcut.handoff/v1"` |
| `created_at` / `updated_at` | `string` | 是 | ISO-8601 带时区时间戳 |
| `producer` | `object` | 是 | `{ tool: "cutpoint_lab", version: str, command: str }` |
| `mode` | `enum` | 是 | `"from_talkcut" \| "standalone_video"` |
| `project_id` | `string` | 是 | 项目 ID（独立模式为 `<stem>-<sha8>`） |
| `cut_name` | `string` | 是 | 匹配 `^[a-z0-9-]{1,32}$`（默认 `"default"`） |
| `brand_id` | `string \| null` | 是 | 关联品牌 ID（可为 `null`，由下游按默认品牌解析） |
| `source` | `object` | 是 | 原始（或 `pe prep` 后）源视频元数据：`path`（视频轨路径）, `original_path`（未预处理母片路径）, `audio_path`（原母片音轨路径，避开 `avconvert` -44ms AAC 预滚）, `sha256`, `duration_ms`, `width`, `height`, `fps` (float), `fps_num`, `fps_den`, `aspect_ratio` (`"16x9"\|"9x16"\|"4x3"\|"1x1"\|"custom"`), `color_space`, `is_hdr_input` (bool), `hdr_converted` (bool), `prep_applied` (`list[str]`), `source_time_map` (`list[{prepped_start_ms, prepped_end_ms, raw_start_ms, raw_end_ms}] \| null`，供去死区后回溯原始母片时间码), `audio_sample_rate`, `audio_channels` |
| `edited` | `object` | 是 | 精剪裸片元数据：`video_rel_path`, `srt_rel_path`, `sha256`, `duration_ms`, `width`, `height`, `fps`, `pixel_format` (`"yuv420p"`), `color_primaries` (`"bt709"`), `color_trc` (`"bt709"`), `color_space` (`"bt709"`) |
| `asr` | `object \| null` | 是 | `{ mode: "cloud"\|"local"\|"external_srt", engine: str, model: str, cache_namespace: str, cache_key: str, language: str, diarize: bool }` |
| `audio` | `object` | 是 | 声学导出参数与实测：`sample_rate` (48000), `channels` (2), `measured_lufs` (float), `target_lufs` (-16.0), `measured_true_peak_dbtp` (float), `target_true_peak_dbtp` (-3.0), `applied_gain_db` (float), `splice_fade_ms` (6), `max_inter_gap_ms` (int), `max_intra_gap_ms` (int) |
| `pacing` | `object` | 是 | `{ speed: float (1.0..1.5), pitch_preserved: bool, pre_speed_duration_ms: int, final_duration_ms: int }` |
| `theme` | `object` | 是 | `{ title: str, subtitle: str, summary: str, tags: list[str], audience: str\|null, scene_type: "solo_talking_head"\|"interview_2p"\|"interview_multi"\|"course_lecture"\|"screen_demo" }` |
| `speakers[]` | `array<object>` | 是 | 每项：`speaker_id` (`"spk_0"`), `label`, `role` (`"host"\|"guest"\|"narrator"\|"unknown"`), `total_ms` (该说话人在成片累计毫秒), `segment_count`, `ratio` (0..1), `default_side` (`"left"\|"right"\|"center"\|null`), `turns[]` (`[{ start_ms, end_ms, segment_id }]`，供双人/多人导播相关性映射) |
| `chapters[]` | `array<object>` | 是 | 按成片时间轴重定时的章节：`chapter_id`, `index` (1-based), `title`, `short_title` (<=10字，给进度条), `start_ms`, `end_ms`, `segment_ids[]`, `summary` |
| `quotes[]` | `array<object>` | 是 | 成片时间轴金句：`quote_id`, `text`, `start_ms`, `end_ms`, `segment_id`, `speaker_id`, `type` (`"claim"\|"hook"\|"background"\|"question"\|"action"`), `highlight_keywords[]`, `score` (`float\|null`) |
| `segments[]` | `array<object>` | 是 | 成片时间轴重定时后的完整句+词表：`id`, `source_segment_id`, `speaker_id`, `start_ms`, `end_ms`, `source_start_ms`, `source_end_ms`, `text`, `tokens[]`（每词 `text`, `start_ms`, `end_ms`, `source_start_ms`, `source_end_ms`, `confidence`）。强制不变量：`end_ms > start_ms` |
| `source_spans[]` | `array<object>` | 是 | 精剪片段与原片时间码映射（供 NLE 导出保留拉长余量 Source Handles）：`span_index`, `source_start_ms`, `source_end_ms`, `out_start_ms`, `out_end_ms`, `speed`, `source_segment_ids[]`, `adjustment_reason`, `confidence` |
| `cuts_ms[]` | `array<int>` | 是 | 成片时间轴全部接缝毫秒速查数组（与 `cuts[].timeline_ms` 严格等值，便于跳切推近、导播边界吸附与 B-roll 防双闪缓冲直读） |
| `cuts[]` | `array<object>` | 是 | 相邻两段间的精确接缝详情：`cut_index`, `timeline_ms`, `kind` (`"sentence_cut"\|"word_cut"\|"gap_compact"\|"reorder"`，跳切推近默认只作用于 `sentence_cut`/`reorder` 而跳过高频 `gap_compact`), `prev_span_index`, `next_span_index`, `source_out_ms`, `source_in_ms`, `gap_removed_ms`, `source_segment_before`, `source_segment_after`, `speaker_changed` (bool), `jump_cut_eligible` (bool), `recommended_zoom_toggle` (bool), `seam_fade_ms` (int) |
| `qc` | `object` | 是 | **四态分离验收对象**：<br>• `machine_qc`: `{ status: "pass"\|"warn"\|"fail"\|"pending", checked_at, decode_ok, corrupt_frames, loudness_ok, seam_asr_checked, seam_suspect_cuts[] }`<br>• `semantic_review`: `{ status: "pass"\|"warn"\|"fail"\|"skipped"\|"pending", checked_at, model, issues_found, auto_restored_ids[], pending_suggestions[] }`<br>• `copy_confirmation`: `{ status: "pending"\|"confirmed"\|"stale", confirmed_at, copy_sheet_sha256 }`<br>• `human_review`: `{ status: "pending"\|"approved"\|"changes_requested", reviewed_at, reviewer, review_mode, notes }` |
| `fingerprints` | `object` | 是 | `{ source_sha256, prep_config_sha256, transcript_sha256, edl_sha256, export_config_sha256, edited_video_sha256, handoff_content_sha256 }` |

#### 完整示例

```json
{
  "schema_version": "talkcut.handoff/v1",
  "created_at": "2026-11-29T22:10:00+08:00",
  "updated_at": "2026-11-29T22:12:18+08:00",
  "producer": {
    "tool": "cutpoint_lab",
    "version": "2.0.0",
    "command": "pe export"
  },
  "mode": "from_talkcut",
  "project_id": "20261129-ai-agent-interview",
  "cut_name": "default",
  "brand_id": "superbrain-org",
  "source": {
    "path": "~/talkcut-workspace/20261129-ai-agent-interview/prep/sdr_bt709.mov",
    "original_path": "~/Movies/raw_ep12.mov",
    "audio_path": "~/Movies/raw_ep12.mov",
    "sha256": "9c3a2b81f0e41b6d4c7f991a0d8b2e33a5c7e9012f456a78b9c0d1e2f3a4b5c6",
    "duration_ms": 1842000,
    "width": 1920,
    "height": 1080,
    "fps": 30.0,
    "fps_num": 30,
    "fps_den": 1,
    "aspect_ratio": "16x9",
    "color_space": "bt709",
    "is_hdr_input": true,
    "hdr_converted": true,
    "prep_applied": ["hdr_to_sdr_avconvert"],
    "source_time_map": null,
    "audio_sample_rate": 48000,
    "audio_channels": 2
  },
  "edited": {
    "video_rel_path": "exports/edited.mp4",
    "srt_rel_path": "exports/edited.srt",
    "sha256": "1f4d6e8a90b1c2d3e4f5a6b7c8d9e0f123456789abcdef0123456789abcdef01",
    "duration_ms": 284600,
    "width": 1920,
    "height": 1080,
    "fps": 30.0,
    "pixel_format": "yuv420p",
    "color_primaries": "bt709",
    "color_trc": "bt709",
    "color_space": "bt709"
  },
  "asr": {
    "mode": "cloud",
    "engine": "dashscope-qwen3-asr",
    "model": "qwen-audio-3.1-asr-flash-filetrans",
    "cache_namespace": "cloud-qwen-audio-3.1-asr-flash-filetrans",
    "cache_key": "9c3a2b81f0e41b6d4c7f991a0d8b2e33a5c7e9012f456a78b9c0d1e2f3a4b5c6",
    "language": "zh",
    "diarize": true
  },
  "audio": {
    "sample_rate": 48000,
    "channels": 2,
    "measured_lufs": -16.1,
    "target_lufs": -16.0,
    "measured_true_peak_dbtp": -3.4,
    "target_true_peak_dbtp": -3.0,
    "applied_gain_db": 4.2,
    "splice_fade_ms": 6,
    "max_inter_gap_ms": 280,
    "max_intra_gap_ms": 180
  },
  "pacing": {
    "speed": 1.1,
    "pitch_preserved": true,
    "pre_speed_duration_ms": 313060,
    "final_duration_ms": 284600
  },
  "theme": {
    "title": "为什么大多数团队的 Agent 卡在 Demo 阶段",
    "subtitle": "超脑实战复盘",
    "summary": "拆解工具契约、评测闭环与缓存隔离三个决定生产可用性的分水岭。",
    "tags": ["Agent", "工程架构", "AI工作流"],
    "audience": "技术创始人与 AI 产品团队",
    "scene_type": "interview_2p"
  },
  "speakers": [
    {
      "speaker_id": "spk_0",
      "label": "Michael",
      "role": "host",
      "total_ms": 96200,
      "segment_count": 21,
      "ratio": 0.338,
      "default_side": "left",
      "turns": [
        { "start_ms": 0, "end_ms": 4200, "segment_id": "seg_0001" }
      ]
    },
    {
      "speaker_id": "spk_1",
      "label": "张伟",
      "role": "guest",
      "total_ms": 188400,
      "segment_count": 43,
      "ratio": 0.662,
      "default_side": "right",
      "turns": [
        { "start_ms": 4200, "end_ms": 18600, "segment_id": "seg_0002" }
      ]
    }
  ],
  "chapters": [
    {
      "chapter_id": "ch_01",
      "index": 1,
      "title": "Demo 到生产的真实断层",
      "short_title": "生产断层",
      "start_ms": 0,
      "end_ms": 92400,
      "segment_ids": ["seg_0001", "seg_0002"],
      "summary": "为什么 90% 的演示级 Agent 扛不住真实数据。"
    },
    {
      "chapter_id": "ch_02",
      "index": 2,
      "title": "文件契约与四层隔离",
      "short_title": "四层隔离",
      "start_ms": 92400,
      "end_ms": 284600,
      "segment_ids": ["seg_0018", "seg_0019"],
      "summary": "用版本化契约替代大泥球脚本。"
    }
  ],
  "quotes": [
    {
      "quote_id": "q_01",
      "text": "真正的护城河不是提示词写多长，而是失败时只重跑最后一步",
      "start_ms": 104200,
      "end_ms": 109100,
      "segment_id": "seg_0019",
      "speaker_id": "spk_1",
      "type": "claim",
      "highlight_keywords": ["护城河", "只重跑最后一步"],
      "score": 0.94
    }
  ],
  "segments": [
    {
      "id": "seg_0001",
      "source_segment_id": "sentence_0004",
      "speaker_id": "spk_0",
      "start_ms": 0,
      "end_ms": 4200,
      "source_start_ms": 18300,
      "source_end_ms": 22920,
      "text": "很多团队做 Agent 都在 Demo 阶段卡住了。",
      "tokens": [
        { "text": "很多", "start_ms": 0, "end_ms": 380, "source_start_ms": 18300, "source_end_ms": 18718, "confidence": 0.98 },
        { "text": "团队", "start_ms": 380, "end_ms": 790, "source_start_ms": 18718, "source_end_ms": 19169, "confidence": 0.99 },
        { "text": "Agent", "start_ms": 1050, "end_ms": 1520, "source_start_ms": 19455, "source_end_ms": 19972, "confidence": 0.97 }
      ]
    }
  ],
  "source_spans": [
    {
      "span_index": 0,
      "source_start_ms": 18300,
      "source_end_ms": 22920,
      "out_start_ms": 0,
      "out_end_ms": 4200,
      "speed": 1.1,
      "source_segment_ids": ["sentence_0004"],
      "adjustment_reason": "hybrid_valley",
      "confidence": 0.95
    }
  ],
  "cuts_ms": [4200],
  "cuts": [
    {
      "cut_index": 0,
      "timeline_ms": 4200,
      "kind": "sentence_cut",
      "prev_span_index": 0,
      "next_span_index": 1,
      "source_out_ms": 22920,
      "source_in_ms": 26100,
      "gap_removed_ms": 3180,
      "source_segment_before": "sentence_0004",
      "source_segment_after": "sentence_0006",
      "speaker_changed": false,
      "jump_cut_eligible": true,
      "recommended_zoom_toggle": true,
      "seam_fade_ms": 6
    }
  ],
  "qc": {
    "machine_qc": {
      "status": "pass",
      "checked_at": "2026-11-29T22:12:10+08:00",
      "decode_ok": true,
      "corrupt_frames": 0,
      "loudness_ok": true,
      "seam_asr_checked": 18,
      "seam_suspect_cuts": []
    },
    "semantic_review": {
      "status": "pass",
      "checked_at": "2026-11-29T22:11:02+08:00",
      "model": "qwen-max",
      "issues_found": 0,
      "auto_restored_ids": [],
      "pending_suggestions": []
    },
    "copy_confirmation": {
      "status": "pending",
      "confirmed_at": null,
      "copy_sheet_sha256": null
    },
    "human_review": {
      "status": "approved",
      "reviewed_at": "2026-11-29T22:10:40+08:00",
      "reviewer": "michael",
      "review_mode": "review_html",
      "notes": "主线紧凑，同意导出"
    }
  },
  "fingerprints": {
    "source_sha256": "9c3a2b81f0e41b6d4c7f991a0d8b2e33a5c7e9012f456a78b9c0d1e2f3a4b5c6",
    "prep_config_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "transcript_sha256": "a1b2c3d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef0",
    "edl_sha256": "b2c3d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef012",
    "export_config_sha256": "c3d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef01234",
    "edited_video_sha256": "1f4d6e8a90b1c2d3e4f5a6b7c8d9e0f123456789abcdef0123456789abcdef01",
    "handoff_content_sha256": "d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef0123456"
  }
}
```

---

### 3.2 `brand_profile.json`（`talkcut.brand_profile/v1`）— 品牌视觉、默认引擎与文案门禁体系

> **设计继承与净化（重构自手工川 `lov-branding-consistency` & `profile_store.py`）**：
> - **位置**：全局存 `~/.talkcut/brands/<brand_id>.json`（团队可放 `assets/brands/` 随仓分发），项目级局部覆盖存 `<project_dir>/brand_override.json`。
> - **6 层解析优先级**（从高到低）：`CLI 显式参数` > `项目 brand_override.json` > `全局 ~/.talkcut/brands/<brand_id>.json` > `全局 ~/.talkcut/config.json` > `画面自动取色 suggest_palette` > `内置安全默认值`。
> - **持久化护栏**：`pe brand set <brand_id> <path> <json_value> --confirm` 必须显式带 `--confirm`（用户口头确认后方可持久化）、`0o600` 原子替换、自增 `revision`。
> - **硬密钥防火墙**：同时拦截**键名**（含 `token|secret|password|credential|cookie|api_key|apikey|private_key|bearer|authorization`）与**值特征**（匹配 `sk-`, `ghp_`, `nvapi-`, `AIza`, `ak-`, JWT），确保品牌配置文件 100% 可安全提交团队 Git 与共享。
> - **受众可见性防火墙与冷读者规则**（供 `video-polish` Gate 2 `copy_sheet.md` 审计）：禁止把“封面图 / 官方 Logo / AI 生成 / 上一版 / 刚才按你要求”等制作链或会话历史词写进观众可见标题/字幕/提问卡/封面文案。

#### 精确字段定义

| 字段路径 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema_version` | `string` | 是 | `"talkcut.brand_profile/v1"` |
| `brand_id` | `string` | 是 | 匹配 `^[a-z0-9]+(?:-[a-z0-9]+)*$` |
| `display_name` | `string` | 是 | 人类可读频道/品牌名 |
| `revision` | `int` | 是 | 每次持久化写回自增（起始 1） |
| `updated_at` | `string` | 是 | ISO-8601 时间戳 |
| `identity` | `object` | 是 | `{ channel_name, host_name, host_title, tagline, website, default_speakers: [{ name, title, role }] }` |
| `palette` | `object` | 是 | `{ mode: "fixed"\|"auto_from_frame", primary, accent, text_primary, text_secondary, bg_dark, bg_gradient_top, bg_gradient_bottom, subtitle_highlight, progress_bar_active, progress_bar_track, badge_bg, danger_accent }` |
| `typography` | `object` | 是 | `{ title_font, body_font, mono_font, font_fallback_chain[], title_weight, subtitle_size_9x16, subtitle_size_16x9, stroke_width, stroke_color, shadow_depth }` |
| `safe_zones` | `object` | 是 | 分画幅像素安全边界：`9x16: { width: 1080, height: 1920, top_px, bottom_px, left_px, right_px, subtitle_y_px, progress_bar_y_px, title_y_px }`、`16x9: { width: 1920, height: 1080, top_px, bottom_px, left_px, right_px, subtitle_y_px, progress_bar_y_px, title_y_px }`、`face_avoidance_margin_px` |
| `subtitle_style` | `object` | 是 | `{ preset: "chaobai_gold"\|"clean_minimal"\|"karaoke_pop"\|"editorial_dark", max_lines: 1..2, max_width_ratio: 0.70..0.92, highlight_keywords: bool, progress_bar_enabled: bool, progress_bar_position: "top"\|"above_subtitle", background_pill: bool, track_b_word_karaoke: bool }` |
| `watermark` | `object` | 是 | `{ enabled: bool, logo_path: str\|null, text: str\|null, corner: "tl"\|"tr"\|"bl"\|"br", opacity: 0.0..1.0, scale_ratio: float, margin_px: int }` |
| `camera` | `object` | 是 | `{ default_aspect: "9x16"\|"16x9"\|"source", framing_mode: "auto"\|"center"\|"light-director"\|"heavy-director", interview_auto_camera: bool, interview_default_tier: "light-director"\|"heavy-director", face_y_ratio: float (默认 0.32，供空镜避脸保底), jump_cut_zoom: bool, jump_cut_scale: 1.0..1.25, min_shot_ms: int, breather_interval_ms: int, breather_duration_ms: int }` |
| `engines` | `object` | 是 | `{ asr_mode: "cloud"\|"local"\|"auto", local_asr_engine: "auto"\|"mlx-qwen3"\|"sherpa-paraformer", local_asr_model: str, overlay_backend: "auto"\|"rk"\|"hyperframes", cover_cutout: "auto"\|"swift_vision"\|"none", vlm_mode: "cloud"\|"local" }` |
| `audio_defaults` | `object` | 是 | `{ target_lufs: -16.0, target_true_peak_dbtp: -3.0, default_speed: 1.0, bgm_path: str\|null, bgm_volume_db: -20.0, sfx_enabled: bool, sfx_master_gain_db: -6.0 }` |
| `copy_policy` | `object` | 是 | `{ brand_role: str, target_audience: str, tone: list[str], forbidden_phrases: list[str], internal_jargon_blocklist: list[str], enforce_visibility_firewall: bool, enforce_cold_reader_check: bool, zero_copy_when_redundant: bool }` |
| `records` | `object` | 否 | 经用户显式 `--confirm` 持久化的技能级偏好键值（命名空间 `records.<skill>.<key>`） |

#### 完整示例

```json
{
  "schema_version": "talkcut.brand_profile/v1",
  "brand_id": "superbrain-org",
  "display_name": "超脑 AI 孵化器",
  "revision": 3,
  "updated_at": "2026-11-29T21:00:00+08:00",
  "identity": {
    "channel_name": "超脑 AI 孵化器",
    "host_name": "Michael 佳梁",
    "host_title": "超脑创始人",
    "tagline": "和一线实干者一起把 AI 落到真实业务",
    "website": "supermind-ai.cn",
    "default_speakers": [
      { "name": "Michael", "title": "超脑创始人", "role": "host" }
    ]
  },
  "palette": {
    "mode": "auto_from_frame",
    "primary": "#D4AF37",
    "accent": "#F5C542",
    "text_primary": "#FFFFFF",
    "text_secondary": "#D6DCE5",
    "bg_dark": "#0B0F1A",
    "bg_gradient_top": "#0B0F1A",
    "bg_gradient_bottom": "#151D30",
    "subtitle_highlight": "#FFD54F",
    "progress_bar_active": "#E6B84C",
    "progress_bar_track": "rgba(255,255,255,0.22)",
    "badge_bg": "#1E293B",
    "danger_accent": "#EF4444"
  },
  "typography": {
    "title_font": "PingFang SC",
    "body_font": "PingFang SC",
    "mono_font": "SF Mono",
    "font_fallback_chain": ["PingFang SC", "Hiragino Sans GB", "Noto Sans SC", "sans-serif"],
    "title_weight": 800,
    "subtitle_size_9x16": 54,
    "subtitle_size_16x9": 46,
    "stroke_width": 3,
    "stroke_color": "#000000",
    "shadow_depth": 2
  },
  "safe_zones": {
    "9x16": {
      "width": 1080,
      "height": 1920,
      "top_px": 140,
      "bottom_px": 340,
      "left_px": 48,
      "right_px": 150,
      "subtitle_y_px": 1490,
      "progress_bar_y_px": 1390,
      "title_y_px": 220
    },
    "16x9": {
      "width": 1920,
      "height": 1080,
      "top_px": 64,
      "bottom_px": 110,
      "left_px": 80,
      "right_px": 80,
      "subtitle_y_px": 940,
      "progress_bar_y_px": 875,
      "title_y_px": 80
    },
    "face_avoidance_margin_px": 24
  },
  "subtitle_style": {
    "preset": "chaobai_gold",
    "max_lines": 2,
    "max_width_ratio": 0.84,
    "highlight_keywords": true,
    "progress_bar_enabled": true,
    "progress_bar_position": "above_subtitle",
    "background_pill": false,
    "track_b_word_karaoke": false
  },
  "watermark": {
    "enabled": true,
    "logo_path": "~/.talkcut/brands/assets/superbrain-logo.png",
    "text": null,
    "corner": "tr",
    "opacity": 0.78,
    "scale_ratio": 0.08,
    "margin_px": 40
  },
  "camera": {
    "default_aspect": "9x16",
    "framing_mode": "auto",
    "interview_auto_camera": true,
    "interview_default_tier": "light-director",
    "face_y_ratio": 0.32,
    "jump_cut_zoom": true,
    "jump_cut_scale": 1.14,
    "min_shot_ms": 2200,
    "breather_interval_ms": 20000,
    "breather_duration_ms": 2000
  },
  "engines": {
    "asr_mode": "cloud",
    "local_asr_engine": "auto",
    "local_asr_model": "0.6b-8bit",
    "overlay_backend": "auto",
    "cover_cutout": "auto",
    "vlm_mode": "cloud"
  },
  "audio_defaults": {
    "target_lufs": -16.0,
    "target_true_peak_dbtp": -3.0,
    "default_speed": 1.0,
    "bgm_path": null,
    "bgm_volume_db": -20.0,
    "sfx_enabled": true,
    "sfx_master_gain_db": -6.0
  },
  "copy_policy": {
    "brand_role": "一线 AI 创业与工程实干社区",
    "target_audience": "创业者、独立开发者与技术负责人",
    "tone": ["克制", "具体", "讲事实不煽情"],
    "forbidden_phrases": ["重磅来袭", "史诗级", "颠覆一切", "震惊", "官方出品", "精心打造"],
    "internal_jargon_blocklist": ["正文首图", "封面图", "渲染导出", "Prompt", "上一稿", "按你的要求"],
    "enforce_visibility_firewall": true,
    "enforce_cold_reader_check": true,
    "zero_copy_when_redundant": true
  },
  "records": {
    "talkcut": { "default_speed": 1.08 },
    "video-polish": { "prefer_cover_cutout": true }
  }
}
```

---

### 3.3 `overlay_spec.json`（`talkcut.overlay_spec/v1`）— 引擎无关的动效/字幕特效统一 DSL

> **核心设计**：
> 1. **双后端无感切换**：同一份 `overlay_spec.json` 可由 `rk_adapter.py`（≤3 人，本机 `remotion-kit` 扩展）或 `hyperframes_adapter.py`（≥4 人商用，Apache-2.0 HTML+CSS+GSAP + Headless Chrome）渲染出完全等价的带 Alpha 通道透明视频（ProRes 4444 `yuva444p10le` `.mov` 或 VP9 alpha `.webm`）。
> 2. **稀疏时间窗渲染（Sparse Windows）**：5 分钟视频只有 10 个 2 秒特效时，`overlay_bridge` 自动把邻近事件合并为稀疏窗口 `render_windows[]`（仅渲染 ~22 秒透明轨而非全片 300 秒！），速度提升 10×+，再由 FFmpeg `overlay=enable='between(t,...)'` 精确叠回底片。
> 3. **双来源汇聚**：`video-polish` 写入字幕/冲击大字/人名条/提问卡，`video-broll` 对抽象概念生成的 `graphicCard` 也统一写入本 DSL，避免二次编码。

#### 精确字段定义

| 字段路径 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema_version` | `string` | 是 | `"talkcut.overlay_spec/v1"` |
| `project_id` / `cut_name` | `string` | 是 | 项目与切片标识 |
| `handoff_sha256` | `string` | 是 | 绑定上游 `handoff.json` 内容哈希 |
| `canvas` | `object` | 是 | `{ width: int, height: int, fps: float, duration_ms: int, aspect_ratio: "9x16"\|"16x9" }` |
| `backend` | `object` | 是 | `{ preferred: "auto"\|"rk"\|"hyperframes", resolved: "rk"\|"hyperframes"\|null, render_mode: "sparse_windows"\|"full_track", merge_window_gap_ms: 1500, codec: "prores_4444"\|"vp9_alpha", pixel_format: "yuva444p10le"\|"yuva420p", container: "mov"\|"webm" }` |
| `theme_tokens` | `object` | 是 | 从 `brand_profile.json` 冻结的视觉快照（`primary`, `accent`, `text_primary`, `bg_dark`, `font_family`, `safe_zone`），确保缓存哈希自包含 |
| `events[]` | `array<object>` | 是 | 动效事件数组，每项包含：<br>• `event_id` (`string`, 唯一)<br>• `kind` (`enum` 15 种):<br>  - 字幕特效组：`"popIn" \| "wordKaraoke" \| "typewriter" \| "highlightPill"`<br>  - 冲击与呼出卡片组：`"slam" \| "stamp" \| "equation" \| "qaCard" \| "lowerThird" \| "chapterCard" \| "dataCounter" \| "graphicCard"`<br>  - 镜头/静图/转场组（声明为 `ffmpeg_native`）：`"jumpCutZoom" \| "kenBurns" \| "transition"`<br>• `origin`: `"video-polish" \| "video-broll" \| "manual"`（支持 `video-broll` 图解卡片按 `origin == "video-broll"` 幂等合入，不覆盖人工/包装事件）<br>• `renderer_track`: `"overlay_alpha" \| "ffmpeg_native" \| "ass"`<br>• `start_ms` / `end_ms` (`int`, `end_ms > start_ms`)<br>• `z_index` (`int`, 默认 10)<br>• `position`: `{ x: number\|string, y: number\|string, anchor: "center"\|"topLeft"\|"bottomCenter"\|"auto", safe_zone_clamped: bool }`<br>• `size`: `{ width: number\|string\|null, height: number\|string\|null }`<br>• `motion`: `{ in_preset, out_preset, in_ms, out_ms, easing: "spring"\|"slam_stop"\|"easeOutCubic"\|"linear", spring_config: { damping, stiffness, mass }\|null }`<br>• `style`: `{ font_size, color, accent_color, weight, stroke_width, stroke_color, bg_color, radius, shadow }`<br>• `payload`: 按 `kind` 强类型定义（见下表）；文案字段按 `overlay.<event_id>.<field>` 与 Gate 2 `copy_sheet.md` 双向同步<br>• `preview_png_rel_path`: `string \| null`（`graphicCard` 等静态卡片在关闭 Track B 时由 Track A 直接叠图降级）<br>• `sfx_cue_hint`: `{ sfx_category: string\|null, offset_ms: int, gain_db: float\|null } \| null`<br>• `visual_qc`: `{ still_time_ms: int, still_png_rel_path: string\|null, status: "pending"\|"pass"\|"fail", notes: string }` |
| `render_windows[]` | `array<object>` | 否 | 渲染期自动计算的合并透明窗：`[{ window_id, start_ms, end_ms, event_ids[], output_rel_path, window_sha256, backend_used, cached }]` |

#### `events[].payload` 核心类型约定（对齐 `03-polish-motion-sfx-cover.md` 与 `05-skill-video-broll.md`）

| `kind` | `payload` 精确字段 |
|---|---|
| `slam` | `{ text: str, subtext: str\|null, start_scale: 1.35, end_scale: 1.0, stop_ms: 125, motion_blur_px: 3.0, gold_sheen: bool }` |
| `wordKaraoke` | `{ segment_id: str, tokens: [{ text, start_ms, end_ms, highlight: bool }], active_scale: 1.12, active_color: str }` |
| `popIn` / `highlightPill` | `{ text: str, emphasis_words: list[str], pill_color: str\|null }` |
| `typewriter` | `{ text: str, chars_per_sec: float, show_cursor: bool }` |
| `stamp` | `{ label: str, angle_deg: -12.0, border_style: "double"\|"solid", color: str }` |
| `equation` | `{ steps: [{ left: str, operator: str, right: str, reveal_at_ms: int }], result: str }` |
| `qaCard` | `{ question: str, badge: str ("Q&A"\|"核心问题"), speaker_hint: str\|null }` |
| `lowerThird` | `{ name: str, title: str, org: str\|null, side: "left"\|"right" }` |
| `chapterCard` | `{ chapter_index: int, number_label: str ("02"), title: str, subtitle: str\|null }` |
| `dataCounter` | `{ from_value: float, to_value: float, decimals: int, prefix: str, suffix: str, label: str }` |
| `graphicCard` | `{ template: "compare_2col"\|"flow_steps"\|"metric_callout"\|"quote_card"\|"architecture", title: str, items: list[dict], footnote: str\|null }` |

#### 完整示例

```json
{
  "schema_version": "talkcut.overlay_spec/v1",
  "created_at": "2026-11-29T22:20:00+08:00",
  "updated_at": "2026-11-29T22:21:15+08:00",
  "project_id": "20261129-ai-agent-interview",
  "cut_name": "default",
  "handoff_sha256": "d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef0123456",
  "canvas": {
    "width": 1080,
    "height": 1920,
    "fps": 30.0,
    "duration_ms": 284600,
    "aspect_ratio": "9x16"
  },
  "backend": {
    "preferred": "auto",
    "resolved": "rk",
    "render_mode": "sparse_windows",
    "merge_window_gap_ms": 1500,
    "codec": "prores_4444",
    "pixel_format": "yuva444p10le",
    "container": "mov"
  },
  "theme_tokens": {
    "primary": "#D4AF37",
    "accent": "#F5C542",
    "text_primary": "#FFFFFF",
    "bg_dark": "#0B0F1A",
    "font_family": ["PingFang SC", "Hiragino Sans GB", "Noto Sans SC", "sans-serif"],
    "safe_zone": { "top_px": 140, "bottom_px": 340, "left_px": 48, "right_px": 150 }
  },
  "events": [
    {
      "event_id": "ov_lt_01",
      "kind": "lowerThird",
      "origin": "video-polish",
      "renderer_track": "overlay_alpha",
      "start_ms": 4800,
      "end_ms": 9300,
      "z_index": 20,
      "position": { "x": 64, "y": 1280, "anchor": "topLeft", "safe_zone_clamped": true },
      "size": { "width": 560, "height": null },
      "motion": {
        "in_preset": "slideLeft",
        "out_preset": "fade",
        "in_ms": 320,
        "out_ms": 280,
        "easing": "spring",
        "spring_config": { "damping": 18, "stiffness": 180, "mass": 0.9 }
      },
      "style": {
        "font_size": 42,
        "color": "#FFFFFF",
        "accent_color": "#D4AF37",
        "weight": 700,
        "stroke_width": 0,
        "stroke_color": "#000000",
        "bg_color": "rgba(11,15,26,0.82)",
        "radius": 14,
        "shadow": "0 8px 24px rgba(0,0,0,0.35)"
      },
      "payload": {
        "name": "张伟",
        "title": "资深 AI 系统架构师",
        "org": "超脑导师",
        "side": "left"
      },
      "sfx_cue_hint": { "sfx_category": "whoosh_soft", "offset_ms": -40, "gain_db": -12.0 },
      "visual_qc": {
        "still_time_ms": 6200,
        "still_png_rel_path": "work/stills/ov_lt_01.png",
        "status": "pass",
        "notes": "位于安全区内，未遮挡下巴与字幕"
      }
    },
    {
      "event_id": "ov_slam_01",
      "kind": "slam",
      "origin": "video-polish",
      "renderer_track": "overlay_alpha",
      "start_ms": 106800,
      "end_ms": 109100,
      "z_index": 30,
      "position": { "x": "center", "y": 320, "anchor": "center", "safe_zone_clamped": true },
      "size": { "width": 900, "height": null },
      "motion": {
        "in_preset": "slam",
        "out_preset": "fade",
        "in_ms": 125,
        "out_ms": 220,
        "easing": "slam_stop",
        "spring_config": null
      },
      "style": {
        "font_size": 92,
        "color": "#F5C542",
        "accent_color": "#FFFFFF",
        "weight": 900,
        "stroke_width": 5,
        "stroke_color": "#0B0F1A",
        "bg_color": null,
        "radius": 0,
        "shadow": "0 12px 32px rgba(0,0,0,0.55)"
      },
      "payload": {
        "text": "只重跑最后一步",
        "subtext": "SHA-256 增量缓存 DAG",
        "start_scale": 1.35,
        "end_scale": 1.0,
        "stop_ms": 125,
        "motion_blur_px": 3.0,
        "gold_sheen": true
      },
      "sfx_cue_hint": { "sfx_category": "stamp_thud", "offset_ms": 0, "gain_db": -8.0 },
      "visual_qc": {
        "still_time_ms": 107200,
        "still_png_rel_path": "work/stills/ov_slam_01.png",
        "status": "pass",
        "notes": "金色扫光清晰，无溢屏"
      }
    }
  ],
  "render_windows": [
    {
      "window_id": "win_01",
      "start_ms": 4800,
      "end_ms": 9300,
      "event_ids": ["ov_lt_01"],
      "output_rel_path": "work/overlays/win_01.mov",
      "window_sha256": "5a9e1f2c3b4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7",
      "backend_used": "rk",
      "cached": true
    },
    {
      "window_id": "win_02",
      "start_ms": 106800,
      "end_ms": 109100,
      "event_ids": ["ov_slam_01"],
      "output_rel_path": "work/overlays/win_02.mov",
      "window_sha256": "8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f1a0b9c8d7e6f5a4b3c2d1e0f9a8b7c",
      "backend_used": "rk",
      "cached": false
    }
  ]
}
```

---

### 3.4 `broll_plan.json`（`talkcut.broll_plan/v1`）— 空镜锚点、四源定位、3 种铺放与锁版契约

#### 精确字段定义

| 字段路径 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `schema_version` | `string` | 是 | `"talkcut.broll_plan/v1"` |
| `project_id` / `cut_name` | `string` | 是 | 项目与切片标识 |
| `handoff_sha256` | `string` | 是 | 绑定 `handoff.json` 哈希 |
| `status` | `enum` | 是 | `"draft" \| "reviewing" \| "locked"`（经 Gate B Contact Sheet 锁定后置 `"locked"`；`pe broll fetch` 完成后**保持 `"locked"`** 并置 `assets_ready: true`。`pe polish render` 与 `nle_export` 仅在 `status == "locked" && assets_ready == true` 时合入） |
| `assets_ready` | `bool` | 是 | 所有启用槽位高清素材/取证视频已拉取并过 SHA-256 校验后为 `true` |
| `locked_at` / `fetched_at` | `string \| null` | 是 | 人工锁定时间与素材拉取完成时间 |
| `plan_hash` | `string` | 是 | 锁定后全部启用槽位的规范化 SHA-256（防绕过选片页篡改） |
| `contact_sheet_rel_path` | `string \| null` | 是 | Gate B 离线选片页路径（`broll_contact_sheet.html`） |
| `constraints` | `object` | 是 | `{ min_interval_ms: 6000, min_duration_ms: 2000, max_duration_ms: 6000, protect_hook_ms: 3500, protect_outro_ms: 4000, seam_buffer_ms: 150, strict_no_early_entry: true, mute_source_audio: true, avoid_front_face: true }` |
| `slots[]` | `array<object>` | 是 | 空镜插槽列表，每项在顶层直出总控直读字段 + 嵌套详情：<br>• **顶层直读字段**（供 `pe polish render` 与 `nle_export` 零解包消费）：`slot_id`, `enabled`, `start_ms`, `end_ms`, `mode` (`"cover"\|"overlay"\|"split"`), `local_path`, `sha256`, `fade_ms` (`150..250`), `mute_audio` (强制 `true`)<br>• `anchor`: `{ segment_id, sentence_text, trigger_word, trigger_word_start_ms, trigger_word_end_ms }` — **硬不变量：`start_ms >= anchor.trigger_word_start_ms`**，`2000 <= (end_ms - start_ms) <= 6000`<br>• `source_kind`: `"local" \| "stock" \| "proof" \| "graphic"`<br>• `placement`: `{ aspect_fit: "crop_center"\|"crop_smart"\|"contain"\|"blur_pillarbox", overlay_box: { x_ratio, y_ratio, width_ratio, height_ratio, border_radius_px, border_color, shadow, face_avoidance_applied, face_iou }\|null, split_ratio_top: float\|null, ken_burns: { enabled, start_scale, end_scale, pan_x, pan_y }\|null }`<br>• `transition`: `{ in_type: "fade"\|"scale_fade"\|"slide_up"\|"none", in_ms: 150..250, out_type: "fade"\|"scale_fade"\|"none", out_ms: 150..250 }`<br>• `sfx_cue`: `{ sfx_category, offset_ms }\|null`（按 `origin: "video-broll"` 幂等合入 `sfx_plan.json`）<br>• `search_query`: `{ zh_concept, en_visual_queries[], proof_target: { url, selector, highlight_box, scroll_record, scroll_duration_ms, theme }\|null, graphic_event_id: str\|null }`<br>• `candidates[]`: Top-3 候选（`candidate_id`, `provider`, `media_type`, `remote_id`, `remote_url`, `preview_thumb_rel_path`, `preview_clip_rel_path`, `local_lib_asset_id`, `width`, `height`, `duration_ms`, `fps`, `vlm_scores: { relevance, watermark_free, no_competing_face, color_harmony, total }`, `license: { name, attribution_required, author, source_url }`）<br>• `selected_candidate_id`: `string \| null`<br>• `selected`: `{ archived_to_local_lib, local_lib_asset_id, trim_start_ms, trim_end_ms, overlay_spec_event_id, preview_png_rel_path }` |

#### 完整示例

```json
{
  "schema_version": "talkcut.broll_plan/v1",
  "created_at": "2026-11-29T22:15:00+08:00",
  "updated_at": "2026-11-29T22:18:40+08:00",
  "project_id": "20261129-ai-agent-interview",
  "cut_name": "default",
  "handoff_sha256": "d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef0123456",
  "status": "locked",
  "assets_ready": true,
  "locked_at": "2026-11-29T22:18:05+08:00",
  "fetched_at": "2026-11-29T22:18:40+08:00",
  "plan_hash": "44556677889900aabbccddeeff11223344556677889900aabbccddeeff112233",
  "contact_sheet_rel_path": "broll/broll_contact_sheet.html",
  "constraints": {
    "min_interval_ms": 6000,
    "min_duration_ms": 2000,
    "max_duration_ms": 6000,
    "protect_hook_ms": 3500,
    "protect_outro_ms": 4000,
    "seam_buffer_ms": 150,
    "strict_no_early_entry": true,
    "mute_source_audio": true,
    "avoid_front_face": true
  },
  "slots": [
    {
      "slot_id": "br_01",
      "enabled": true,
      "start_ms": 34200,
      "end_ms": 38400,
      "mode": "overlay",
      "local_path": "broll/fetched/br_01_proof.mp4",
      "sha256": "7f6e5d4c3b2a1908f7e6d5c4b3a21908f7e6d5c4b3a21908f7e6d5c4b3a21908",
      "fade_ms": 200,
      "mute_audio": true,
      "anchor": {
        "segment_id": "seg_0007",
        "sentence_text": "我们把开源仓库里的缓存架构改成了增量 DAG。",
        "trigger_word": "开源仓库",
        "trigger_word_start_ms": 34200,
        "trigger_word_end_ms": 34820
      },
      "source_kind": "proof",
      "placement": {
        "aspect_fit": "contain",
        "overlay_box": {
          "x_ratio": 0.08,
          "y_ratio": 0.14,
          "width_ratio": 0.84,
          "height_ratio": 0.34,
          "border_radius_px": 20,
          "border_color": "#D4AF37",
          "shadow": true,
          "face_avoidance_applied": true,
          "face_iou": 0.0
        },
        "split_ratio_top": null,
        "ken_burns": null
      },
      "transition": {
        "in_type": "scale_fade",
        "in_ms": 200,
        "out_type": "fade",
        "out_ms": 180
      },
      "sfx_cue": { "sfx_category": "camera_click", "offset_ms": 0 },
      "search_query": {
        "zh_concept": "开源仓库增量 DAG 页面实证",
        "en_visual_queries": [],
        "proof_target": {
          "url": "https://github.com/example/paper-edit-studio",
          "selector": "article.markdown-body",
          "highlight_box": { "text_match": "SHA-256" },
          "scroll_record": true,
          "scroll_duration_ms": 4500,
          "theme": "dark"
        },
        "graphic_event_id": null
      },
      "candidates": [
        {
          "candidate_id": "cand_01",
          "provider": "playwright",
          "media_type": "video",
          "remote_id": null,
          "remote_url": "https://github.com/example/paper-edit-studio",
          "preview_thumb_rel_path": "broll/previews/br_01_cand_01.png",
          "preview_clip_rel_path": "broll/fetched/br_01_proof.mp4",
          "local_lib_asset_id": null,
          "width": 1600,
          "height": 960,
          "duration_ms": 4500,
          "fps": 30.0,
          "vlm_scores": { "relevance": 5, "watermark_free": true, "no_competing_face": true, "color_harmony": 5, "total": 5.0 },
          "license": { "name": "self_capture", "attribution_required": false, "author": null, "source_url": "https://github.com/example/paper-edit-studio" }
        }
      ],
      "selected_candidate_id": "cand_01",
      "selected": {
        "archived_to_local_lib": false,
        "local_lib_asset_id": null,
        "trim_start_ms": 0,
        "trim_end_ms": 4200,
        "overlay_spec_event_id": null,
        "preview_png_rel_path": null
      }
    },
    {
      "slot_id": "br_02",
      "enabled": true,
      "start_ms": 62500,
      "end_ms": 66000,
      "mode": "cover",
      "local_path": "broll/fetched/br_02_pexels_88421.mp4",
      "sha256": "3c2b1a09f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d6c5b4a39281706f5e4d",
      "fade_ms": 200,
      "mute_audio": true,
      "anchor": {
        "segment_id": "seg_0012",
        "sentence_text": "深夜团队还在盯着终端排查模型延迟。",
        "trigger_word": "终端排查",
        "trigger_word_start_ms": 62500,
        "trigger_word_end_ms": 63100
      },
      "source_kind": "stock",
      "placement": {
        "aspect_fit": "crop_smart",
        "overlay_box": null,
        "split_ratio_top": null,
        "ken_burns": null
      },
      "transition": {
        "in_type": "fade",
        "in_ms": 200,
        "out_type": "fade",
        "out_ms": 200
      },
      "sfx_cue": { "sfx_category": "whoosh_soft", "offset_ms": -40 },
      "search_query": {
        "zh_concept": "工程师深夜看代码终端",
        "en_visual_queries": ["software engineer typing terminal dark office night", "glowing code screen hands keyboard dark studio"],
        "proof_target": null,
        "graphic_event_id": null
      },
      "candidates": [
        {
          "candidate_id": "cand_pexels_88421",
          "provider": "pexels",
          "media_type": "video",
          "remote_id": "88421",
          "remote_url": "https://www.pexels.com/video/88421/",
          "preview_thumb_rel_path": "broll/previews/br_02_pexels_88421.jpg",
          "preview_clip_rel_path": null,
          "local_lib_asset_id": null,
          "width": 1080,
          "height": 1920,
          "duration_ms": 8200,
          "fps": 30.0,
          "vlm_scores": { "relevance": 4.8, "watermark_free": true, "no_competing_face": true, "color_harmony": 4.6, "total": 4.7 },
          "license": { "name": "Pexels License", "attribution_required": false, "author": "Tima Miroshnichenko", "source_url": "https://www.pexels.com/video/88421/" }
        }
      ],
      "selected_candidate_id": "cand_pexels_88421",
      "selected": {
        "archived_to_local_lib": true,
        "local_lib_asset_id": "lib_3c2b1a09f8e7",
        "trim_start_ms": 1000,
        "trim_end_ms": 4500,
        "overlay_spec_event_id": null,
        "preview_png_rel_path": null
      }
    }
  ]
}
```

---

### 3.5 `sfx_plan.json`（`talkcut.sfx_plan/v1`）— 音效事件、来源、增益、尾音测算与 BGM 压低契约

#### 精确字段定义

| 字段路径 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `schema_version` | `string` | 是 | `"talkcut.sfx_plan/v1"` |
| `project_id` / `cut_name` | `string` | 是 | 项目与切片标识 |
| `handoff_sha256` | `string` | 是 | 绑定 `handoff.json` 哈希 |
| `enabled` | `bool` | 是 | 总开关 |
| `master_limits` | `object` | 是 | `{ target_lufs: -16.0, max_true_peak_dbtp: -3.0, sfx_master_gain_db: -6.0, min_event_spacing_ms: 800, max_concurrent_sfx: 2 }`（防声音轰炸） |
| `bgm` | `object` | 是 | `{ enabled: bool, track_path: str\|null, track_sha256: str\|null, loop: bool, base_volume_db: float (-24..-14), fade_in_ms: int, fade_out_ms: int, sidechain_ducking: { enabled: bool, threshold_db: -24.0, ratio: 6.0, attack_ms: 35, release_ms: 280, makeup_db: 0.0, knee_db: 4.0 } }` |
| `events[]` | `array<object>` | 是 | 音效事件列表：<br>• `sfx_id`: `"sfx_01"`<br>• `enabled`: `bool`<br>• `trigger_source`: `"cut_zoom" \| "overlay_event" \| "chapter_start" \| "broll_in" \| "manual"`<br>• `trigger_ref_id`: 关联事件/切点/空镜 ID<br>• `trigger_ms`: 原始对齐时刻<br>• `offset_ms`: 提前/延后微调（如 `-40` 制造气声前导）<br>• `play_at_ms`: 实际混音起点 `max(0, trigger_ms + offset_ms)`<br>• `category`: `"whoosh_soft" \| "whoosh_fast" \| "pop_clean" \| "stamp_thud" \| "ding_warm" \| "typewriter_tick" \| "subtle_riser" \| "camera_click" \| "chime_chapter" \| "swoosh_out" \| "custom"`<br>• `asset`: `{ origin: "builtin_core_cc0" \| "freesound_cc0" \| "local_custom", asset_id, local_path, sha256, license, attribution }`<br>• `envelope`: `{ gain_db: float, trim_start_ms: int, trim_end_ms: int, raw_duration_ms: int, effective_tail_ms: int (-48dB 衰减实测尾音时长), fade_in_ms: int, fade_out_ms: int, pan: float (-1.0..1.0) }` |
| `post_mix_verification` | `object` | 是 | `{ verified: bool, measured_lufs: float\|null, measured_true_peak_dbtp: float\|null, clipped_events: int }` |

#### 完整示例

```json
{
  "schema_version": "talkcut.sfx_plan/v1",
  "created_at": "2026-11-29T22:22:00+08:00",
  "updated_at": "2026-11-29T22:22:02+08:00",
  "project_id": "20261129-ai-agent-interview",
  "cut_name": "default",
  "handoff_sha256": "d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef0123456",
  "enabled": true,
  "master_limits": {
    "target_lufs": -16.0,
    "max_true_peak_dbtp": -3.0,
    "sfx_master_gain_db": -6.0,
    "min_event_spacing_ms": 800,
    "max_concurrent_sfx": 2
  },
  "bgm": {
    "enabled": true,
    "track_path": "~/.talkcut/bgm/minimal_tech_loop.mp3",
    "track_sha256": "44aa55bb66cc77dd88ee99ff00112233445566778899aabbccddeeff00112233",
    "loop": true,
    "base_volume_db": -20.0,
    "fade_in_ms": 1200,
    "fade_out_ms": 2200,
    "sidechain_ducking": {
      "enabled": true,
      "threshold_db": -24.0,
      "ratio": 6.0,
      "attack_ms": 35,
      "release_ms": 280,
      "makeup_db": 0.0,
      "knee_db": 4.0
    }
  },
  "events": [
    {
      "sfx_id": "sfx_01",
      "enabled": true,
      "trigger_source": "overlay_event",
      "trigger_ref_id": "ov_lt_01",
      "trigger_ms": 4800,
      "offset_ms": -40,
      "play_at_ms": 4760,
      "category": "whoosh_soft",
      "asset": {
        "origin": "builtin_core_cc0",
        "asset_id": "core_whoosh_soft_v1",
        "local_path": "assets/sfx/core_cc0/whoosh_soft.wav",
        "sha256": "aa11bb22cc33dd44ee55ff6677889900aa11bb22cc33dd44ee55ff6677889900",
        "license": "CC0-1.0",
        "attribution": null
      },
      "envelope": {
        "gain_db": -12.0,
        "trim_start_ms": 0,
        "trim_end_ms": 340,
        "raw_duration_ms": 420,
        "effective_tail_ms": 310,
        "fade_in_ms": 10,
        "fade_out_ms": 40,
        "pan": 0.0
      }
    },
    {
      "sfx_id": "sfx_02",
      "enabled": true,
      "trigger_source": "overlay_event",
      "trigger_ref_id": "ov_slam_01",
      "trigger_ms": 106800,
      "offset_ms": 0,
      "play_at_ms": 106800,
      "category": "stamp_thud",
      "asset": {
        "origin": "builtin_core_cc0",
        "asset_id": "core_stamp_thud_v1",
        "local_path": "assets/sfx/core_cc0/stamp_thud.wav",
        "sha256": "bb22cc33dd44ee55ff6677889900aa11bb22cc33dd44ee55ff6677889900aa11",
        "license": "CC0-1.0",
        "attribution": null
      },
      "envelope": {
        "gain_db": -8.0,
        "trim_start_ms": 0,
        "trim_end_ms": 480,
        "raw_duration_ms": 550,
        "effective_tail_ms": 445,
        "fade_in_ms": 0,
        "fade_out_ms": 50,
        "pan": 0.0
      }
    }
  ],
  "post_mix_verification": {
    "verified": true,
    "measured_lufs": -15.9,
    "measured_true_peak_dbtp": -3.1,
    "clipped_events": 0
  }
}
```

---

### 3.6 `polish_manifest.json`（`talkcut.polish_manifest/v1`）— 终片、封面、看板、NLE 与四态验收总清单

> **补充契约指针**：`polish_manifest.json` 同时引用由 `video-polish` 导播模块产出的 `camera_plan.json`（`schema_version: "talkcut.camera_plan/v1"`，详细字段由 `04-polish-orchestrator-camera-qa-nle.md` 定义），两者通过 `camera_plan_sha256` 接入第 4 节增量缓存 DAG。

#### 精确字段定义

| 字段路径 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema_version` | `string` | 是 | `"talkcut.polish_manifest/v1"` |
| `created_at` / `updated_at` | `string` | 是 | ISO-8601 时间戳 |
| `project_id` / `cut_name` | `string` | 是 | 项目与切片标识 |
| `mode` | `enum` | 是 | `"from_handoff" \| "standalone_video"` |
| `inputs` | `object` | 是 | 全部上游输入路径与 SHA-256：`handoff_rel_path`, `handoff_sha256`, `edited_video_sha256`, `brand_id`, `brand_profile_sha256`, `copy_sheet_rel_path`, `copy_sheet_sha256`, `camera_plan_rel_path`, `camera_plan_sha256`, `overlay_spec_rel_path`, `overlay_spec_sha256`, `broll_plan_rel_path`, `broll_plan_sha256`, `sfx_plan_rel_path`, `sfx_plan_sha256`（未启用的可选模块为 `null`） |
| `pipeline_config` | `object` | 是 | `{ aspect_ratio: "9x16"\|"16x9", track_a_enabled: bool, track_b_enabled: bool, overlay_backend: "rk"\|"hyperframes"\|"none", framing_tier: "center"\|"light-director"\|"heavy-director", jump_cut_zoom: bool, single_pass_encode: bool, audio_only_remux_used: bool, hw_encoder: "h264_videotoolbox"\|"libx264", color_space: "bt709", faststart: true }` |
| `outputs` | `object` | 是 | • `final_video`: `{ rel_path, sha256, duration_ms, width, height, fps, bitrate_kbps, file_size_bytes, codec, color_space, measured_lufs, measured_true_peak_dbtp }`<br>• `subtitles`: `{ ass_rel_path, srt_rel_path }`<br>• `backdrop_png`: `{ rel_path, sha256, palette_used }`<br>• `covers[]`: `[{ aspect: "3x4"\|"4x3"\|"16x9", rel_path, sha256, width, height, source_frame_ms, cutout_used, title_text }]`<br>• `review_board`: `{ html_rel_path, sha256, preview_video_rel_path, keyframe_thumbs[], clip_count }`<br>• `nle_exports[]`: `[{ format: "otio"\|"fcpxml"\|"edl"\|"jianying_draft", rel_path, sha256, track_counts: { video, broll, overlay, subtitle, sfx, bgm }, marker_count }]` |
| `execution` | `object` | 是 | `{ stage_timings_ms: { visual_ass, camera_plan, broll_prep, overlay_alpha, sfx_plan, final_composite, covers, nle_export, review_board, total }, cache_hits[], cache_misses[] }` |
| `qc` | `object` | 是 | **四态分离验收总账**：<br>• `machine_qc`: `{ status: "pass"\|"warn"\|"fail", checked_at, decode_ok, audio_lufs_ok, true_peak_ok, color_bt709_ok, overlay_stills_checked, overlay_stills_passed, warnings[] }`<br>• `semantic_review`: `{ status, checked_at, issues_found, inherited_from_handoff: bool }`<br>• `copy_confirmation`: `{ status: "pending"\|"confirmed"\|"stale", copy_sheet_rel_path, copy_sheet_sha256, visibility_firewall_pass, cold_reader_pass, confirmed_at }`<br>• `human_review`: `{ status: "pending"\|"approved"\|"changes_requested", board_html_rel_path, reviewed_at, reviewer, decision_json_rel_path, notes }` |

#### 完整示例

```json
{
  "schema_version": "talkcut.polish_manifest/v1",
  "created_at": "2026-11-29T22:25:00+08:00",
  "updated_at": "2026-11-29T22:26:12+08:00",
  "project_id": "20261129-ai-agent-interview",
  "cut_name": "default",
  "mode": "from_handoff",
  "inputs": {
    "handoff_rel_path": "../handoff.json",
    "handoff_sha256": "d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef0123456",
    "edited_video_sha256": "1f4d6e8a90b1c2d3e4f5a6b7c8d9e0f123456789abcdef0123456789abcdef01",
    "brand_id": "superbrain-org",
    "brand_profile_sha256": "f0e1d2c3b4a5968778695a4b3c2d1e0ff0e1d2c3b4a5968778695a4b3c2d1e0f",
    "copy_sheet_rel_path": "copy_sheet.md",
    "copy_sheet_sha256": "11223344556677889900aabbccddeeff11223344556677889900aabbccddeeff",
    "camera_plan_rel_path": "camera_plan.json",
    "camera_plan_sha256": "223344556677889900aabbccddeeff11223344556677889900aabbccddeeff11",
    "overlay_spec_rel_path": "overlay_spec.json",
    "overlay_spec_sha256": "3344556677889900aabbccddeeff11223344556677889900aabbccddeeff1122",
    "broll_plan_rel_path": "../broll/broll_plan.json",
    "broll_plan_sha256": "44556677889900aabbccddeeff11223344556677889900aabbccddeeff112233",
    "sfx_plan_rel_path": "sfx_plan.json",
    "sfx_plan_sha256": "556677889900aabbccddeeff11223344556677889900aabbccddeeff11223344"
  },
  "pipeline_config": {
    "aspect_ratio": "9x16",
    "track_a_enabled": true,
    "track_b_enabled": true,
    "overlay_backend": "rk",
    "framing_tier": "light-director",
    "jump_cut_zoom": true,
    "single_pass_encode": true,
    "audio_only_remux_used": false,
    "hw_encoder": "h264_videotoolbox",
    "color_space": "bt709",
    "faststart": true
  },
  "outputs": {
    "final_video": {
      "rel_path": "final.mp4",
      "sha256": "99887766554433221100ffeeddccbbaa99887766554433221100ffeeddccbbaa",
      "duration_ms": 284600,
      "width": 1080,
      "height": 1920,
      "fps": 30.0,
      "bitrate_kbps": 6420,
      "file_size_bytes": 228410240,
      "codec": "h264",
      "color_space": "bt709",
      "measured_lufs": -15.9,
      "measured_true_peak_dbtp": -3.1
    },
    "subtitles": {
      "ass_rel_path": "work/styled.ass",
      "srt_rel_path": "../exports/edited.srt"
    },
    "backdrop_png": {
      "rel_path": "work/backdrop.png",
      "sha256": "6677889900aabbccddeeff11223344556677889900aabbccddeeff1122334455",
      "palette_used": { "primary": "#D4AF37", "bg_dark": "#0D1321" }
    },
    "covers": [
      {
        "aspect": "3x4",
        "rel_path": "covers/cover_3x4.png",
        "sha256": "77889900aabbccddeeff11223344556677889900aabbccddeeff112233445566",
        "width": 1200,
        "height": 1600,
        "source_frame_ms": 104650,
        "cutout_used": true,
        "title_text": "Agent 为什么卡在 Demo 阶段"
      },
      {
        "aspect": "4x3",
        "rel_path": "covers/cover_4x3.png",
        "sha256": "889900aabbccddeeff11223344556677889900aabbccddeeff11223344556677",
        "width": 1600,
        "height": 1200,
        "source_frame_ms": 104650,
        "cutout_used": true,
        "title_text": "Agent 为什么卡在 Demo 阶段"
      },
      {
        "aspect": "16x9",
        "rel_path": "covers/cover_16x9.png",
        "sha256": "9900aabbccddeeff11223344556677889900aabbccddeeff1122334455667788",
        "width": 1920,
        "height": 1080,
        "source_frame_ms": 104650,
        "cutout_used": true,
        "title_text": "Agent 为什么卡在 Demo 阶段"
      }
    ],
    "review_board": {
      "html_rel_path": "index.html",
      "sha256": "aabbccddeeff11223344556677889900aabbccddeeff11223344556677889900",
      "preview_video_rel_path": "work/preview_540p.mp4",
      "keyframe_thumbs": ["work/stills/ov_lt_01.png", "work/stills/ov_slam_01.png"],
      "clip_count": 1
    },
    "nle_exports": [
      {
        "format": "otio",
        "rel_path": "nle/project.otio",
        "sha256": "bbccddeeff11223344556677889900aabbccddeeff11223344556677889900aa",
        "track_counts": { "video": 1, "broll": 1, "overlay": 1, "subtitle": 1, "sfx": 1, "bgm": 1 },
        "marker_count": 2
      },
      {
        "format": "jianying_draft",
        "rel_path": "nle/jianying_draft",
        "sha256": "ccddeeff11223344556677889900aabbccddeeff11223344556677889900aabb",
        "track_counts": { "video": 1, "broll": 1, "overlay": 1, "subtitle": 1, "sfx": 1, "bgm": 1 },
        "marker_count": 2
      }
    ]
  },
  "execution": {
    "stage_timings_ms": {
      "visual_ass": 1420,
      "camera_plan": 16800,
      "broll_prep": 0,
      "overlay_alpha": 19400,
      "sfx_plan": 380,
      "final_composite": 27600,
      "covers": 3100,
      "nle_export": 920,
      "review_board": 1850,
      "total": 71470
    },
    "cache_hits": ["broll_prep", "overlay_alpha:win_01"],
    "cache_misses": ["visual_ass", "camera_plan", "overlay_alpha:win_02", "sfx_plan", "final_composite", "covers", "nle_export", "review_board"]
  },
  "qc": {
    "machine_qc": {
      "status": "pass",
      "checked_at": "2026-11-29T22:26:10+08:00",
      "decode_ok": true,
      "audio_lufs_ok": true,
      "true_peak_ok": true,
      "color_bt709_ok": true,
      "overlay_stills_checked": 2,
      "overlay_stills_passed": 2,
      "warnings": []
    },
    "semantic_review": {
      "status": "pass",
      "checked_at": "2026-11-29T22:11:02+08:00",
      "issues_found": 0,
      "inherited_from_handoff": true
    },
    "copy_confirmation": {
      "status": "confirmed",
      "copy_sheet_rel_path": "copy_sheet.md",
      "copy_sheet_sha256": "11223344556677889900aabbccddeeff11223344556677889900aabbccddeeff",
      "visibility_firewall_pass": true,
      "cold_reader_pass": true,
      "confirmed_at": "2026-11-29T22:19:30+08:00"
    },
    "human_review": {
      "status": "pending",
      "board_html_rel_path": "index.html",
      "reviewed_at": null,
      "reviewer": null,
      "decision_json_rel_path": null,
      "notes": ""
    }
  }
}
```

---

## 4. SHA-256 增量缓存与失效 DAG

### 4.1 确定性内容哈希规则（Canonical Hashing）

1. **大文件流式指纹**：复用 `cutpoint_lab.asr_cache.sha256_file`（1MB 分块，恒定内存）。
2. **契约 JSON 规范化哈希（`canonical_json_sha256`）**：
   - 剔除易变元数据字段：`created_at`, `updated_at`, `checked_at`, `confirmed_at`, `reviewed_at`, `cached`, `stage_timings_ms`, `abs_path`。
   - 对子集切片哈希（例如 `brand_visual_sha256` 仅取 `palette + typography + safe_zones + subtitle_style + watermark`，而不取 `audio_defaults` 或 `camera`！），**从根上切断“改 BGM 音量导致重画底图/封面”的伪失效**。
   - 按 `json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")` 求 SHA-256。
3. **代码版本绑定**：每个节点键包含 `stage_algo_version`（或对应 `plugin_version`），插件升级后自动平滑失效对应节点，绝不复用到旧版 Bug 产物。

### 4.2 完整 12 节点依赖 DAG

```mermaid
flowchart TD
    N0["N0: raw_media<br/>H(raw_file)"] --> N1["N1: prep<br/>HDR/提亮/死区/对齐"]
    N1 --> N2["N2: asr (全局分命名空间缓存)<br/>transcript.json + vad.json"]
    N1 --> N3["N3: edit_export<br/>edited.mp4 + edited.srt + handoff.json"]
    N2 --> N3

    N3 --> N4["N4: copy_sheet<br/>copy_sheet.md (Gate 2)"]
    N3 --> N5["N5: visual_ass<br/>backdrop.png + styled.ass"]
    N4 --> N5
    N3 --> N6["N6: camera_plan<br/>camera_plan.json"]
    N3 --> N7["N7: broll_assets (按槽位缓存)<br/>fetched/*.mp4"]
    N3 --> N8["N8: overlay_alpha (按稀疏窗缓存)<br/>overlays/win_XX.mov"]
    N4 --> N8
    N7 -.->|"graphic 槽位"| N8
    N3 --> N9["N9: sfx_plan<br/>sfx_plan.json"]
    N7 -.->|"broll 音效提示"| N9
    N8 -.->|"动效音效提示"| N9

    N3 --> N10["N10: final_composite<br/>单遍 FFmpeg → final.mp4<br/>(仅音频变走 -c:v copy 2秒快路径!)"]
    N5 --> N10
    N6 --> N10
    N7 --> N10
    N8 --> N10
    N9 --> N10

    N3 --> N11A["N11a: covers<br/>3:4 + 4:3 + 16:9 封面<br/>(完全独立于 final.mp4!)"]
    N4 --> N11A

    N3 --> N11B["N11b: nle_export<br/>OTIO / FCPXML / 剪映草稿"]
    N5 --> N11B
    N7 --> N11B
    N8 --> N11B
    N9 --> N11B

    N10 --> N12["N12: review_board<br/>index.html + polish_manifest.json"]
    N11A --> N12
    N11B --> N12
```

### 4.3 节点精确输入键与失效范围矩阵

| 节点 ID | 缓存键精确输入集合 | 产物文件 | 缓存位置 |
|---|---|---|---|
| **N1 `prep`** | `H(raw_sha256, prep_flags_canonical, ffmpeg_ver)` | `prepped.mp4`, `prep_manifest.json` | 项目目录（无变换时直接短路指向原片） |
| **N2 `asr`** | `H(active_media_sha256, asr_mode, engine, model, vocab_sha256, diarize)` | `transcript.json`, `vad.json` | 全局 `~/.talkcut/cache/transcripts/<cache_namespace>/<key>/` |
| **N3 `edit_export`** | `H(active_media_sha256, transcript_sha256, edl_sha256, audio_export_cfg, speed)` | `edited.mp4`, `edited.srt`, `handoff.json` | `cuts/<cut>/` |
| **N4 `copy_sheet`** | `H(handoff.theme+chapters+quotes, brand.copy_policy)` | `copy_sheet.md` | `polish/`（若人工手改过则锁定不自动覆盖，仅计算文件哈希） |
| **N5 `visual_ass`** | `H(edited_sha256, handoff.chapters+segments, copy_sheet_sha256, brand.visual_slice, aspect, plugin_ver)` | `work/backdrop.png`, `work/styled.ass` | `polish/work/` |
| **N6 `camera_plan`** | `H(edited_sha256, handoff.speakers+cuts, brand.camera_slice, framing_tier, plugin_ver)` | `camera_plan.json` | `polish/` |
| **N7 `broll_assets`** | **逐槽位键**：`H(slot.resolved_spec_canonical, slot.timing, slot.placement)` | `broll/fetched/<slot_id>.*` | `broll/fetched/` + 同步沉淀 `~/.talkcut/broll-library/` |
| **N8 `overlay_alpha`** | **逐窗口键**：`H(window.events_canonical, canvas, theme_tokens, resolved_backend, plugin_ver)` | `work/overlays/<window_id>.mov` | `polish/work/overlays/` |
| **N9 `sfx_plan`** | `H(handoff.cuts, overlay.sfx_hints, broll.sfx_hints, brand.audio_slice, bgm_sha256, plugin_ver)` | `sfx_plan.json` | `polish/` |
| **N10 `final_composite`** | 视频轨键 `V_KEY = H(edited_sha256, N5_key, N6_key, N7_keys, N8_keys, encode_cfg)`<br>音频轨键 `A_KEY = H(edited_sha256, N9_key)` | `final.mp4` | `polish/final.mp4` |
| **N11a `covers`** | `H(edited_sha256, copy_sheet.cover_slice, brand.visual_slice, cutout_mode, plugin_ver)` | `covers/cover_{3x4,4x3,16x9}.png` | `polish/covers/` |
| **N11b `nle_export`** | `H(handoff_sha256, N5.ass_sha256, N7_keys, N8_keys, N9_key, nle_formats, plugin_ver)` | `nle/*` | `polish/nle/` |
| **N12 `review_board`** | `H(N10_sha256, N11a_sha256s, N11b_sha256s, qc_states_canonical)` | `index.html`, `polish_manifest.json` | `polish/` |

#### 10 种高频返工场景的精确重跑矩阵（实证绝不重跑上游 ASR / 精剪）

| 用户改动动作 | 仅重跑节点 | 完整跳过（零耗时） | 5 分钟 1080p 预估耗时 |
|---|---|---|---|
| **1. 只改封面标题 / 换封面挑帧 / 开关人像抠图** | `N11a` → `N12` | `N1`~`N10`, `N11b` | **~2–4 秒** |
| **2. 只换 BGM / 调 BGM 音量 / 增删 1 个音效** | `N9` → `N10(音频快路径 -c:v copy)` → `N12` | `N1`~`N8`, `N11a` | **~3–5 秒**（不重编码视频！） |
| **3. 只改第 3 个动效大字的文案或颜色** | `N8(仅 win_03)` → `N10` → `N12` | `N1`~`N7`, `N8(其余窗)`, `N9`, `N11a` | **~20–30 秒** |
| **4. 切换导播档位（`center` ↔ `light-director` ↔ `heavy-director`）** | `N6` → `N10` → `N12` | `N1`~`N5`, `N7`~`N9`, `N11a` | **~25–45 秒** |
| **5. 替换 1 个空镜槽位素材（`br_02`）** | `N7(仅 br_02)` → `N9` → `N10` → `N12` | `N1`~`N6`, `N7(其余槽)`, `N8`, `N11a` | **~20–30 秒** |
| **6. 在 `copy_sheet.md` 改 1 个章节标题或高亮关键词** | `N5` → `N10` → `N12`（若改封面标题加 `N11a`） | `N1`~`N3`, `N6`~`N9` | **~25 秒** |
| **7. 切动效后端（`rk` → `hyperframes`）** | `N8` → `N10` → `N12` | `N1`~`N7`, `N9`, `N11a` | 按动效窗总长 |
| **8. 补导一份剪映草稿 / FCPXML** | `N11b` → `N12` | `N1`~`N10`, `N11a` | **~1 秒** |
| **9. 调整精剪选段 `edl.json` 或倍速 `speed`** | `N3` → 下游按需 | **`N1`, `N2` (ASR 缓存 100% 命中!)** | 永不重跑 ASR |
| **10. 本地免费粗转切云端高精复转** | `N2(新 namespace)` → `N3` | **旧本地缓存保留不覆盖** | 随时双向切换 |

### 4.4 `cache_state.json` 账本与垃圾回收

- 每次 `pe polish` 运行原子写入 `polish/cache_state.json`，记录每个节点最近一次的 `{ input_key, output_sha256, outputs[], updated_at, plugin_version }`。判定命中必须同时满足：**`input_key` 相等** 且 **所有 `outputs[]` 文件存在且磁盘文件 SHA-256 与记录一致**（防止人工误删或破坏产物后发生“假命中”）。
- 清理命令：`pe cache status`（分模块统计磁盘占用）与 `pe cache gc --older-than 30d`（仅清理过期虚拟环境、旧预览帧与未引用中间文件；**默认永不自动删除** `~/.talkcut/broll-library/` 私房空镜库与 `~/.talkcut/brands/`）。

---

## 5. 插件子进程调用协议（`plugin_runner.py` 规范）

Layer 1（`src/cutpoint_lab/plugins/runner.py`）与 Layer 2（`plugins/<name>/`）之间**只允许通过本子进程协议通信**。

### 5.1 插件清单（`plugins/<name>/plugin.toml`）

每个插件目录必须包含声明式 `plugin.toml`（Python 3.11+ 标准库 `tomllib` 直接解析，零第三方依赖）：

```toml
[plugin]
name = "broll_engine"
version = "1.0.0"
runtime = "uv_python"             # "uv_python" | "swift_binary" | "node_bridge"
entry = "worker.py"
python = ">=3.11,<3.13"
platforms = ["darwin-arm64", "darwin-x86_64", "linux-x86_64"]
timeout_default_s = 600

[capabilities]
actions = ["lib_scan", "lib_search", "stock_search", "stock_fetch", "vlm_review", "proof_capture"]

[secrets]
# 硬安全边界：runner 仅按此白名单从进程环境/.env/api-vault 提取并注入子进程，严禁全量传入 vault
optional = ["DASHSCOPE_API_KEY", "PEXELS_API_KEY", "PIXABAY_API_KEY", "COVERR_API_KEY", "UNSPLASH_ACCESS_KEY"]

[mirrors]
needs = ["pypi", "playwright", "huggingface"]
```

### 5.2 统一命令行调用格式与通道分离

`PluginRunner.run()` 按 `runtime` 构造命令：
- **`uv_python`（主力，9 个插件中 8 个）**：
  ```bash
  uv run \
    --project "<RUNTIME_ROOT>/plugins/<name>" \
    --frozen \
    --no-dev \
    python "<RUNTIME_ROOT>/plugins/<name>/worker.py" \
    --action "<action>" \
    --in "<tmp_dir>/request.json" \
    --out "<tmp_dir>/result.json" \
    --workdir "<work_dir>" \
    --log-level "<info|debug>"
  ```
  - 关键隔离环境变量：`UV_PROJECT_ENVIRONMENT="$HOME/.talkcut/cache/venvs/<name>-<uv_lock_sha8>"`、`UV_CACHE_DIR="$HOME/.talkcut/cache/uv"`。
  - **为什么强制把 venv 放 `~/.talkcut/cache/venvs/`**：① 保持 `plugins/<name>/` 与 SkillHub 安装目录 100% 只读干净；② 升级插件导致 `uv.lock` 变化时自动生成新哈希 venv，零冲突、可并发、可回滚。
- **`swift_binary`（`vision_cutout`）**：`worker.py` 用系统 Python 3.11+ 检查 `~/.talkcut/cache/bin/portrait_cutout-<swift_sha8>`，不存在则调 `swiftc -O portrait_cutout.swift -o ...` 一次编译缓存后执行，后续耗时 < 0.8s。
- **`node_bridge`（`overlay_bridge` 内按需调 `rk` / `HyperFrames`）**：Python `worker.py` 统一接管协议，内部拉起 `rk overlay` 或 `node hyperframes_render.mjs`，对外完全透明。

#### 三通道严格分离规则

| 通道 | 唯一用途 | 防污染机制 |
|---|---|---|
| **`--in <request.json>`** | 请求载荷（支持大字幕/长数组，不受 OS `ARG_MAX` 限制） | 统一信封：`{ schema_version: "talkcut.plugin_req/v1", action, request_id, workdir, params: {...} }` |
| **`--out <result.json>`** | **唯一结构化返回值通道**，原子写入（`.tmp` → `os.replace`） | 即使第三方 C++/MLX/ONNX/FFmpeg 库往 stdout 乱打日志，也**绝不会破坏 JSON 解析** |
| **`stdout`** | 仅用于可选的**实时进度 NDJSON 事件**（每行 `{"event":"progress","pct":45,"stage":"align","msg":"对齐词时间戳"}`） | runner 逐行 `json.loads` 且检查 `event == "progress"`；任何杂乱非 JSON 行自动降级进 debug 日志 |
| **`stderr`** | 人类与排错诊断日志 | runner 实时转储到 `<workdir>/logs/plugin-<name>-<req_id>.log`，非 0 退出时截取最后 20 行附入错误摘要（**强制执行密钥脱敏正则**） |

#### `--out result.json` 标准信封

```json
{
  "schema_version": "talkcut.plugin_res/v1",
  "ok": true,
  "plugin": "asr_local",
  "plugin_version": "1.0.0",
  "action": "transcribe",
  "exit_code": 0,
  "duration_ms": 14820,
  "data": {},
  "warnings": [],
  "metrics": { "rtf": 0.024, "peak_rss_mb": 1180 },
  "error": null
}
```
失败时（优雅退出）：`"ok": false, "data": null, "error": { "code": "MODEL_DOWNLOAD_FAILED", "message": "...", "retryable": true, "hint": "可尝试设置 TALKCUT_MODEL_SOURCE=modelscope" }`。

### 5.3 标准化退出码表（驱动自动降级与重试）

| 退出码 | 语义分类 | `PluginRunner` 行为 | 典型触发场景 |
|---|---|---|---|
| `0` | 成功 | 读取并校验 `result.json`（`ok: true`） | 正常完成 |
| `2` | 请求参数 / Schema 非法 | 立即失败，**绝不重试** | 必填字段缺失、时间戳倒挂 |
| `10` | 平台 / 系统前置不支持 | **触发引擎自动回退**（不重试同引擎） | Intel Mac 调 `mlx-qwen3` → 回退 `sherpa-paraformer`；无 `swiftc` → 封面回退实拍图 |
| `11` | 缺少可选外部 API Key | **触发离线降级**并记录 warning | 无 `PEXELS_API_KEY` → 跳过 Pexels 走本地库；无 `DASHSCOPE_API_KEY` → `asr_mode=auto` 切本地 |
| `12` | 网络 / 镜像 / 限流错误 | 指数退避重试最多 2 次或切换备选镜像 | PyPI/HF 超时、Pexels 429 限流 |
| `13` | 模型下载或 SHA-256 校验失败 | 清理残损缓存文件并尝试切换 ModelScope/HF-Mirror | 模型拉取中断 |
| `20` | 媒体处理或运行时异常 | 读取 `result.json.error` + stderr 尾部并上报 | 损坏视频帧、Playwright 目标站 404 |
| `124` | 超时强杀 | runner 向子进程组发 `SIGTERM`，宽限 5s 后发 `SIGKILL` | 渲染卡死、大模型死循环 |
| `130` | 用户中断 (`SIGINT`) | 清理临时文件后原样向上传播退出 | Ctrl+C |

### 5.4 国内镜像自动配置规范（`src/cutpoint_lab/plugins/mirrors.py`）

- 开关变量：`TALKCUT_MIRROR=auto|cn|direct`（默认 `auto`：当系统时区为 `Asia/Shanghai` / `CST` 或 `LANG` 含 `zh_CN` 时自动启用 `cn`；**若用户已显式设置任意目标环境变量，绝不覆盖**）。
- `cn` 模式按 `plugin.toml` 的 `[mirrors].needs` 注入对应环境变量：

| 用途 | 环境变量 | 国内默认镜像 | 备选回退 |
|---|---|---|---|
| `uv` PyPI 包 | `UV_INDEX_URL` | `https://pypi.tuna.tsinghua.edu.cn/simple` | `https://mirrors.aliyun.com/pypi/simple/` |
| `uv` 托管 Python | `UV_PYTHON_INSTALL_MIRROR` | `https://gh-proxy.com/https://github.com/astral-sh/python-build-standalone/releases/download` | 直连官方 |
| HuggingFace 模型 | `HF_ENDPOINT` | `https://hf-mirror.com` | `https://huggingface.co` |
| 模型源优先级 | `TALKCUT_MODEL_SOURCE` | `modelscope`（Qwen3 / Paraformer 优先国内直下） | `hf-mirror` |
| 模型缓存目录 | `HF_HOME` / `MODELSCOPE_CACHE` | `~/.talkcut/cache/models/hf` / `.../modelscope` | 可由 `TALKCUT_CACHE_DIR` 覆盖 |
| Playwright 浏览器 | `PLAYWRIGHT_DOWNLOAD_HOST` | `https://npmmirror.com/mirrors/playwright/` | 官方 CDN |
| Node / npm (`overlay_bridge`) | `npm_config_registry` | `https://registry.npmmirror.com` | `https://registry.npmjs.org` |

### 5.5 `PluginRunner` 核心 Python 接口签名（供全套 Layer 1 模块调用）

```python
@dataclass(frozen=True)
class PluginResult:
    ok: bool
    plugin: str
    plugin_version: str
    action: str
    exit_code: int
    duration_ms: int
    data: dict[str, Any]
    warnings: list[str]
    metrics: dict[str, Any]
    error: dict[str, Any] | None = None
    log_path: Path | None = None

class PluginRunner:
    def __init__(
        self,
        runtime_root: Path,
        *,
        cache_root: Path = Path.home() / ".talkcut" / "cache",
        env_store: EnvStore | None = None,
        mirror_mode: Literal["auto", "cn", "direct"] = "auto",
    ) -> None: ...

    def run(
        self,
        plugin_name: str,
        action: str,
        params: dict[str, Any],
        *,
        workdir: Path,
        timeout_s: int | None = None,
        on_progress: Callable[[int, str, str], None] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> PluginResult: ...

    def probe_status(self, plugin_name: str) -> dict[str, Any]: ...
    def prewarm(self, plugin_name: str) -> PluginResult: ...
```

---

## 6. 团队成员零门槛安装与升级指南

### 6.1 不同成员机器档位与能力矩阵（100% 覆盖无 API Key 与 Intel Mac）

| 成员硬件 / 凭据配置 | 基础前置 | ASR 转写 | 剪辑与精修 | 包装 / 导播 / 封面 | 空镜 `video-broll` |
|---|---|---|---|---|---|
| **Apple Silicon (M1–M4) + 百炼 Key**（主力推荐） | `brew install ffmpeg uv` | 云端 `qwen-audio-3.1` 默认，可切本地 `mlx-qwen3` | 完整（Studio + 语义反审 + 声学导出） | Track A + B（`rk`/`HyperFrames`）、三档导播、Vision 抠图三画幅封面、OTIO/剪映 | 全四源（本地库 + Stock + Playwright + 图解） |
| **Apple Silicon 无任何 API Key（100% 离线零成本）** | `brew install ffmpeg uv` | **自动 `--asr-mode local`**（`mlx-qwen3-asr` + CAM++，零 PyTorch） | **100% 可用**（由当前 AI Agent 读稿挑段 + Studio 审片 + 导出） | **100% 可用**（内置 CC0 音效 + Vision 抠图封面 + ASS/动效） | **优雅降级**：本地私房库（`--local-vlm`）+ Playwright 取证 + 图解卡片 |
| **Intel Mac (`x86_64`)** | `brew install ffmpeg uv` | 云端默认；无 Key 自动回退 `sherpa-onnx` Paraformer + CAM++（CPU ~230MB 秒下） | 100% 可用 | Track A + Tier 0/1 纯 FFmpeg 导播（20s 出片）+ 实拍/可选抠图封面 | 同上 |

### 6.2 从零配置一台新 Mac（两种官方路径）

#### 路径 A：超脑小团队成员零 Git 安装（通过 `supermind-skillhub`，推荐）
1. **安装 2 个基础命令行依赖**（唯一手工命令）：
   ```bash
   brew install ffmpeg uv
   ```
2. **在任意 AI 客户端安装 3 个自研 Skill**（Antigravity / WorkBuddy / Claude Code / Codex 均支持）：
   直接对 AI 说「从超脑技能库安装 `talkcut`、`video-polish`、`video-broll`」，或运行：
   ```bash
   bash ~/.agents/skills/supermind-skillhub/scripts/skillhub.sh install talkcut
   bash ~/.agents/skills/supermind-skillhub/scripts/skillhub.sh install video-polish
   bash ~/.agents/skills/supermind-skillhub/scripts/skillhub.sh install video-broll
   ```
3. **运行一次自检与品牌初始化**（自动配置国内镜像、解除无 Key 拦阻、初始化 `~/.talkcut/brands/`）：
   ```bash
   bash ~/.agents/skills/talkcut/scripts/pe.sh doctor --init
   ```
   - 有百炼 Key：写入 `~/.claude/api-vault.env`（`chmod 600`）或导出 `DASHSCOPE_API_KEY` 即走云端。
   - 无任何 Key：`pe doctor --init` 自动提示并在确认后将 `~/.talkcut/config.json` 的 `asr.mode` 设为 `local`，**零费用立刻开工**。

#### 路径 B：维护者 / 开发者 Git 单仓安装（Michael 与研发同学）
```bash
# 1. 基础环境
brew install ffmpeg uv

# 2. 克隆单仓并全局注册可编辑 pe 命令
git clone <团队仓库地址> AI视频剪辑工具 && cd AI视频剪辑工具
uv tool install -e .

# 3. 一键把 3 个薄壳 Skill 同步到本机全部 AI 客户端，并写 ~/.talkcut/runtime.json 指向本仓
python3 scripts/sync_skills.py --mode dev

# 4. 全维度自检（可选 --prewarm 预装常用插件环境）
pe doctor --full
```

### 6.3 `pe doctor` 全维度自检规范

执行 `pe doctor [--json] [--init] [--prewarm visual_ass,asr_local]` 按以下 7 维逐项检查（**绝不打印任何凭证明文**）：

| 检查维度 | 检查项与合格标准 | 失败/缺省处理 |
|---|---|---|
| **1. Core 基础层** | `python >= 3.11`、`ffmpeg` 在 PATH 且具备 `libass` / `ebur128` 滤镜、`ffprobe`、`uv >= 0.5` | 缺 `ffmpeg`/`uv` 判 `BLOCKER`（exit 1），给出精确 `brew install` 命令 |
| **2. 硬件与编码器** | `darwin-arm64` / `x86_64`、`h264_videotoolbox` 可用性、可用内存与磁盘空间（提示 ≥ 5GB） | 无硬编自动降级 `libx264`（`WARN`） |
| **3. 运行时定位** | 解析 `RUNTIME_ROOT` 来源（`TALKCUT_HOME` / `runtime.json` / 兄弟 `talkcut/assets`）及 3 个 Skill 版本锁步检查 | 版本漂移时提示运行 `skillhub.sh update` 或 `sync_skills.py` |
| **4. 凭据与双模就绪** | 仅检测存在性与来源（`process_env` / `.env` / `api_vault` / `missing`）：`DASHSCOPE_API_KEY`、`PEXELS_API_KEY`、`PIXABAY_API_KEY`、`FREESOUND_API_KEY` | 无 `DASHSCOPE_API_KEY` **绝不判错**，标明 `offline_local_asr: ready` |
| **5. 国内镜像探活** | 展示生效的 `UV_INDEX_URL`、`HF_ENDPOINT`、`TALKCUT_MODEL_SOURCE`、`PLAYWRIGHT_DOWNLOAD_HOST` | 不通时自动提示切 `TALKCUT_MIRROR=cn` 或 `direct` |
| **6. 9 个插件状态** | 逐一检查 `plugins/*/plugin.toml`：`ready`（venv/二进制就绪）/ `lazy`（首次按需自动拉起）/ `unsupported_platform` | 明确展示每个插件预计首次下载体积 |
| **7. 品牌与可选工具链** | `~/.talkcut/brands/default.json` Schema + 密钥防火墙校验；可选检测 `swiftc`（抠图）、`node` / `rk` / `hyperframes`（Track B） | 缺失仅标 `OPTIONAL`，自动说明对应优雅降级路径 |

### 6.4 团队共享、版本发布与无缝升级流程

1. **团队品牌预设与私房空镜库共享**：
   - 品牌规范存单仓 `assets/brands/*.json`，成员执行 `pe brand sync` 一键拉取最新团队品牌（如 `superbrain-org.json`），保留个人 `records` 与项目 `brand_override.json` 不被覆盖。
   - 团队共享空镜库挂载：在 `~/.talkcut/config.json` 添加 `team_broll_mounts: ["/Volumes/SuperBrain-NAS/broll-library"]`，`pe broll-lib search` 自动联合检索个人库与只读团队共享库。
2. **发布与版本锁步流程（维护者执行）**：
   ```bash
   # 1. 升级单一版本号（src/cutpoint_lab/version.py 与 3 个 skills/*/SKILL.md 同步更新）
   python3 scripts/run_tests.py                          # Layer 1 零重依赖 + AST 隔离门禁全绿
   python3 scripts/sync_skills.py --mode bundle --check  # 跑 5 项安全/行数/密钥门禁并打干净包
   python3 scripts/sync_skills.py --publish              # 经 supermind-skillhub 原子发布 3 个 Skill
   ```
3. **团队成员一键升级**：
   - SkillHub 用户：`bash ~/.agents/skills/supermind-skillhub/scripts/skillhub.sh update talkcut video-polish video-broll`
   - Git 用户：`git pull && python3 scripts/sync_skills.py --mode dev`
   - **升级零破坏保证**：① 若某插件 `uv.lock` 未变，直接秒复既有 `~/.talkcut/cache/venvs/<name>-<sha8>/`；② 若 `uv.lock` 升级，下次调用该插件时按新哈希隔离重建，不影响其余 8 个插件与历史项目 `handoff.json` / 字幕缓存。
