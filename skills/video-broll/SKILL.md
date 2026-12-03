---
name: video-broll
description: "口播与课程视频的空镜编排与本地私房库管理台。基于已定稿 handoff.json 或 MP4+SRT，按本地 FTS5 私房库 → 免版权 API+VLM → Playwright 网页例证 → 图解卡四源分流，锁触发词时间戳绝不抢拍，经 Contact Sheet 锁定输出 broll_plan.json。NOT：剪口播/去口癖/转写或压缩原片（用 talkcut）；加视觉模板/动效/BGM/封面/看板或渲染（用 video-polish）。"
version: "3.1.0"
platform: universal
category: media
author: superbrain
tags: "空镜,B-roll,素材库,Playwright取证,VLM选片"
metadata:
  display_name: "Video-Broll 空镜与例证编排台"
  description_zh: "本地 SQLite FTS5 私房库 + 免版权多源 API + qwen3.7-flash 降级 VLM + Playwright 网页取证 + Contact Sheet 闸门。"
  why_install: "让空镜不抢拍、不跑题、无水印，9:16 横屏空镜精准锁底 y=0.600 托举字幕，且选定素材自动沉淀进私房库。"
  features:
    - "本地私房空镜库增量扫描（SHA-256 去重 + 3 帧拼图 + qwen3.7-flash 3 级降级云端/离线 VLM 打标）"
    - "四源智能分流：本地私房库 / 在线免版权图库 / Playwright 网页例证 / 抽象概念图解卡片"
    - "词级时间戳硬锁防抢拍（start_ms >= trigger_word.start_ms）与 9:16 横屏空镜 letterbox_blur 锁底 y=0.600"
    - "渲染前离线 Contact Sheet 选片确认闸门，支持无外网 Key 纯本地离线降级运行"
  cautions:
    - "在线素材检索需要配置 Pexels / Pixabay 等免费 Key（缺 Key 时自动降级至本地库 + Playwright + 图解）"
    - "若上游执行了 trim-fillers 收缩时间轴，必须基于新 handoff.json 重新规划/重对齐空镜防抢拍"
---

# video-broll — 空镜检索、私房素材库与真实网页例证台

> 素材编导态五条铁律：**本地私房库优先 → 抽象概念出图解绝不硬凑违和空镜 → `start_ms >= trigger_word.start_ms` 绝不抢拍（`trim-fillers` 收缩时间轴后必重对齐）→ 先过 Contact Sheet 人工锁片再下高清原片 → 空镜强制静音且严守 CAPTCHA/登录墙合规底线**。

工具入口：`PE="bash <本skill目录>/scripts/pe.sh"`（路径含空格请直接用 `bash "<本skill目录>/scripts/pe.sh" <子命令>`，或全局 `pe`；底层通过 `plugins/broll_engine/` 独立 `uv` 沙箱执行，零污染 Layer 1 内核）。

## 0. 意图分流、交接指针与前置自检

- **无空镜直通（新会话极简规则）**：若本次没有额外实拍空镜素材，且用户未要求搜索在线空镜或网页例证，**直接跳过本技能进入 `video-polish`**，无需空跑 `pe broll plan`。
- **当前 Cut / Gate 状态与上下游交接**：上游承接 `talkcut` 定稿且完成 `trim-fillers` 后的 `handoff.json`（可在 `$PE studio <项目id> --open` 核对当前 Cut 与 Gate 状态）；本阶段负责 Gate B 选片锁定，完成后交接 `broll_plan.json`（`status: "locked"`, `assets_ready: true`）给 **`video-polish`**。
- **A. 管理本地/团队私房空镜库**（建库、增量入库、挂载 NAS、检索）→ 第 1 节。
- **B. 给视频规划并锁定空镜**（承接 `talkcut` 已完成 `trim-fillers` 后的 `<项目id>`，或任意外部 `video.mp4 + .srt`）→ 第 2–4 节。
- **C. 仅规划与执行 Playwright 网页/滚动/终端取证** → 第 5 节。

首次使用先跑 `$PE doctor --json` 与 `$PE broll-lib stats --json` 核查 `ffmpeg`、`uv`、本地库素材数与可选 API Key 状态。

## 1. 本地私房空镜库（个人 + 团队共享）

```bash
$PE broll-lib init                                               # 初始化 ~/.talkcut/broll-library/
$PE broll-lib scan ~/Movies/空镜素材 --vlm cloud --json          # SHA-256去重 → 3帧拼图 → qwen3.7-flash 云端打标
$PE broll-lib scan ~/Movies/私密素材 --vlm mlx --json            # Apple Silicon 零上传离线打标（可选 ollama|none）
$PE broll-lib mount /Volumes/TeamNAS/Broll --name team --readonly && $PE broll-lib sync
$PE broll-lib search "程序员 敲代码" --orientation portrait --json
```

- **云端 VLM 模型与 3 级降级链**：默认 **`qwen3.7-flash`**（强制 `enable_thinking=False` 防思考 token 拖慢与破坏 JSON），遇 HTTP `403/404` 自动按 **`qwen3.7-flash → qwen3.5-flash → qwen3-vl-plus`** 降级。

## 2. 规划空镜与四源智能分流（`pe broll plan`）

```bash
# 入口 1：承接 talkcut（优先传上游 export 返回的 handoff.json 路径，或显式传 --cut <cut> 避免错接 default）
$PE broll plan <handoff.json> --density auto --json
$PE broll plan <项目id> --cut ai-plan --density auto --json
# 入口 2：任意外部成片（SRT 自动线性插值 + 120ms 保守缓冲防抢拍）
$PE broll plan edited.mp4 --srt edited.srt --out ./work/broll_plan.json --json
```

