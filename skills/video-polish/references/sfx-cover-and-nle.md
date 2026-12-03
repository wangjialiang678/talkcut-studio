# 自研音效混音、多画幅封面与 NLE 工程导出

## 1. 自研音效与 BGM 侧链混音（`plugins/sfx_engine/`）

零第三方重依赖（纯 Python stdlib + FFmpeg + 仓内内置 CC0 核心拟音包 `assets/sfx/core_cc0/`），离线零报错直出。

### 反吵闹克制守则（`sfx_plan.json` / `talkcut.sfx_plan/v1`）
- 密度档位：`off` / `minimal`（≤6 次/分，冷却 2500ms）/ `standard`（默认，≤12 次/分，冷却 1200ms，跳切不发声）/ `energetic`（≤18 次/分，冷却 700ms）。
- **峰值帧对齐**：按实测 `t_hit_ms` 自动前移起音使听觉重击对齐视觉落地帧；人声密集发音段非重击音效自动再压 `-3 dB`；400ms 窗口内多事件按 `slam/stamp > chapterCard > qaCard > dataCounter > equation > lowerThird > broll` 只留 1 枚。
- 可选通过 Freesound CC0 检索补充本地缓存（无 Key 时纯用内置 CC0 包）。

### 三轨母带与混后硬复测
- 先在内存流式预混音效总线 `sfx_bus.wav`（规避数十路 `-i` 巨型滤镜图），BGM 用等功率 `acrossfade` 循环并静态归一至 `-32 LUFS`。
- 单遍 FFmpeg 施加 `sidechaincompress`（人声开口 20–40ms 内压低 BGM，停顿 350ms 平滑回升）+ `amix=normalize=0`（绝不用 `normalize=1` 压低人声）+ `alimiter` 预限幅 `-3.5 dBTP`。
- **混后强制复测闸门**：对实际输出 AAC 执行 `ebur128=peak=true` 校验 `-17.5 <= I <= -15.5 LUFS` 且 `True Peak <= -3.0 dBTP`；超标自动回退增益重跑 1 次，仍不通过报错拦截。
- **音频快路径**：仅更换 BGM 或调整 `sfx_plan.json` 时，`pe polish render` 自动复用已编码视频轨走 `-c:v copy`，3–5 秒出片。

## 2. 智能挑帧、macOS Vision 抠图与三画幅封面

- **人像来源优先级**：① CLI `--portrait <img_path>` → ② `brand_profile.portrait_assets[]` 核准职业照 → ③ 从成片避开切点 `±400ms` 均匀采样 ≤36 帧，按清晰度（拉普拉斯方差）+ 曝光健康度 + 前后 `±120ms` 稳态防眨眼 + 人脸质量（EAR 闭眼拦截、MAR 大张嘴拦截）四维打分选 Top-5 供选。
- **可扩展蓝白封面模板体系（`plugins/cover_engine/templates.py`）**：
  - **`scene-dual-blue`（默认 · 实拍蓝白双行）**：保留真实抓拍氛围，左上角支持两行「**场景标题**」（`cover.scene_title`，放活动/地点/栏目背景，如 `AI 开发者峰会 2026\n主题分享 · 现场实录`），底部微斜 `-2°` 兰亭特黑粗体亮冰蓝 `#4CE0FF` + 纯白双行主标题（配色优先读取 `brand_profile.cover.palette`）；支持 `3:4`、`4:3`、`16:9` 以及无黑边 `9:16` 首帧母版（文字严格落在居中 3:4 视频号安全裁切窗内）。
  - **`poster-cutout-blue`（备选 · 蓝白抠图海报）**：深海蓝渐变聚光底 + 可选实景案例斜切卡 + macOS Vision 原生抠像（自动检测左缘裁肩并羽化）+ 顶部单一冰蓝实心「场景标题」胶囊 + 非对称三行微斜大字，一套规范同源直出 3:4 与 16:9。
