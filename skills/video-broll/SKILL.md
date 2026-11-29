---
name: video-broll
description: "口播与课程视频的自动空镜检索、本地私房素材库管理、真实网页/代码例证取证与抽象图解编排台。读取 talkcut 产出的 handoff.json (v1) 或任意外部 MP4+SRT，按「本地私房库（SQLite FTS5 + 团队共享）→ 免版权图库 API（Pexels/Pixabay/Coverr/Unsplash）+ VLM 质检 → Playwright 真实网页/滚动录屏/终端取证 → 抽象概念图解卡片」四源分流，严格锁死触发词时间戳绝不抢拍，经离线 Contact Sheet 人工选片锁定后输出 broll_plan.json 供 video-polish 单遍无损合入。当用户要给视频配空镜、插 B-roll 画面、自动搜配图素材、截取网页/GitHub/文档/真实终端做例证，或扫描归档检索自己的本地空镜库时使用。关键词：配空镜、加空镜、B-roll、broll、插画面、搜视频素材、空镜库、私房素材库、网页取证、录屏例证、选片表、video-broll。NOT：剪辑口播内容/去口癖/转写字幕或压缩原片（用 talkcut）；加章节条/字幕特效/双人切特写/BGM音效/封面/离线看板或最终成片渲染导出（用 video-polish）。"
version: "2.0.0"
platform: universal
category: media
author: superbrain
tags: "空镜,B-roll,素材库,Playwright取证,VLM选片"
metadata:
  display_name: "Video-Broll 空镜与例证编排台"
  description_zh: "本地 SQLite FTS5 私房库 + 免版权多源 API + Playwright 网页取证 + Contact Sheet 静帧选片闸门。"
  why_install: "让空镜不抢拍、不跑题、无水印，且每次选定的在线素材自动沉淀进本地私房库越用越快。"
  features:
    - "本地私房空镜库增量扫描（SHA-256 去重 + 3 帧拼图 + 双模 VLM 打标 + SQLite FTS5 秒级检索）"
    - "四源智能分流：本地私房库 / 在线免版权图库 / Playwright 网页例证 / 抽象概念图解卡片"
    - "词级时间戳硬锁防抢拍（start_ms >= trigger_word.start_ms），3 种铺放模式自动避让正脸"
    - "渲染前离线 Contact Sheet 选片确认闸门，支持无外网 Key 纯本地离线降级运行"
  cautions:
    - "在线素材检索需要配置 Pexels / Pixabay 等免费 Key（缺 Key 时自动降级至本地库 + Playwright + 图解）"
    - "所有空镜均强制静音原声，且严禁绕过任何登录墙、反爬或 CAPTCHA 验证"
---

# video-broll — 空镜检索、私房素材库与真实网页例证台

> 素材编导态五条铁律：**本地私房库优先 → 抽象概念出图解绝不硬凑违和空镜 → `start_ms >= trigger_word.start_ms` 绝不抢拍 → 先过 Contact Sheet 人工锁片再下高清原片 → 空镜强制静音且严守 CAPTCHA/登录墙合规底线**。

工具入口：`PE="bash <talkcut_skill目录>/scripts/pe.sh"`（或全局 `pe`；底层通过 `plugins/broll_engine/` 独立 `uv` 沙箱执行，零污染 Layer 1 内核）。

## 0. 意图分流与前置自检

- **A. 管理本地/团队私房空镜库**（建库、增量入库、挂载 NAS、检索）→ 第 1 节。
- **B. 给视频规划并锁定空镜**（承接 `talkcut` `<项目id>`，或任意外部 `video.mp4 + .srt`）→ 第 2–4 节。
- **C. 单次 Playwright 网页/滚动/终端取证** → 第 5 节。

首次使用先跑 `$PE broll status --doctor --json` 核查 `ffmpeg`、`uv`、本地库素材数、Playwright 与可选 API Key 状态。

## 1. 本地私房空镜库（个人 + 团队共享）

```bash
$PE broll-lib init                                               # 初始化 ~/.talkcut/broll-library/
$PE broll-lib scan ~/Movies/空镜素材 --vlm cloud --json          # SHA-256去重 → 3帧拼图 → 云端Qwen-VL打标
$PE broll-lib scan ~/Movies/私密素材 --vlm mlx --json            # Apple Silicon 零上传离线打标（可选 ollama|none）
$PE broll-lib mount /Volumes/TeamNAS/Broll --name team --readonly && $PE broll-lib sync
$PE broll-lib search "程序员 敲代码" --orientation portrait --json
```