- **硬时间、时间轴重对齐与 9:16 构图护栏**：
  - 绝不抢拍：所有槽位严格满足 `slot.start_ms >= trigger_word.start_ms`；若上游执行了 `trim-fillers` 导致时间轴收缩，**严禁复用旧 `broll_plan.json`**，必须按新词级时间戳重跑 `pe broll plan` 重新锚定。
  - **9:16 横屏空镜 `letterbox_blur` 锁底法则**：横屏空镜放入 9:16 竖屏时居中展示、上下以同源画面重度高斯模糊自填充，**视窗下沿精准锁死 `y = 0.600`**（上方让给常驻顶标与出处，下方模糊带托举 `y ≈ 0.67–0.71` 主字幕）。
  - 节奏守卫：开场 `3.5s` 与收尾 `4.0s` 保真人出镜，跨 `cuts_ms` 自动吸附防双闪。常规档单段 `2–6s`，相邻最短间隔 `sparse: 10s / balanced: 7s / dense: 4.5s`。
- **本地实拍素材丰富时用 `--density rich` 或 `--density auto`**。本地实拍总时长 `>= 60s` 或达到主片时长 `25%` 时优先选这两档，按主题或案例连续铺放，目标覆盖 `35%–55%`，上限 `55%`。`auto` 在在线本地库有至少 3 条同方向原生视频且合计 `>= 60s` 时选 `rich`，其余选 `balanced`。素材只够铺部分段落时，以实际匹配结果为准。
  - `rich` 相邻最短间隔 `1.8s`，本地持镜目标 `4.5–12s`，短素材或护栏裁切允许缩到 `4s`。连续空镜累计达到 `18–25s` 后留 `3s` 真人呼吸锚点，已有更长真人段落可直接作为锚点。
  - 同一条 `>= 14s` 的本地视频可在相关段落复用。规划器按素材 SHA 分配互不重叠的时间子窗，在候选和槽位记录 `trim_start_ms`，并在 `selected` 记录完整裁切区间。`video-polish` 现已原生按 `trim_start_ms` 裁切并合入空镜（NLE 导出亦同步读取该偏移），**不再需要人工预裁独立素材**。
  - `--sources local` 只用本地库，也接受旧写法 `--sources local_lib`。
- **四源分流原则**：
  1. 提及官网/GitHub/论文/工具/真实日志 → `proof`（Playwright 截屏/滚动/终端卡，**严禁伪造日志**）；
  2. 抽象概念/流程步骤/量化对比 → `graphic`（输出 `overlay_spec` 图解卡，**绝不硬搜蓝光大脑或假笑握手**）；
  3. 具象实景 → 先查 `local` 私房库（Top-1 `>= 72` 直接零外网命中）；
  4. 本地未高分命中 → 并发查 `stock`（英文视觉动作词 + 缩略图 `qwen3.7-flash` 四维复审，水印/抢镜正脸一票否决）。

## 3. Contact Sheet HITL 选片闸门（必经步骤，禁止跳过）

```bash
$PE broll review <项目id> --serve --open   # 本机交互选片页（试听原句、换 Top-3、改词重搜、锁定写回）
$PE broll review <项目id>                  # 或生成零外链离线单文件 broll_contact_sheet.html 发同事审阅
$PE broll lock <项目id> --from <plan.json> # 离线回传 JSON 后执行锁定（status=locked）
```

当前 Contact Sheet 网页的时长控件和确认上限为 `6s`。`rich` 长槽位由人工审片后，将选片决定保存到单独的计划 JSON，再用 `pe broll lock --from` 锁定，保留原规划时长与裁切区间。

严禁在未锁定时跳过选片直接下载高清原片；`pe broll fetch` 对 `status != "locked"` 默认返回退出码 `2` 拦截。

## 4. 高清下载、飞轮沉淀与交接 `video-polish`

```bash
$PE broll fetch <项目id> --json
```

- 仅下载已锁定槽位的 1080p 原片，执行最终 Playwright 取证，并将锁定在线素材沉淀至 `~/.talkcut/broll-library/media/flywheel/`。
- **合规底线**：遇到 HTTP `403/429`、登录墙或 CAPTCHA **立即中止抓取、绝不重试或绕过**，槽位标为 `blocked_by_gate`。
- 完成后交接 `broll_plan.json`（`status: "locked"`, `assets_ready: true`）给 **`video-polish`** 单遍无损合入。

## 5. 仅取证规划（`--sources proof`）与无 Key 优雅降级

```bash
$PE broll plan <项目id> --sources proof --json              # 仅规划 Playwright 网页/滚动/终端例证槽位
$PE broll review <项目id> --serve --open                    # Gate B 确认并锁定待取证槽位
$PE broll fetch <项目id> --json                             # 执行已锁定槽位的 Playwright 截图/录屏/终端卡取证
```

无 Stock Key 或无 DashScope Key 自动降级为「本地私房库（`--vlm mlx|ollama|none`）+ Playwright 实证 + `graphic` 图解卡」完整离线闭环。

## 6. 专题参考手册（按需读取）

- 私房空镜库增量扫描、SQLite FTS5、`qwen3.7-flash` 降级与 NAS 同步：[references/local-library.md](references/local-library.md)
- 免版权四源 API 合规限流、英文动作词转译、VLM 复审与飞轮沉淀：[references/stock-and-vlm.md](references/stock-and-vlm.md)
- Playwright 高 DPI 截图、CFR 30fps 滚动录屏、终端卡与 CAPTCHA 合规闸门：[references/proof-capture.md](references/proof-capture.md)
- `cover / overlay / split / letterbox_blur` 铺放几何与 Contact Sheet 契约：[references/placement-and-contact-sheet.md](references/placement-and-contact-sheet.md)