- **Gate 1 封面确认与第 1 帧压制**：`pe review` 自动生成独立 `cuts/<cut>/cover_brief.md`（含主标题/场景标题候选与风格模板样图）并在 Gate 1 HTML 顶部同步展示可视化点选面板，确认后写入 `cover_selection.json` 透传至 Gate 2 `画面文字编订.md` 与 `pe polish render`；开启 `--cover-first-frame` 时，以 0.10s 静音首帧将 9:16 封面原子压入 `final.mp4` 第 1 帧，不偏移正文任何字幕或声画同步。
- **自研 macOS 原生抠图（`plugins/vision_cutout/`）**：首次用 `swiftc` 编译 `portrait_cutout.swift` 缓存至 `~/.talkcut/cache/bin/`，单次抠图 ~0.35s；非 macOS 或无 `swiftc` 自动优雅降级为实拍帧 + 羽化渐变版式。
- **按画幅智能输出（`plugins/cover_engine/`）**：默认跟随目标成片画幅只出对应封面（竖屏 `9:16` 输出 `cover_34.png` 与无黑边首帧母版 `cover_916.png`；横屏 `16:9` 输出 `cover_169.png` 与 `cover_43.png`），可通过 `--cover-aspects`（`auto` / `all` 或逗号列表如 `34,916` / `169,43`）覆写，同步生成 25% 缩略图。

## 3. 可编辑 NLE 工程导出（`plugins/nle_export/`，`uv` 隔离）

- 单机位包装导出：`$PE polish export-nle <dir> --format fcpxml,otio,jianying|all [--copy-media] [--jianying-drafts-dir <dir>]`
- 物理多机位导出：`$PE multicam export-nle <multicam_plan.json> --format otio,xmeml,fcpxml,jianying|all --layout stacked|flat [--include-sync-map] [--drift-mode portable-reanchor|native-retime] [--package-mode trusted-edit|sanitized] [--copy-media]`

- **核心亮点：保留原片时间码余量（Source Handles）**：读取 `handoff.json` 的 `source_video` 与 `source_spans[]`（或多机位 `multicam_sync.json` + `multicam_plan.json`），每个片段指向原片区间与完整 `available_range`，进 FCP / DaVinci Resolve / Premiere Pro / 剪映后仍可向左右拉长救场。
- **单机位标准 7 轨映射**：
  - `V1` A-Roll（原片时间码 + `speed` + `camera_plan` 裁切变换）
  - `V2` B-Roll（锁定空镜、静音、位置/缩放/淡入淡出）
  - `V3` Motion & Graphic（Track B 透明 MOV + Track A `overlay.png`）
  - `T1` Subtitles（原生可编辑文本字幕，非烧死像素）
  - `A1` Voice / `A2` SFX / `A3` BGM
- **物理多机位堆叠轨（`--layout stacked`）与 `SYNC_MAP`**：
  - 按机位输出独立堆叠视频轨（`V1/V2/V3...`，非选中机位保留同步但设为静音/禁用，进 NLE 可单键启禁换机位），外录 ISO 独立麦分轨挂入 `A1/A2...`，相机内录参考音双重静音隔离。
  - 开启 `--include-sync-map` 额外导出未裁切的完整原始同步序列 `sync_map.{otio,fcpxml,xml,edl}` 与 `sync_map_jianying_draft/`。
- **Premiere Pro / Resolve 专属 `xmeml v5`（`project.xml`）**：支持 `xmeml`（别名 `premiere_xml` / `fcp7_xml`），原生保留多视频堆叠轨、独立音频轨、`<enabled>FALSE</enabled>` + 0.0 音量双重静音及 RGB 彩色序列 Marker。
- **四色语义 Markers**：`BLUE`（章节起点）、`YELLOW`（金句锚点）、`RED`（导播待复核/同步风险告警）、`PURPLE`（敏感脱敏红区，在 `sanitized` 模式下存在未确认 `pending` 红区强制阻断退出码 `3`）。
- **剪映 6.0+ 兼容护栏与能力审计**：严禁写入未签名云端加密特效 ID，复杂动效统一走本地透明叠层；时间单位为整数微秒；每次导出均同步写出 `nle_export_report.json` 与逐格式/逐能力分级的 `compatibility_report.json`（`preserved / approximated / baked / unsupported`）。
