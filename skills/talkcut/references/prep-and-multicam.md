# 前置诊断清洗、HDR→SDR 与多机位音频对齐

`pe prep` 与 `pe transcribe` 内置毫秒探针全部运行在 Layer 1（纯 Python stdlib + `ffmpeg`/`ffprobe` + macOS `avconvert`），零重依赖。

## 1. 自动毫秒探针与 HDR→SDR 红线

- `pe transcribe` 支持 `--auto-prep` 自动前置清洗：先用 `ffprobe`（40–90ms）检测 `DOVI configuration record`（iPhone Profile 8.4）、`arib-std-b67`（HLG）或 `smpte2084`（PQ）。
- **路由策略**：
  - macOS 遇 Dolby Vision（`dovi`）优先走系统原生 `avconvert --preset PresetHighestQuality`（完整应用 RPU 动态色调映射与旋转矩阵）；
  - HLG / PQ 或非 macOS 环境走 FFmpeg `zscale + tonemap=hable` 转 `bt709` SDR（非 macOS 遇到 `dovi` 会在 `warnings` 中明确告警）。
- **四项强制回检**：落盘前校验 `bt709` 色彩标签、帧数一致、起点时间一致、时长偏差 `<= 1 帧 + 20ms`，磁盘可用空间不足 `1.5×` 估算产物大小时提前阻断。
- **原声隔离铁律**：`avconvert` 重编码 AAC 会带 2112 样本（−44ms）预滚偏移，因此 **ASR 抽音（`analysis_16k.wav`）与 48kHz PCM 母带（`source_48k.wav`）始终取自 `source.original_path` 原始母片**，绝不从 `-sdr709.mov` 抽取。
- **串行执行铁律**：HDR 转码与本地 MLX ASR 严格串行，避免长视频转码叠加模型权重撑爆交换区。

## 2. 暗光提亮（`--brighten`）

- 预设：`bright-documentary`（默认纪录片温和提亮）、`warm-studio`、`neutral`。
- 强约束：输入若仍为 HDR 必须先转 SDR `bt709`；曲线控制点须从 `(0,0)` 到 `(1,1)` 单调递增；音频流 `-c:a copy` 无损透传。
- 推荐先跑 `--preview 10` 抽 10 秒看效果再跑全片。

## 3. 茶歇 / 黑屏死区粗砍（`--strip-deadzones`）

- **音频 + 视觉双证核验**：先以 250ms RMS 找连续静音窗（默认 `>= 15s`, `< -42 dB`），再仅对静音窗跑稀疏 `blackdetect` / `freezedetect`。
- **防误杀机制**：静音但画面持续在动（如无声演示代码/翻 PPT）标为 `decision="review"`，默认保留不砍；每段被砍死区两端保留 `1000ms` 呼吸余量。
- **无损时间映射**：同步写入 `prep/prep_timeline_map.json` 并透传至 `handoff.json` 的 `source.source_time_map`，确保下游 NLE 导出仍可追溯原始母片时间码。

## 4. 外录麦音画互相关同步（`--sync <EXT_AUDIO>`）

- 纯 stdlib 两阶段互相关（零 NumPy）：
  1. Stage 1：10ms RMS 能量包络粗搜（`±max_offset_s`，精度 ±10ms）；
  2. Stage 2：4kHz → 16kHz PCM 波形精搜（单样本 0.0625ms 精度）。
- 置信门禁：`confidence >= 0.65` 且 `peak_ratio >= 1.35` 才视为可靠；不可靠时拒绝盲目同步，提示检查音频文件或显式传 `--offset-ms`。
- 视频流 `-c:v copy` 零重编码，可选 `--keep-original-audio` 将原机内音保留为第二音轨。

## 5. 快捷媒体运维

- `--compress`：支持 `--crf 23` 或 `--target-mb <MB>`（自动反推视频码率）与 `--max-height 1080`。
- `--extract-audio`：支持 `m4a / wav / mp3 / flac`，源轨已是 AAC 且输出 `m4a`（未重采样/转单声道）时直接 `-vn -c:a copy` 秒抽。
- `--remux --to mp4|mov|mkv`：纯 `-map 0 -c copy -movflags +faststart`，零损耗秒换封装。

## 6. 物理多机位全流程（`pe multicam`）

面向 2–4 机位播客/访谈实拍，全部同步、活动分析、导播与渲染均运行在 Layer 1（纯 stdlib + FFmpeg），NLE 工程包通过隔离 `plugins/nle_export/` 产出。

