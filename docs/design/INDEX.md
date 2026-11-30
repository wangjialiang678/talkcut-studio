# 全栈自研 AI 视频剪辑套件 — 设计文档总索引

> **定位**：`cutpoint_lab` / `pe` CLI 全栈自研视频剪辑与包装套件的单一权威架构与详细设计索引（100% 自研、零外部 Skill 依赖）。  
> **适用对象**：协作开发者、AI 编码代理（Wave 0–Wave N 并行交付）与系统架构审阅者。

---

## 一、三个自研 Skill 拓扑（零外部 Skill 依赖）

遵循 Agent Skills 开放标准（AAIF）与三正交原则（用户意图正交、AI 认知护栏方向相反、存在跨会话人工拍板闸门 HITL Gate），系统全部能力严格收敛为 **3 个自研 Skill**：

| 序号 | 自研 Skill | 认知范式（铁律） | 核心能力范围 | 核心交付物与人工闸门 |
|---|---|---|---|---|
| **1** | **`talkcut`** | **编辑态（保守忠实）**<br>绝不改写原口播一字，只删词/删句/重排 | 自动前置清洗（HDR→SDR / 提亮 / 去茶歇死区 / 音画同步 / 快捷转码压缩）、云/本地双模词级 ASR、多遍重读择优、10ms 死气压实、独立语义反审、48kHz PCM 微淡拼接 + `-16 LUFS` 静态响度 + 微加速 + 切点回检 | `edited.mp4`、`edited.srt`、`handoff.json`<br>**Gate 1**：轻量确认页 / Paper Edit Studio |
| **2** | **`video-polish`** | **导演态（主动审美创作）**<br>提炼章节/金句、保品牌一致、单遍无损合成 | 品牌配置与可见性防火墙、Track A 极速轻包装（Pillow+ASS 动态金色章节条与高亮字幕）、Track B 透明动效双后端（`rk` / Apache-2.0 HyperFrames）、三档横转竖导播切镜（`center` / `light-director` / `heavy-director`）、CC0 拟音与 BGM 侧链压低、macOS Vision 抠图三画幅封面、OTIO/FCPXML/剪映草稿导出、离线四态批次看板 | `final.mp4`、`covers/`、`nle/`、`index.html`、`polish_manifest.json`<br>**Gate 2**：`copy_sheet.md` 锁字<br>**Gate 3**：零服务离线 HTML 四态看板 |
| **3** | **`video-broll`** | **素材编导态（视觉外延检索）**<br>词级时间锁防抢拍、四源分流、防跑题防水印 | 本地私房空镜库（SQLite FTS5 + 团队挂载）、在线免版权多源并发检索（Pexels/Pixabay/Coverr/Unsplash）+ 双模 VLM 四维复审、Playwright 高 DPI 网页/终端实证取证、抽象图解卡、`cover/overlay/split` 人脸避让铺放 | `broll_plan.json`、归档素材、图解事件<br>**Gate B**：离线 Contact Sheet 静帧选片确认页 |

---

## 二、四层物理隔离架构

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
  • 仅 Python 3.11+ 标准库 + ffmpeg/ffprobe        • 9 个按需隔离插件：asr_local / visual_ass /
  • 唯一稳定门面 engine.py                           overlay_bridge / camera_cv / vision_cutout /
  • 共享基座：contracts.py / brand_profile.py /       sfx_engine / cover_engine / broll_engine /
             plugin_runner.py / studio-tokens.css     nle_export
  • AST 静态门禁：严禁 import torch/cv2/PIL/       • UV_PROJECT_ENVIRONMENT 外置 ~/.talkcut/cache/venvs/
    mlx/playwright/sherpa_onnx/numpy/OTIO          • 严格子进程三通道隔离（--in / --out / stdout NDJSON）
