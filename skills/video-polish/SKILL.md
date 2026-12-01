---
name: video-polish
description: "成片视觉包装、声明式风格模板（signature-interview-v1 等）、展示字幕精校、重点动效与胸口真毛玻璃人名条、双人横转竖导播切镜、分幕 BGM/震撼 SFX 终混、无字幕底片三画幅封面、可编辑 NLE 工程导出与零服务离线 HTML 四态验收看板。直接承接 talkcut 的 handoff.json (v1) 或任意外部 MP4+SRT 成片，单遍 FFmpeg 复杂滤镜直出节目级成品，内置 Gate 2 文案与 5 秒 BGM 混听闸门。当用户要给视频套旗舰/口播风格模板、加章节进度条、精校字幕、加金句青蓝闪入或金框盖章动效、加胸口毛玻璃人名条、双人访谈横转竖切特写、铺分幕 BGM 与转场音效、做 3:4/4:3/16:9 封面、导出剪映/达芬奇/FCP 工程或生成离线审片看板时使用。关键词：视频包装、风格模板、signature-interview、章节进度条、字幕精校、花字、动效、毛玻璃人名条、双人切镜、横转竖、加BGM、加音效、做封面、剪映草稿、达芬奇工程、FCPXML、审片看板、video-polish。NOT：删减口播句子/声道级去口癖/多机位同步切镜或原片转码压缩（用 talkcut）；搜索外部空镜素材、截网页/代码例证或维护本地空镜素材库（用 video-broll）；纯 AI 文生视频画面。"
version: "3.1.0"
platform: universal
category: media
author: superbrain
tags: "视频包装,风格模板,字幕精校,动效,毛玻璃名牌,导播切镜,音效,封面,剪映草稿"
metadata:
  display_name: "Video-Polish 视觉包装与导播验收台"
  description_zh: "声明式风格包驱动的一站式视觉导演台，含旗舰访谈模板、重点动效、分幕混音、三画幅封面与离线四态看板。"
  why_install: "把干净裸片按「场景 × 风格 × 品牌」一次单遍渲染成节目级成品，同时产出三画幅封面和可进剪映/达芬奇精修的工程。"
  features:
    - "内置 4 套声明式风格包（含旗舰 signature-interview-v1），零改代码热插拔 ~/.talkcut/style-packs/"
    - "2 套重点动效 emphasis_presets（liuqin-hook-burst / gold-seal-slam）+ 首镜自适应 S4 胸口真毛玻璃名牌"
    - "展示字幕精校层（--subtitle-polish）与 Gate 2 改字自动重算高亮 + 同页 5 秒带人声 BGM 混听"
    - "广播级 -14.0 LUFS / <= -1.0 dBTP 分幕 BGM + macro_swell + vad_exempt 震撼音效 + 1.0s 片尾气口"
    - "无字幕干净底片 --cover 三画幅封面、9:16 脚架锁画幅与显式 --camera-plan 共存、Gate 3 离线四态看板"
  cautions:
    - "Track B 透明动效与重导播/NLE 插件会在首次使用时由 uv 在隔离缓存环境按需懒加载"
    - "品牌配置存于 ~/.talkcut/brands/，严禁写入任何 API Key；审片弹窗验收请走 HTTP/1.1 + no-cache 或 pe studio"
---

# video-polish — 声明式风格导演、动效包装与交付验收台

> 导演态定位：接管已定稿底片（`talkcut` 的 `handoff.json` 或任意外部 `MP4 + SRT`），在不删改一字口播的前提下，以「场景 × 风格 × 品牌」单遍 FFmpeg 合成完成视觉包装、音频终混、无字幕底片三画幅封面、NLE 工程与离线看板交付。

## 五条硬护栏（不可违反）

1. **绝不篡改底片口播**：只做视觉/构图/展示字幕/声学包装；发现口播漏剪或声道口癖必须退回 `talkcut`。
2. **Gate 2 先锁文案与 BGM 再出片**：正式渲染前必须先出 `画面文字编订.md` 锁字（改字自动重算高亮）并确认 BGM（支持 Studio Gate 2 同页 5 秒带人声混听）；未确认禁止正式渲染。
3. **旗舰视觉底线**：严禁对正文常规字幕启用 `wordKaraoke` 逐词弹跳；首镜人物抬头必须使用自适应胸口真毛玻璃 S4 名牌，**严禁与顶部常驻标题混盒挂头顶**。
4. **渲染前必做预演/静帧目检**：启用 Track B 透明动效、新风格或新封面时，先跑 `--preview-window 12` 或抽帧目检，确认无压脸、无越界（9:16 硬锁 `x∈[0.05, 0.85], y∈[0.08, 0.78]`）。
5. **Gate 3 四态分离，绝不替人勾选**：`machine_qc` 通过绝不等于 `human_review` 通过；弹窗网页验收必须走 `HTTP/1.1` + `Cache-Control: no-cache` 服务或 `$PE studio`，防浏览器缓存旧成片。

