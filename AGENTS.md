# AGENTS.md — AI 编码代理架构与协作指南

> 本文件供 Codex / Claude Code / Antigravity 等 AI 编程代理自动加载与执行任务。人类开发者请直接参阅 [README.md](README.md) 与 [docs/design/INDEX.md](docs/design/INDEX.md)。  
> **新会话开工必读四层交棒入口**：[当前进展与起手单](docs/roadmap/current-status.md) ｜ [架构决策与防复辟日志](docs/decisions/LOG.md) ｜ [实证踩坑手册](docs/pitfalls.md) ｜ [测试素材规范](docs/test-corpus.md)

---

## 一、系统定位与认知范式

**TalkCut Studio** 是全栈自研、**零外部 Skill 依赖**的 AI 视音频精剪、视觉包装与素材外延套件。系统由三个核心自研 Skill 拓扑组成，对应严格的认知边界与铁律：

| 自研 Skill | 认知态 | 核心规则（铁律） | 产出物与人工闸门 |
|---|---|---|---|
| **`talkcut`** | **编辑态（保守忠实）** | **绝不改写、润色或增造原话一字**。只删词、删句、调序、压死气。 | `edited.mp4`, `edited.srt`, `handoff.json` (v1)<br>**Gate 1**：轻量确认页 / Paper Edit Studio |
| **`video-polish`** | **导演态（主动审美）** | **绝不篡改底片口播**。单遍 FFmpeg 无损合成，Gate 2 必先出 `画面文字编订.md` 锁字，Gate 3 四态看板绝不替人勾选。 | `final.mp4`, `covers/`, `nle/`, `index.html`<br>**Gate 2**：文案编订锁版<br>**Gate 3**：离线 HTML 四态验收看板 |
| **`video-broll`** | **编导态（视觉外延）** | **本地私房库优先，严格锁死触发词时间戳**（`start_ms >= trigger_word.start_ms` 绝不抢拍）。 | `broll_plan.json`, 锁版素材<br>**Gate B**：Contact Sheet 静帧选片确认 |

---

## 二、四层物理隔离架构（硬红线）

为确保核心极速轻量与各模块独立可演进，仓库遵循严格的四层隔离架构：

```text
Layer 4 · 极薄 Agent Skill 认知壳 (skills/{talkcut,video-polish,video-broll}/)
          └─ SKILL.md <= 180 行 + 统一 scripts/pe.sh + references/*.md
                      │  统一 pe CLI (--json)
                      ▼
Layer 3 · 版本化文件契约总线 + 12 节点 SHA-256 增量缓存 DAG
          └─ 全局态 ~/.talkcut/{config.json,runtime.json,brands/,broll-library/,cache/}
          └─ 项目态 <workspace>/<project_id>/cuts/<cut>/ (8 份 talkcut.<name>/v1 JSON)
                      │
          ┌───────────┴───────────────────────────────┐
          ▼                                           ▼
Layer 1 · 纯净零重依赖内核 (src/cutpoint_lab/)  Layer 2 · uv 隔离按需插件池 (plugins/*/)
  • 仅 Python 3.11+ 标准库 + ffmpeg/ffprobe        • 10 个按需独立插件目录
  • 唯一稳定门面 engine.py                           • UV_PROJECT_ENVIRONMENT 外置隔离
  • AST 静态门禁：严禁引入重第三方依赖               • 严格子进程三通道（--in / --out / stdout NDJSON）
```

### 🛑 Layer 1 零重依赖红线（AST 静态门禁强校验）
- **`src/cutpoint_lab/` 严禁直接或间接 import 以下任何重量级依赖**：
  `torch`, `cv2` (opencv-python), `PIL` (Pillow), `mlx`, `playwright`, `sherpa_onnx`, `numpy`, `opentimelineio` (OTIO), `soundfile`, `df` (DeepFilterNet)。
- 内核仅允许使用 **Python 3.11+ 标准库** + 系统 `ffmpeg`/`ffprobe`。
- 凡需要上述计算、图像分析、动效渲染或工程导出的逻辑，必须且只能下沉至 **Layer 2 (`plugins/`)**，通过 `src/cutpoint_lab/plugin_runner.py` 发起独立的 `uv run --project` 子进程调用。

---

## 三、Layer 2：10 个独立沙箱插件一览

每个插件均拥有独立的 `pyproject.toml`，通过 `uv` 隔离管理环境依赖，按需懒加载并缓存至 `~/.talkcut/cache/venvs/`：