```

---

## 三、统一版本化契约总线（全部收口为 `talkcut.<name>/v1`）

Wave 0 共享基座已在 `src/cutpoint_lab/contracts.py`、`src/cutpoint_lab/brand_profile.py`、`src/cutpoint_lab/plugin_runner.py` 与 `src/cutpoint_lab/studio/` 落地：

| # | Schema 常量 (`contracts.py`) | Canonical 值 | 典型文件名 | 角色 |
|---|---|---|---|---|
| 1 | `SCHEMA_HANDOFF` | `talkcut.handoff/v1` | `handoff.json` | `talkcut` → 下游唯一真理源 |
| 2 | `SCHEMA_BRAND_PROFILE` | `talkcut.brand_profile/v1` | `~/.talkcut/brands/<name>.json` | 品牌视觉、安全区、默认引擎与文案门禁（零密钥） |
| 3 | `SCHEMA_OVERLAY_SPEC` | `talkcut.overlay_spec/v1` | `overlay_spec.json` | 双后端（`rk` / HyperFrames）引擎无关动效统一 DSL |
| 4 | `SCHEMA_BROLL_PLAN` | `talkcut.broll_plan/v1` | `broll_plan.json` | 空镜时间锁、四源候选、铺放几何与锁版契约 |
| 5 | `SCHEMA_SFX_PLAN` | `talkcut.sfx_plan/v1` | `sfx_plan.json` | 音效事件、尾音测算与 BGM 侧链压低方案 |
| 6 | `SCHEMA_POLISH_MANIFEST` | `talkcut.polish_manifest/v1` | `polish_manifest.json` | 终片、封面、NLE、看板与四态验收总账 |
| 7 | `SCHEMA_CAMERA_PLAN` | `talkcut.camera_plan/v1` | `camera_plan.json` | 三档构图与双人/多人导播切镜时间轴 |
| 8 | `SCHEMA_REVIEW_DECISIONS` | `talkcut.review_decisions/v1` | `review_decisions.json` | Gate 3 离线看板导出的人类终审回写契约 |

### 共享基座模块一览

- [contracts.py](../../src/cutpoint_lab/contracts.py)：8 个 Schema 常量与向后兼容别名归一化、原子写盘 `atomic_write_json`、确定性字节/文件 SHA-256、纯 stdlib 强校验 `validate_contract`、12 节点 DAG 阶段指纹 `compute_stage_fingerprint`。
- [brand_profile.py](../../src/cutpoint_lab/brand_profile.py)：内置默认 + 全局 + 项目 + CLI 多层深度合并、双层密钥防火墙（键名 + 值正则硬拦截）、`confirm=True` 原子写盘与 `0o600` 权限、按视觉/导播/音频等切片求哈希 `brand_slice_hash`。
- [plugin_runner.py](../../src/cutpoint_lab/plugin_runner.py)：`PluginExitCode` 标准化退出码、`uv run --project` 与外置 venv 隔离、白名单最小权限密钥注入、国内镜像默认配置、stdout NDJSON 实时进度消费与进程组超时强杀。
- [studio-tokens.css](../../src/cutpoint_lab/studio/static/studio-tokens.css) & [theme_assets.py](../../src/cutpoint_lab/studio/theme_assets.py)：Broadcast Editorial × Tactile Studio 双主题 CSS Token 真相源与 1.5px 线性 SVG 图标库（零外链 CDN，4 大界面共用）。

---

## 四、6 份详细设计文档索引

| 编号 | 文档链接 | 核心覆盖内容 |
|---|---|---|
| **01** | [01-contracts-and-platform.md](./01-contracts-and-platform.md) | 零外部依赖 Skill 拓扑、完整单仓目录树与四层隔离红线、全部版本化 JSON Schema、12 节点 SHA-256 增量缓存 DAG、`plugin_runner` 子进程协议与国内镜像、团队安装与 `pe doctor` |
| **02** | [02-skill-talkcut.md](./02-skill-talkcut.md) | `talkcut` 全流程：自动前置诊断清洗与快捷媒体运维、云/本地双模零 PyTorch ASR（MLX Qwen3 / Sherpa Paraformer + CAM++）、多遍重读择优、10ms 死气压实、独立语义反审员、48kHz PCM 声学母带 + 保音高微加速 + `handoff.json` 与切点回检 |
| **03** | [03-polish-motion-sfx-cover.md](./03-polish-motion-sfx-cover.md) | `video-polish` 视觉/声音/封面层：Track A Pillow+ASS 极速动态金色章节条与双行防溢屏字幕、Track B 双后端透明动效（`rk` / HyperFrames 稀疏窗口渲染）、自研 CC0 音效与 BGM 混音、macOS Vision 原生人像抠图与 3:4/4:3/16:9 三画幅封面 |
| **04** | [04-polish-orchestrator-camera-qa-nle.md](./04-polish-orchestrator-camera-qa-nle.md) | `video-polish` 总控编排与单遍 FFmpeg 复杂滤镜图、三档横转竖导播切镜（`center` / 纯 FFmpeg `light-director` / YuNet+Light-ASD `heavy-director`）、`camera_plan.json` 规范、Gate 2 `画面文字编订.md`、Gate 3 离线 HTML 四态看板与 OTIO/剪映 NLE 工程导出 |
| **05** | [05-skill-video-broll.md](./05-skill-video-broll.md) | `video-broll` 全流程：本地 SQLite FTS5 私房空镜库与飞轮沉淀、四源分流与英文动作词转译、免版权图库并发检索 + VLM 四维打分、Playwright 网页/终端实证取证、图解卡片、人脸避让铺放与 Contact Sheet 选片闸门 |
| **06** | [06-ui-ux-overhaul.md](./06-ui-ux-overhaul.md) | 全套 4 大交互界面视觉与交互重构：统一设计系统（`studio-tokens.css` 双主题 + SVG 图标）、Paper Edit Studio 三栏连续词级精剪台、TalkCut 轻量审核确认页、Gate 3 离线批次验收看板、空镜 Contact Sheet 选片页与 Playwright 验收标准 |
| **07** | [07-multicam-auto-director.md](./07-multicam-auto-director.md) | 物理 2–4 机位自动导播架构（`pe multicam`）：Layer 1 纯标准库 10 模块、三坐标系时基、`multicam_sync/v1` 与 `multicam_plan/v1` 扩展契约、`picture_locked` 防二次裁切守卫与堆叠 NLE 导出 |
| **08** | [08-v3-style-decoupling-and-lean-architecture.md](./08-v3-style-decoupling-and-lean-architecture.md) | v3 精简架构与「场景 × 风格 × 品牌」三维正交解耦：热插拔 Style Pack 规范、三抽屉蓝图、7 张 30s A/B 盲测实验卡、2 处底层执行断层修复与 Sprint 1 三波零重叠拆包 |