## 0. 入口与风格包初始化

设 `PE="bash <talkcut_skill目录>/scripts/pe.sh"`（或全局 `pe`）。内置 4 套声明式风格包：`signature-interview-v1`（旗舰访谈）、`dense-knowledge-v2`（朝白高密口播）、`ceibs-cinema-restraint`（电影克制）、`supplier-talking-head-v1`（校准单人口播）；用户自建包放 `~/.talkcut/style-packs/` 即刻热加载。

```bash
$PE brand show --json
$PE polish init <handoff_or_mp4> --aspect 9:16 --style signature-interview-v1 --json
```

`pe polish init` 自动发现同目录 `camera_plan.json`、`broll_plan.json`（仅合入 `status=="locked"`）、`overlay_spec.json` 与 `sfx_plan.json`。

## 1. 标准 5 步交付工作流

### Step 1 · 构图选档与 9:16 脚架锁画幅
- 横转竖双人访谈可选 `center` / `light-director` / `heavy-director`，生成镜头表：`$PE polish camera <dir> --framing <tier> --json`。
- 物理多机位成片（`picture_locked: true`）默认锁死画幅禁用虚拟跳切推近；若确需横转竖裁切，显式传入 `--camera-plan <path>` 仍可与 9:16 脚架锁画幅安全共存。

### Step 2 · 风格包、重点动效与展示字幕精校
- **Track A（原生极速）**：Pillow 底图（`scrim_enabled` / `progress_bar_enabled` / `title_appear_section` 三开关解耦）+ ASS 动态金色章节进度条 + 展示字幕精校层（`--subtitle-polish` 仅优化断句与排版可读性，绝不丢实词）。
- **Track B（旗舰重点动效与 S4 名牌）**：由风格包声明式 `emphasis_presets` 驱动——`liuqin-hook-burst`（开场青蓝大字裂变冲击）与 `gold-seal-slam`（双层细金框急坠盖章）+ 首镜自适应 S4 胸口真毛玻璃名牌（`rk` / `HyperFrames` Chrome CDP 透明叠层 + FFmpeg 局部模糊底衬）。
- **声学母带标尺**：统一收口至 `sfx_engine`（`sfx_plan/v2`），旗舰默认 **`-14.0 LUFS / <= -1.0 dBTP`** + 分幕 BGM + `macro_swell` 宏观推乐 + `vad_exempt` 震撼音效 + **`1.0s` 片尾气口淡出**；换 BGM 100% 命中 `-c:v copy` 秒级快路径。

### Step 3 · Gate 2 文案锁版与 5 秒 BGM 混听（强制停顿）
```bash
$PE polish copy-sheet <dir> --json                        # 导出 画面文字编订.md
# 推荐在 $PE studio <id> --open 的 Gate 2 同页完成：可视化选风格 + 改字锁版 + 5 秒带人声 BGM 混听
# 改字应用时自动重算失效高亮，绝不残留旧 highlights
```

### Step 4 · 极速预演、单遍合成与无字幕底片封面
```bash
$PE polish render <dir> --style signature-interview-v1 --preview-window 12 --json
$PE polish render <dir> --style signature-interview-v1 --subtitle-polish --cover --encoder auto --json
```
- `--cover` 强制从**无字幕干净底片**抽帧配合 macOS Vision 抠图生成 3:4 / 4:3 / 16:9 三画幅封面，杜绝封面残留字幕。
- 单遍 FFmpeg 直出 `bt709` + `+faststart` 成片并自动执行 `-xerror` 空解码与真峰值复测。

### Step 5 · Gate 3 离线四态看板与 NLE 工程导出
```bash
$PE polish dashboard <dir> --open                                      # 离线四态看板（审片须走 HTTP/1.1 no-cache 或 pe studio）
$PE polish render <dir> --export-nle fcpxml,otio,jianying --json       # 导出 7 轨可二次精修非编工程
```

## 2. 专题参考手册（按需读取）

- Track A 安全区/字幕精校与 Track B 旗舰 `emphasis_presets` / S4 毛玻璃名牌：[references/visual-tracks-and-fx.md](references/visual-tracks-and-fx.md)
- 三档横转竖构图、脚架锁画幅与 `camera_plan.json` 微调：[references/framing-and-director.md](references/framing-and-director.md)
- 自研 CC0 音效混音、`vad_exempt`、无字幕底片封面与 NLE 导出：[references/sfx-cover-and-nle.md](references/sfx-cover-and-nle.md)
- 品牌模板与密钥防火墙、Gate 2 锁版、SHA-256 增量缓存与 Gate 3 离线看板：[references/qa-and-branding.md](references/qa-and-branding.md)