## 2. 规划空镜与四源智能分流（`pe broll plan`）

```bash
# 入口 1：承接 talkcut（推荐，具备精确词级时间戳与 cuts_ms 防闪烁）
$PE broll plan <项目id> --density balanced --json
# 入口 2：任意外部成片（SRT 自动线性插值 + 120ms 保守缓冲防抢拍）
$PE broll plan --video edited.mp4 --srt edited.srt --project-dir ./work --json
```

- **硬时间与节奏护栏（代码确定性校验）**：
  - 绝不抢拍：所有槽位严格满足 `slot.start_ms >= trigger_word.start_ms`；
  - 开场 `3.5s`（`talking_head`）与收尾 `4.0s` 保真人出镜；单段 `2.0s–6.0s`；相邻间隔 `>= 7.0s`（`sparse: 10s / balanced: 7s / dense: 4.5s`）；跨 `cuts_ms` 自动吸附或收缩防双闪。
- **四源分流原则**：
  1. 提及官网/GitHub/论文/工具/真实日志 → `proof`（Playwright 截屏/滚动/终端卡，**严禁伪造日志**）；
  2. 抽象概念/流程步骤/量化对比 → `graphic`（输出 `overlay_spec` 图解卡，**绝不硬搜蓝光大脑或假笑握手**）；
  3. 具象实景 → 先查 `local` 私房库（Top-1 `>= 72` 直接零外网命中）；
  4. 本地未高分命中 → 并发查 `stock`（英文视觉动作词 + 抽象黑名单拦截 + 缩略图 VLM 四维复审，水印/抢镜正脸一票否决）。

## 3. Contact Sheet HITL 选片闸门（必经步骤，禁止跳过）

```bash
$PE broll review <项目id> --serve --open   # 本机交互选片页（试听原句、换 Top-3、改词重搜、锁定写回）
$PE broll review <项目id>                  # 或生成零外链离线单文件 broll_contact_sheet.html 发同事审阅
$PE broll lock <项目id> --from <plan.json> # 离线回传 JSON 后执行锁定（status=locked）
```

严禁在未锁定时跳过选片直接下载高清原片；`pe broll fetch` 对 `status != "locked"` 默认返回退出码 `2` 拦截。

## 4. 高清下载、飞轮沉淀与交接 `video-polish`

```bash
$PE broll fetch <项目id> --json
```

- 仅下载已锁定槽位的 1080p 原片（排除 4K 与 <720p），执行最终 Playwright 取证，产出 `broll_graphic_overlays.json` 与 `sfx_cues`（冷却 `>= 10s`，按 `origin: "video-broll"` 幂等合入）。
- **飞轮闭环**：所有锁定下载的在线素材自动归档进 `~/.talkcut/broll-library/media/flywheel/` 并复用本次 VLM 标签入库，下次同类选题秒级零外网命中。
- **合规底线**：遇到 HTTP `403/429`、登录墙或 CAPTCHA（Turnstile / reCAPTCHA / hCaptcha / Verify you are human）**立即中止抓取、绝不重试或绕过**，槽位标为 `blocked_by_gate` 提示用户自行截图或改用图解卡。
- 完成后交接 `broll_plan.json`（`status: "locked"`, `assets_ready: true`）给 **`video-polish`** 单遍无损合入。

## 5. 单次取证快捷命令与无 Key 优雅降级

```bash
$PE broll capture url "https://github.com/..." --out proof.png --highlight-text "33.1ms"
$PE broll capture scroll "https://docs.example.com" --out scroll.mp4 --duration 4.0
$PE broll capture term ./real_output.txt --out term.png --title "test" --highlight-error ERROR
```

无 Stock Key 或无 DashScope Key 绝不阻塞：自动降级为「本地私房库（`--vlm mlx|ollama|none`）+ Playwright 实证 + `graphic` 图解卡」完整离线闭环。

## 6. 专题参考手册（按需读取）

- 私房空镜库增量扫描、SQLite FTS5 与 NAS 团队共享同步：[references/local-library.md](references/local-library.md)
- 免版权四源 API 合规限流、英文动作词转译、VLM 复审与飞轮沉淀：[references/stock-and-vlm.md](references/stock-and-vlm.md)
- Playwright 高 DPI 截图、CFR 30fps 滚动录屏、终端卡与 CAPTCHA 合规闸门：[references/proof-capture.md](references/proof-capture.md)
- `cover / overlay / split` 铺放几何、人脸安全盒避让与 Contact Sheet 契约：[references/placement-and-contact-sheet.md](references/placement-and-contact-sheet.md)
