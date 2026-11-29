---
title: HEVC Smart cut 帧精确导出技术评估
date: 2026-07-25
status: active
audience: developers
---

# HEVC Smart cut 帧精确导出技术评估

## 结论

真实素材不能用普通 `ffmpeg -c copy + concat` 实现帧精确剪辑。可行的最小路线是固定
`smartcut==1.7`，复用其 PyAV 包级时间戳处理、边界 GOP 重编码和 HEVC CRA/RASL
处理，再由项目适配器补充快速 x265 preset、日志、指标和 libx264 全段重编码回退。

不采用直接拼接自研原型，原因如下：

- 源片除首帧外的关键帧都是 CRA，每个 CRA 在解码顺序中带 3 个 RASL leading
  pictures；无差别删除 NAL 8/9 会破坏段内后续 GOP。
- 源 `hvc1` 与 x265 头段的 VPS/SPS/PPS 不同，多个独立 MP4 经 concat demuxer
  拼接不能可靠表达中途参数集变化。
- 任意出点前的 B 帧可能引用出点后的帧。只按显示时间截掉包，无法同时保证完整参考链
  和精确帧数；边界 GOP 仍需重编码。

## 真实素材事实

- 1920×1080 HEVC Main、yuv420p、约 30fps、893.456667 秒。
- 958 个 GOP；首个为 IDR，其余 957 个为 CRA。
- 73 个 ranges，原始声明时长 857.156 秒；最后一个 range 超出视频流末尾
  63.333ms，导出前需沿用现有 exporter 的源时长裁剪。
- 按源帧 PTS 对每个半开区间 `[start, end)` 逐帧计数，共应选中 25,709 帧。
- `smartcut==1.7` dry-run 会生成 987 个内部 GOP 片段，其中约 145 个边界片段需要
  重编码，边界 GOP 总时长约 71.8 秒；断点后的 CRA 还需特殊处理 leading pictures。

## Spike

直接调用 PyPI `smartcut==1.7`：

- 扫描源片约 0.16 秒。
- 导出约 46.43 秒。
- 输出 25,709 帧，与源 PTS 半开区间逐帧计数一致。
- 输出为 HEVC Main / `hev1`，AAC passthrough。
- 默认 x265 preset 未达到 30 秒门槛。

将边界编码 preset 改为 `ultrafast` 后，12 个真实 ranges 的对照结果：

| x265 参数 | 12 段耗时 |
|---|---:|
| `preset=ultrafast` | 3.39s |
| `ultrafast:pools=4:frame-threads=2` | 4.18s |
| `ultrafast:pools=8:frame-threads=3` | 3.70s |
| `ultrafast:pools=none:frame-threads=2:wpp=0` | 7.57s |

因此适配器使用单独的 `preset=ultrafast`，不覆盖 x265 自己的线程池策略。完整
857 秒输出仍必须在最终实现上重新独立计时，不能从子集外推验收结论。

## 最终实测

最终实现通过公开 `export_video_plan` 入口导出真实 73 段：

- 端到端耗时 20.815 秒。
- 输出时长 857.088186 秒；生效 ranges 合计 857.093 秒，偏差 -4.814ms。
- 输出 25,709 帧，与源 PTS 在 73 个半开区间内的逐帧计数完全一致。
- 解码源片与成片全部帧后，对 73 个段首和 73 个段尾做局部画面匹配，最大边界
  位移 0 帧。
- `ffmpeg -v error -i variant-b.mp4 -f null -` 返回 0，RPS、POC、参考帧缺失和
  frame RPS 构造错误均为 0；null muxer 另有 5 条同一 30fps tick 的时间戳警告。
- 输出 HEVC Main / `hev1` / yuv420p，1920×1080，AAC-LC passthrough；
  776,922,200 bytes。

内部计划中完整边界 GOP 重编码 71.804 秒（8.38%），copy 候选 785.288 秒。
70 个断点后的 CRA 另需重编码 210 个 RASL leading frames，按 30fps 为 7.000 秒；
因此包含 CRA/RASL 处理的总重编码量约 78.804 秒（9.19%），主体 copy 约 90.81%。

## 复用决策

| 组件 | 策略 | 理由 |
|---|---|---|
| GOP/帧/包时间戳解析 | 直接使用 smartcut 1.7 | 已覆盖 H.264/H.265、PTS/DTS、开放 GOP |
| CRA/RASL | 直接使用 smartcut 1.7 | 会 prime 前一 GOP，只处理断点关联 leading pictures |
| 边界 HEVC 编码 | 使用 smartcut，项目适配 x265 preset | 保持 `hev1` 内联参数集，同时减少短 GOP 启动成本 |
| 外层回退 | 沿用项目 libx264 全段重编码 | smart-cut 失败时保证现有功能可用 |
| 普通 FFmpeg concat 自研 | 不采用 | HEVC 参数集、RASL 和 B 帧尾引用风险未解决 |

## 依赖代价与限制

- 新增 `smartcut==1.7`，传递依赖为 `av==16.0.1`、NumPy、tqdm。
- PyAV wheel 下载约 21MB，安装后约 57MB；NumPy 安装后约 24MB。
- 上游 MIT，但已在 2026-02 宣布停止开源维护；后续正确性修复仅进入闭源产品。
- 输出视频 tag 从源 `hvc1` 变为 `hev1`，以允许边界重编码参数集内联。
- 视频主体包 passthrough，边界 GOP 为有损 HEVC 重编码；AAC 按包 passthrough。
- Apple `mebx` 数据轨不会保留。

## 参考来源

- Smartcut README、版本历史和停止维护说明：
  https://github.com/skeskinen/smartcut
- Smartcut CRA/RASL 与混合重编码实现：
  https://github.com/skeskinen/smartcut/blob/main/smartcut/video_cutter.py
- Smartcut GOP/NAL 检测：
  https://github.com/skeskinen/smartcut/blob/main/smartcut/media_container.py
- PyPI smartcut 1.7：
  https://pypi.org/project/smartcut/
- PyAV 16.0.1：
  https://pypi.org/project/av/16.0.1/
- FFmpeg concat demuxer约束：
  https://ffmpeg.org/ffmpeg-formats.html#concat
- HEVC CRA/RASL 定义：
  https://www.itu.int/rec/T-REC-H.265
- MP4 `hev1` / `hvc1` 注册：
  https://mp4ra.org/registered-types/codecs