### 核心命令拓扑（均支持 `--json`，退出码 `0` 成功 / `1` 参数业务错 / `2` 缺依赖 / `3` 隐私拦截 / `4` 契约校验失败）

```bash
# 1) 探测多机位分卷与外录麦，自适应漂移多锚点同步 -> multicam_sync.json (talkcut.multicam_sync/v1)
$PE multicam sync --cam cam_a:host=a.mp4 --cam cam_b:guest=b1.mp4,b2.mp4 --cam cam_c:wide=c.mp4 \
  --audio-iso host=mic_a.wav --audio-iso guest=mic_b.wav --project ep01 --json

# 2) 确定性导播规划（支持桥接 Paper Edit handoff.json 隐藏内部跳切 + 自动扫描敏感红区）-> multicam_plan.json
$PE multicam plan ep01 --handoff handoff.json --transcript transcript.json --cut multicam --json

# 3) 审看/裁决敏感红区（publish 或 sanitized 模式下存在 pending 红区强制退出码 3 阻断）
$PE multicam privacy multicam_plan.json --list --json
$PE multicam privacy multicam_plan.json --zone red_01 --status confirmed --action mute --json

# 4) 人工锁镜覆盖（按 --shot 或 --from-ms/--to-ms，支持 --expect-edit-sha 防并发冲突）
$PE multicam override multicam_plan.json --shot shot_0002 --cam cam_c --json

# 5) 零 CDN 离线 HTML 审看与切镜页（Gate 1 默认紧凑纯文字，不批量抽 45 张大图）
$PE multicam review multicam_plan.json --out multicam_review.html --open --json

# 6) 锁死母带音频分段并行渲染（默认开启 --trim-fillers 5 类声道口癖 RMS 谷底微切，可显式 --no-trim-fillers 关闭）
$PE multicam render multicam_plan.json --out final.mp4 --handoff-out handoff.json \
  --color-match off --purpose publish --json

# 6b) 独立快捷命令：先 --dry-run 预演待切口癖清单，确认后再输出新 Cut（不覆盖原 Cut）
$PE multicam trim-fillers <project_id> --cut <cut> --dry-run --json
$PE multicam trim-fillers <project_id> --cut <cut> --out-cut <new_cut> --json

# 7) 导出堆叠多机位 NLE 工程（OTIO / FCPXML / Premiere xmeml v5 / EDL / 剪映 6.0+）+ compatibility_report.json
$PE multicam export-nle multicam_plan.json --format all --layout stacked --include-sync-map --json

# 8) 一键串联全流程（sync -> plan -> review -> render -> export-nle；同样支持 --no-trim-fillers）
$PE multicam run --cam host=a.mp4 --cam guest=b.mp4 --cam wide=c.mp4 \
  --audio-iso host=mic_a.wav --audio-iso guest=mic_b.wav \
  --out final.mp4 --review-html --export-nle otio,xmeml,jianying --json
```

### 微切后重验清单（必查）
- **时间轴一致性**：微切后须确认成片 `final.mp4`、`edited.srt`、`handoff.json` 与重映射后的 `multicam_plan.json` 处于同一输出时间轴；若需导出 NLE，必须使用微切后的计划文件。
- **下游重锚定**：凡执行 `trim-fillers` 导致时间轴收缩，旧 `broll_plan.json` 必须重跑 `$PE broll plan` 重新对齐触发词时间戳，旧 Gate 2 / Gate 3 产物不可跨版本复用。

### 五条硬不变量
- **锁死母带音频（Master Audio Lock）**：`iso_mics` / `mixed_audio` 拓扑下相机内录音频仅用于声学同步，成片音频 100% 取自 `audio_routing.program_tracks`，换机位切镜不改变母带 PCM 一比特。
- **三坐标严格分离**：`source`（物理分卷内坐标）/ `session`（主参考时钟坐标）/ `output`（Paper Edit 剪后输出坐标），分卷换电池空洞显式写入 `coverage_gaps_ms` 并自动避让。
- **Paper Edit 跳切无痕遮罩**：同说话人内部删句跳切缝默认精准切全景/特写（`jumpcut_wide`）或可选静默听者反应镜（`--reaction-bridge`，严禁借用任何敏感红区）。
- **四色语义标记**：`BLUE`（章节）、`YELLOW`（金句）、`RED`（低置信同步/缺口/未遮罩跳切告警）、`PURPLE`（敏感红区）。
- **合成真值自测**：可通过 `$PE multicam synth --out-dir ./mc_demo --duration 16 --json` 生成带偏移、串音与相机脏音指纹的 3 机位验证夹具。