| 插件目录 (`plugins/`) | 职责范围 | 运行依赖与外设契约 |
|---|---|---|
| `asr_local/` | 本机离线 ASR 双模转写（Apple Silicon MLX Qwen3 / 跨平台 Sherpa Paraformer） | mlx / sherpa-onnx / numpy / soundfile |
| `visual_ass/` | Track A 极速包装（金色章节进度条、像素测宽防溢屏双行高亮字幕） | Pillow (PIL) |
| `overlay_bridge/` | Track B 稀疏窗口透明动效双后端渲染器 | Remotion (`rk`) / Apache-2.0 `HyperFrames` |
| `camera_cv/` | 横转竖双人访谈智能导播切镜（纯 FFmpeg / YuNet + Light-ASD 唇音检测） | opencv-python / onnxruntime / numpy |
| `vision_cutout/` | 多平台三画幅封面主角高精度人像抠图 | macOS Vision.framework / Swift 原生桥接 |
| `sfx_engine/` | CC0 拟音音效匹配、尾音对齐与 BGM 侧链自动压低 | 标准库 + 内置 CC0 WAV 资产 |
| `cover_engine/` | 3:4 / 4:3 / 16:9 三画幅封面排版生成与图文合成 | Pillow (PIL) |
| `broll_engine/` | 本地 SQLite FTS5 空镜库打标检索、免版权 API 检索与 Playwright 网页实证 | sqlite3 / httpx / playwright |
| `nle_export/` | 导出可二次精修的非编工程文件 | OpenTimelineIO / 剪映草稿规范 (JianYing Draft) |
| `audio_enhance/` | 可选人声降噪，导出默认关闭，支持底噪评估与自动降级 | DeepFilterNet3 / ClearerVoice / Resemble Enhance 隔离运行，FFmpeg 降级 |

---

## 四、统一版本化契约总线 (`talkcut.<name>/v1`)

所有模块间通信与数据落地均通过强校验的 JSON Schema 契约（定义于 `src/cutpoint_lab/contracts.py`）：

1. `talkcut.handoff/v1` (`handoff.json`)：精剪结果、词级时间戳、原片元信息，下游流水线的唯一真理源。
2. `talkcut.brand_profile/v1` (`brands/<name>.json`)：品牌视觉体系、安全区与文字门禁规范（**零密钥防火墙保护**）。
3. `talkcut.overlay_spec/v1` (`overlay_spec.json`)：双后端统一动效 DSL。
4. `talkcut.broll_plan/v1` (`broll_plan.json`)：空镜时间轴、防抢拍锁定与四源铺放契约。
5. `talkcut.sfx_plan/v1` (`sfx_plan.json`)：音效排布、事件点与 BGM 侧链参数。
6. `talkcut.camera_plan/v1` (`camera_plan.json`)：智能导播镜头切换时间轴。
7. `talkcut.polish_manifest/v1` (`polish_manifest.json`)：最终渲染产物、封面、NLE 工程与验收总账。
8. `talkcut.review_decisions/v1` (`review_decisions.json`)：Gate 3 离线看板终审人类裁决回写契约。
9. `talkcut.multicam_sync/v1` (`multicam_sync.json`)：物理多机位扩展契约，记录音频漂移同步、分卷拼接与拓扑信息（`MULTICAM_SCHEMAS`）。
10. `talkcut.multicam_plan/v1` (`multicam_plan.json`)：物理多机位扩展契约，记录三坐标系导播切镜决策、隐私红区与 `picture_locked` 防二次裁切守卫（`MULTICAM_SCHEMAS`）。

---

## 五、CLI 命令与自动化调用约定

### 1. 统一统一入口与命令结构
推荐通过 `python3 scripts/pe.py <子命令>` 或全局命令 `pe` 调用：

```bash
# 1. 环境体检与初始化
pe doctor --init --json

# 2. talkcut 核心精剪与物理多机位导播
pe transcribe <video.mp4> --asr-mode auto --json
pe select <project_id> --brief "保留干货，去口癖重复" --redline --json
pe semantic-review <project_id> --json
pe review <project_id> --serve --open
pe export <project_id> --json
pe multicam sync <project_id> --angles ... --topology auto --json
pe multicam plan <project_id> --json
pe multicam render <project_id> --export-nle fcpxml,jianying --json

# 3. video-broll 空镜编排
pe broll plan <project_id> --density balanced --json
pe broll review <project_id> --open
pe broll lock <project_id> --json

# 4. video-polish 视觉导演与渲染交付
pe polish init <project_id> --aspect 9:16 --json
pe polish copy-sheet <project_id> --json
pe polish render <project_id> --json
pe polish dashboard <project_id> --open
```

### 2. 输出与退出码规范
- **`--json` 参数**：stdout **仅且必须** 输出标准 JSON manifest；所有人类阅读日志、警告与进度一律打入 `stderr`。
- **进程退出码**：
  - `0`：成功执行完毕；
  - `1`：一般业务或参数校验错误；
  - `2`：外部依赖缺失（如缺失 ffmpeg/uv）；
  - `3`：安全区或品牌规范硬拦截；
  - `4`：契约 Schema 校验失败。

---

## 六、开发规范与提交前强门禁

在完成代码修改后，**必须在提交前执行以下命令并通过 100% 验收**：

```bash
# 1. 校验 3 个自研 Skill 规范（行数 <= 180、无绝对路径、无死链、frontmatter 合规）
python3 scripts/sync_skills.py --validate

# 2. 运行完整单元测试与集成测试套件（含 AST 零重依赖门禁校验）
uv run scripts/run_tests.py
```

### 协作铁律
- **绝不将真实密钥写入代码或任何文档**；敏感配置仅读取环境变量或本地未提交的 `.env`。
- 绝不在代码或提交信息中留下个人机器绝对路径。
- 保持中文注释规范、首行声明 `from __future__ import annotations`。
