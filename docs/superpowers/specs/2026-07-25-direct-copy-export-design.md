# 方案 C 全片直出设计

> 历史实验规格：本文记录 C 分支独立实验时“失败即报错”的设计。生产集成已增加
> 0.5s 吸附位移护栏和 `direct_copy → smartcut → reencode` 回退；当前行为以
> [`docs/export-pipeline.md`](../../export-pipeline.md) 为准。

## 目标

为现有 `export_video_plan` 增加显式 `encoder="copy"` 路径。该路径把每个
range 的入点和出点吸附到关键帧，以 HEVC/AAC stream copy 导出，绝不回退到
重编码；短段只扩为最近的单个 GOP。

## 关键决策

- 默认吸附策略为 `nearest`，同时支持 `before`、`after`，由
  `PE_DIRECT_COPY_SNAP` 调整。
- 入点和出点分别吸附。若两者落到同一关键帧，则选择与原 range 总端点位移
  最小的一个 GOP，保证输入输出 range 一一对应。
- 开放 GOP 的入口 CRA 后 RASL 具有负的相对 PTS。导出前读取包位置和
  length-prefixed HEVC NAL type，确认它们只出现在入口且类型为 8/9。
  FFmpeg 用 `-copypriorss:v 0` 丢掉这些入口包；片内后续 RASL 不满足负 PTS
  条件，必须保留。
- 删除入口 RASL 后，首 CRA DTS 按所删包 duration 之和修正。出点用下一
  关键包的相对 DTS 截断，避免朴素 `-to` 多带一个 GOP。
- ffprobe 的包 PTS/DTS 先减去视频流 `start_pts`，统一映射到 clip plan
  使用的零基准毫秒；因此非零或负起始时间戳不会改变吸附位置。
- 纯 copy 无法在不输出出点 CRA 的同时保留它后面的 RASL。因此实际出点是
  出点 CRA 之前最后一个可独立解码包的 `PTS + duration`。这是本方案固有的
  presentation 尾部损失，写入 `actual_ranges`，不伪装成请求 range。
- 音频仍为 AAC copy，按实际视频时长截断末包。concat 清单显式写每段实际
  duration，最终输出再按 ranges 总时长封口。

## 模块边界

- `src/cutpoint_lab/export/direct_copy.py`
  - 探测流、包、关键帧和 NAL type。
  - 执行三种吸附及短段单 GOP 处理。
  - 构造并执行单段 copy 命令。
  - 逐段和整片校验时长、包数、帧率。
  - 成功后回写保留业务元数据的 `actual_ranges`。
- `src/cutpoint_lab/video_exporter.py`
  - 保持公开签名不变。
  - `encoder="copy"` 或 `PE_EXPORT_ENCODER=copy` 时调用直出模块。
  - 其他 encoder 保持现有重编码行为。
- `src/cutpoint_lab/subtitle_exporter.py`
  - 存在 `actual_ranges` 时优先使用；否则继续使用 `ranges`。
- CLI 与网页端在导出成功后把内存计划重新写入工作区 `clip_plan.json`，
  保证重新打开项目时仍能复用真实切点。

## 错误处理

- 非 HEVC、缺失关键帧、入口不是 IDR/CRA、入口低 PTS 包不是 RASL、时长或
  包数自检失败都直接报错。
- 不做人声判断，不重编码，不做任何 fallback。
- 只有全部段、concat 和最终自检成功后才回写实际 ranges。
- 最终 concat 先写同目录临时 MP4；包数和时长通过后才原子替换正式输出，
  失败不会覆盖上一份有效成片。

## 测试与验收

- 纯单测覆盖三种吸附、短段、入口 RASL 识别、时长自检和 ranges 回写。
- 现有完整测试套件必须全绿。
- 真实 73 段素材验证耗时、视频/格式时长、解码错误、解码帧数、输出包数及
  VCL NAL payload SHA-256。
