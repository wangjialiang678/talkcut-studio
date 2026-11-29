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
- **自研 macOS 原生抠图（`plugins/vision_cutout/`）**：首次用 `swiftc` 编译 `portrait_cutout.swift` 缓存至 `~/.talkcut/cache/bin/`，单次抠图 ~0.35s；非 macOS 或无 `swiftc` 自动优雅降级为实拍帧 + 羽化渐变版式。
- **三画幅并行输出（`plugins/cover_engine/`）**：一键产出 `cover_3x4.png`（小红书/视频号）、`cover_4x3.png`（B 站）、`cover_16x9.png`（YouTube/公众号）及 25% 缩略图，读取人脸包围盒确保标题零压脸。

## 3. 可编辑 NLE 工程导出（`plugins/nle_export/`，`uv` 隔离）

命令：`$PE polish export-nle <dir> --format otio|fcpxml|edl|jianying|all [--copy-media] [--jianying-drafts-dir <dir>]`

- **核心亮点：保留原片时间码余量（Source Handles）**：读取 `handoff.json` 的 `source_video` 与 `source_spans[]`，每个 A-Roll 片段指向原片区间与完整 `available_range`，进 FCP / DaVinci Resolve / Premiere / 剪映后仍可向左右拉长救场。
- **标准 7 轨映射**：
  - `V1` A-Roll（原片时间码 + `speed` + `camera_plan` 裁切变换）
  - `V2` B-Roll（锁定空镜、静音、位置/缩放/淡入淡出）
  - `V3` Motion & Graphic（Track B 透明 MOV + Track A `overlay.png`）
  - `T1` Subtitles（原生可编辑文本字幕，非烧死像素）
  - `A1` Voice / `A2` SFX / `A3` BGM
  - `Markers`：蓝色=章节起点、金色=金句锚点、红色=导播待复核区间
- **剪映 6.0+ 兼容护栏**：严禁写入未签名云端加密特效 ID，复杂动效统一走 V3 本地透明叠层；时间单位为整数微秒；同时输出 `nle_export_report.json` 注明各格式降级项与导入步骤。
