---
title: 三种视频导出提速方案真实素材对比
date: 2026-07-25
status: decided
audience: ai, human
---

# 三种视频导出提速方案真实素材对比

## 决策

合并 B Smart cut 和 C 全片直出，不合并 A 混合直出。生产默认使用 B；C 只供
开发者显式选择；原全段重编码保留为最终回退。

测试素材为 1080p HEVC、开放 GOP 约 0.933s，剪辑计划包含 73 段。现有全段
重编码基线为 114.2s。

| 方案 | 历史实测耗时 | 文稿 / 切点 | 画质 | 决策 |
|---|---:|---|---|---|
| A 混合直出 | **149.123525s** | 最终 0 copy / 73 重编码 | 最终 H.264 重编码 | **否定**：比基线慢约 30.6%，跨编码会话接缝不安全 |
| B Smart cut | **20.815s** | 146 个边界最大 **0 帧 / 0ms**；25,709 帧完全一致 | 主体 copy，边界约 9.19% HEVC CRF 22 重编码 | **合并并默认** |
| C 全片直出 | **4.582069s** | 2,712 词中 109 处差异：19 整词丢失、50 半词、35 多带入 | 25,635 个 VCL NAL 与源选择部分 SHA-256 相同 | **合并但不默认** |

上表数字摘自各方案的原始验收报告。那些报告是本地实测产物，存放在
`outputs/compare-20260725/`（`variant-a.md` / `variant-b.md` / `variant-c.md` /
`文字差异-B对C.md`）；该目录已 gitignore，**未随仓库分发**，所以本文的表格即为
可追溯的权威留档。复现方式见本文末尾的「如何复现」。

## 为什么否定 A

A 先判断每个边界能否安全吸附，得到 7 个 copy 候选和 66 个 fallback 候选。
把源 HEVC copy 段与独立 VideoToolbox HEVC 重编码段混拼时，最初出现参考帧、
RPS、POC 错误。统一为带 in-band VPS/SPS/PPS 的 `hev1` 后，这些解码错误降为
0，但 `fallback → source CRA` 接缝的解码后时间戳仍会倒退，形成非单调 DTS；
插入 HEVC EOS/EOB 也没有解决。

因此，参数集统一只是开放 GOP 跨编码会话混拼的必要条件，不是充分条件。为了交付
干净成片，A 只能整片回退到 73 段重编码；额外的关键帧/VFR 探测、帧数回写和完整
解码自检反而把耗时推到 149.123525s，比 114.2s 基线更慢。

## 为什么默认 B

B 在同一输出容器内处理边界重编码和主体 packet remux，避免独立 MP4 concat 的
参数集、time base 和 B 帧 PTS/DTS 不一致。真实素材结果：

- 73 个段首 + 73 个段尾全部零位移。
- 成片 25,709 帧，与源片按 73 个半开区间选出的帧数完全一致。
- 完整解码没有 RPS、POC、Duplicate POC 或参考帧错误。
- 端到端 20.815s，相对 114.2s 基线约 5.5 倍提速。
- 总重编码约 78.804s / 9.1943%，主体 copy 约 778.288s / 90.8057%。

代价是固定运行时依赖 [`smartcut==1.7`](https://pypi.org/project/smartcut/)；
上游仓库已说明不再开源维护，后续可能需要冻结或自行维护
（[源码与维护状态](https://github.com/skeskinen/smartcut)）。边界内容是有损
重编码，整片不是 bit-exact；AAC 仍受 packet 粒度约束。

## 为什么保留 C 但不默认

C 在纯速度和视频画质上是上限对照：4.582069s 完成 73 段，VCL payload 逐比特
不变，完整解码没有 RPS/POC 构造错误。但关键帧吸附和开放 GOP 入口/尾部处理改变
了语音边界：

- 入点位移中位 0.186667s、最大 0.465000s。
- 最终出点位移中位 0.248333s、最大 0.538333s。
- 19 个词完全消失，50 个词只剩半个，35 个词被额外带入。
- 72 个非 EOF 出点各少 3 个 presentation frame，合计少 7.2s。

半个字吞音属于成片瑕疵，因此 C 不能做默认。生产集成另加 0.5s 的纯关键帧吸附
位移护栏：超过即 `direct_copy → smartcut → reencode`。护栏比较请求边界与
`start_pts` / `snapped_end_pts`，不把 RASL 导致的 `effective_end_pts` 缩短混入
“吸附位移”。

## 后续使用原则

- 普通导出、网页导出：B。
- 必须逐比特保留主体视频，且可接受关键帧边界变化：显式 C，并保留护栏。
- 非 HEVC、乱序/重复、B/C 不支持或失败：legacy 全段重编码。
- A 的混合独立编码会话 concat 不再继续投入；若未来更换容器/编码器或采用单会话
  mux 架构，必须重新做开放 GOP 接缝的 DTS/RPS/POC 实测，不能复用本次安全假设。

## 如何复现

三条路径都可以用同一份剪辑方案跑出来对比：

```bash
# 分别导出，记录耗时
PE_EXPORT_MODE=smartcut    python -m cutpoint_lab export <项目id>
PE_EXPORT_MODE=direct_copy python -m cutpoint_lab export <项目id>
PE_EXPORT_MODE=reencode    python -m cutpoint_lab export <项目id>

# 成片必须零解码错误（有 RPS / POC 构造错误即为不合格）
ffmpeg -v error -i <成片>.mp4 -f null - 2>&1 | grep -E "RPS|POC"

# 源片 GOP 结构与开放/封闭 GOP 判定（CRA_NUT=21 且伴随 RASL 8/9 即为开放 GOP）
ffmpeg -v trace -t 8 -i <源片> -map 0:v:0 -c copy -bsf:v trace_headers -f null - 2>&1 \
  | grep -o "nal_unit_type *[0-9]*" | sort | uniq -c
```

评估 `direct_copy` 的文稿损伤时，把吸附后的实际 ranges 与原 ranges 逐段比对，
用 `transcript.json` 的词级时间戳统计有多少词被整词丢弃或切成半个——这比听感更
可靠，也是本次决策的直接依据。
