# Smart Cut Export Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:test-driven-development
> to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** 在保持 `export_video_plan` 公开签名和切点语义不变的前提下，为 HEVC 素材提供
帧精确 smart-cut，并在任何失败时回退现有 libx264 全段重编码。

**Architecture:** 新模块 `export/smart_cut.py` 负责依赖边界、GOP/range 规划、快速边界
编码和结果指标；`video_exporter.py` 只负责策略选择、日志和回退。Smartcut 以一次 MP4
mux 混合边界重编码包和主体 copy 包，不生成可疑的独立头/体 MP4 concat。

**Tech Stack:** Python 3.11+、smartcut 1.7、PyAV 16.0.1、FFmpeg/ffprobe、unittest/pytest。

---

### Task 1: Smart-cut 规划与 RASL 策略测试

**Files:**
- Create: `tests/test_smart_cut.py`
- Create: `src/cutpoint_lab/export/smart_cut.py`

- [x] 先写失败测试，覆盖首个后继关键帧、切点在关键帧、短于 GOP、无关键帧，以及
  CRA 后连续 RASL 与后续 GOP RASL 不得被全局删除。
- [x] 运行 `uv run pytest tests/test_smart_cut.py -q`，确认因模块/API 不存在而 RED。
- [x] 实现不可变 planning dataclass 和纯函数；只表达实际导出所需决策，不引入额外抽象。
- [x] 重跑目标测试并确认 GREEN。

### Task 2: Smartcut 1.7 适配器

**Files:**
- Modify: `pyproject.toml`
- Modify: `uv.lock`
- Modify: `src/cutpoint_lab/export/smart_cut.py`
- Test: `tests/test_smart_cut.py`

- [x] 先写失败测试，验证依赖缺失、非 HEVC、空关键帧、短 GOP、smartcut 异常均抛
  `SmartCutError`，并验证 manifest 的 range 数、重编码时长和 copy 时长。
- [x] 固定 `smartcut==1.7`，封装 PyPI 1.7 的 `smartcut.cut_video` API。
- [x] 用局部 `VideoCutter` 子类只增加 x265 `preset=ultrafast`，保留其
  `repeat-headers=1`、`hev1`、CRA/RASL 和时间戳逻辑。
- [x] 对输出执行存在性、非空、ffprobe 可读和 range 数检查；失败统一包装
  `SmartCutError`。
- [x] 运行 `uv run pytest tests/test_smart_cut.py -q`。

### Task 3: 接入 exporter 和回退

**Files:**
- Modify: `src/cutpoint_lab/video_exporter.py`
- Modify: `tests/test_smart_cut.py`
- Modify: `tests/test_export_acceleration.py`

- [x] 先写失败测试：默认 libx264 请求先尝试 smart-cut；smart-cut 失败只回退一次；
  显式硬件编码仍走旧路径；双重失败传播完整重编码错误。
- [x] 在 `_export_with_hardware_fallback` 外增加 smart-cut 分支，保持
  `export_video_plan` 参数表不变。
- [x] 加 `logging.getLogger(__name__)`，记录入口、选择、异常、回退和返回指标。
- [x] manifest 保留旧字段并追加 `export_method`、`fallback_from`、
  `reencoded_duration_ms`、`copied_duration_ms`。
- [x] 运行相关测试并确认 GREEN。

### Task 4: 合成 HEVC 集成测试与文档

**Files:**
- Modify: `tests/test_smart_cut.py`
- Modify: `docs/cli-usage.md`

- [x] 用软件 libx265 合成固定 open-GOP HEVC + AAC fixture。
- [x] 测试关键帧入点、hybrid 头体、短于 GOP、无区间内关键帧和多 range 混合。
- [x] 对输出执行完整解码，断言无 RPS/POC 错误、帧数和时长在一帧容差内。
- [x] 更新 CLI 导出速度说明、依赖和回退语义。

### Task 5: 真实素材验收与报告

**Files:**
- Create outside repository: `outputs/compare-20260725/variant-b.mp4`
- Create outside repository: `outputs/compare-20260725/variant-b.srt`
- Create outside repository: `outputs/compare-20260725/variant-b.md`

- [x] 独立运行完整 73 段导出并记录 wall time。
- [x] 用源/成片逐帧 PTS 和缩略帧签名逐段核对 73 个首尾边界。
- [x] 运行 `ffmpeg -v error -i variant-b.mp4 -f null -`。
- [x] 核对 codec、tag、体积、段数、重编码占比、有效 ranges 总时长、视频帧数和帧率。
- [x] 生成 SRT 和完整 Markdown 报告。

### Task 6: 交付验证和提交

**Files:**
- Review all changed files

- [x] 运行 `uv run pytest`，记录通过/跳过统计。
- [x] 独立子代理只读审查 spec compliance，再审查代码质量。
- [x] 修复所有高优问题并重跑受影响测试和真实验收。
- [x] 执行 `git diff --check`、`git status --short`。
- [x] `git add` 全部改动并提交；提交后确认工作树干净。
