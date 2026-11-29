---
title: 视频导出管线
date: 2026-07-26
status: active
audience: ai, human
---

# 视频导出管线

`export_video_plan` 统一管理三条导出路径。当前默认是 `smartcut`：它保持词级切点
不位移，同时把真实素材的导出时间从 legacy 全段重编码的 114.2s 降到 20.815s。
`direct_copy` 更快且主体视频逐比特不变，但关键帧吸附会损伤文稿，所以只作为开发者
显式选择；`reencode` 是覆盖面最广的最终回退。

## 三种模式

| 模式 | 做法 | 真实素材耗时 | 适用 | 不适用 / 限制 |
|---|---|---:|---|---|
| `smartcut`（默认） | 边界 GOP 用 libx265 重编码，主体 HEVC 包和 AAC 包复制 | **20.815s** | HEVC、ranges 按时间严格递增、要求词级切点准确 | 固定依赖 `smartcut==1.7`；边界约 9.19% 有损重编码；输出 `hev1`；不保留 Apple `mebx` 数据轨 |
| `direct_copy` | 所有保留段吸附关键帧后 stream copy，不重编码视频 | **4.582069s** | 可验证的 length-prefixed HEVC；允许小幅切点变化；需要 VCL 逐比特不变 | 文稿受关键帧和开放 GOP 影响；只支持 HEVC；AAC 仍是 packet 粒度；默认不启用 |
| `reencode` | 每个范围帧精确重编码，再 concat | **114.2s**（基线） | 非 HEVC、乱序/重复 ranges、Smart cut 不支持或失败 | 最慢；视频重新编码 |

数据来自同一条 1080p HEVC 真实素材和同一份 73 段计划，完整对比见
[三方案对比](research/2026-07-25-video-export-acceleration-variants.md)。
（各方案的原始验收报告在本地 `outputs/compare-20260725/`，该目录已 gitignore、未入库。）

B 的 73 个段首和 73 个段尾最大位移均为 **0 帧 / 0ms**，成片 25,709 帧与源
PTS 半开区间选帧完全一致。C 虽然视频 VCL SHA-256 与源选择部分相同，但 2,712
个词出现 109 处差异：19 个整词丢失、50 个词被切成半个、另多带入 35 个词。
因此当前决策是：用约 16 秒换掉吞字风险，B 做默认，C 保留但不默认。

## 模式选择

优先级固定为：函数参数 > 环境变量 > 默认值。

```python
export_video_plan(source, plan, output, mode="smartcut")
export_video_plan(source, plan, output, mode="direct_copy")
export_video_plan(source, plan, output, mode="reencode")
```

```bash
# CLI 参数
python -m cutpoint_lab export <项目id> --mode direct_copy
python -m cutpoint_lab run video.mov --brief "..." --mode reencode

# 环境变量；不设置时默认 smartcut
PE_EXPORT_MODE=smartcut python -m cutpoint_lab export <项目id>
PE_EXPORT_MODE=direct_copy python -m cutpoint_lab export <项目id>
PE_EXPORT_MODE=reencode python -m cutpoint_lab export <项目id>
```

网页版不提供模式开关，也不向 `studio/server.py` 传模式；未设置进程环境变量时
使用默认 `smartcut`。开发者仍可用 `PE_EXPORT_MODE` 切换服务进程的导出模式，
但普通用户界面不会暴露实验性画质/文稿取舍。

历史兼容：

- `encoder="copy"` 仍作为 `mode="direct_copy"` 的弃用别名，因为 C 分支已有测试
  覆盖。新代码不要继续使用它。
- 显式 `encoder=...` 或非空 `PE_EXPORT_ENCODER` 仍会在没有新模式配置时选择
  `reencode`，以兼容原有编码器测试和调用方。`PE_EXPORT_ENCODER` 只控制 legacy
  重编码器；`PE_EXPORT_ENCODER=copy` 不再是模式开关。
- `PE_EXPORT_ENCODER=auto` 会在 `reencode` 中探测硬件编码器；失败回退 libx264。

## 回退与日志

```text
direct_copy
  └─ 失败或吸附位移超限 → smartcut
                              └─ 不支持 / 失败 → reencode

smartcut
  └─ 不支持 / 失败 → reencode

reencode
  └─ 硬件编码失败 → libx264（仅显式选择硬件编码器时）
```

模式选择、direct-copy 拒绝、Smart cut 不支持、异常原因和回退目标均写入后端日志。
`smartcut` 对非 HEVC、乱序/重复 ranges、依赖或后端失败抛出受控错误，公共派发层
随后走 `reencode`，不让导出任务因码流/容器不支持而中断。

## Direct-copy 位移护栏

`direct_copy` 在运行 ffmpeg 前先完成关键帧计划，逐一比较：

- 请求入点与吸附后的 `start_pts`
- 请求出点与吸附后的 `snapped_end_pts`

任一绝对位移超过容差，就拒绝 C 并按上述链路回退。默认容差为 **0.5s**：

```bash
PE_DIRECT_COPY_MAX_SHIFT_SECONDS=0.5
```

该值必须是非负秒数。护栏只衡量“关键帧吸附”本身，不使用 GOP 最大长度，也不使用
`effective_end_pts`；后者还包含开放 GOP 尾部 RASL 处理造成的约 0.1s 缩短，混入
后会把当前真实素材误判为超限。吸附方向另由 `PE_DIRECT_COPY_SNAP` 配置为
`nearest`（默认）、`before` 或 `after`。

历史 C 报告中的最大“最终实际切点”位移为 0.538333s，已包含 RASL 尾部影响；
它与本护栏衡量的纯关键帧吸附位移不是同一个指标。

## Smart cut 依赖与维护

运行时固定依赖 [`smartcut==1.7`](https://pypi.org/project/smartcut/)，传递依赖
PyAV、NumPy 和 tqdm。上游仓库已说明项目不再开源维护，后续需要接受版本冻结或
自行维护；这也是必须保留 `reencode` 回退的原因。
[源码与维护状态](https://github.com/skeskinen/smartcut)。

Smart cut 先写同目录临时文件，只有 codec、时长、预期帧数和源/输出音轨数校验
通过后才原子替换正式输出。它只在 HEVC 且 ranges 严格递增时工作；非 HEVC、
调序、重复、后端异常均安全回退。其 AAC 是 packet passthrough，音频边界仍受
AAC packet 粒度约束。Direct-copy 也会在每段和最终输出自检：源有音轨时不能
静默产出无音轨文件。
