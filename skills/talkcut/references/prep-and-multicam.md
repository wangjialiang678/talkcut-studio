# 前置诊断清洗、HDR→SDR 与多机位音频对齐

`pe prep` 与 `pe transcribe` 内置毫秒探针全部运行在 Layer 1（纯 Python stdlib + `ffmpeg`/`ffprobe` + macOS `avconvert`），零重依赖。

## 1. 自动毫秒探针与 HDR→SDR 红线

- `pe transcribe` 默认启用 `--auto-hdr auto`：先用 `ffprobe`（40–90ms）检测 `DOVI configuration record`（iPhone Profile 8.4）、`arib-std-b67`（HLG）或 `smpte2084`（PQ）。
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
