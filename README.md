# TalkCut Studio

<div align="center">

**全栈自研、零外部依赖的 AI 视音频精剪、视觉包装与空镜编排套件**

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache%202.0-green.svg)](LICENSE)
[![Architecture: 4--Layer](https://img.shields.io/badge/architecture-4--layer%20isolated-orange.svg)](docs/design/INDEX.md)
[![Skills: Native 3](https://img.shields.io/badge/skills-talkcut%20%7C%20video--polish%20%7C%20video--broll-purple.svg)](skills/)

[快速开始](#-3-分钟快速上手) •
[核心架构](#-自研-skill-拓扑与架构) •
[能力亮点](#-核心能力亮点) •
[详细设计文档](docs/design/INDEX.md) •
[团队上手指南](docs/team-onboarding.md) •
[面向 AI 代理](AGENTS.md)

</div>

---

## 💡 产品定位

**TalkCut Studio** 是一套专为口播创作者、访谈播客录制者、课程讲师与视频后期团队打造的工业级视音频生产力工具。它彻底摒弃了繁重臃肿的传统非编套路，将**「文字精剪（Paper Edit）」**与**「视觉包装（Motion Polish）」**以及**「空镜素材外延（B-roll）」**统一在基于版本化契约的数据流之上。

- **100% 全栈自研**：零外部黑盒 Agent/Skill 依赖，完全遵循 Agent Skills 开放标准（AAIF）；
- **纯净四层物理隔离**：核心引擎仅依赖 Python 3.11+ 标准库与 FFmpeg，扩展计算全部由 `uv` 沙箱按需懒加载；
- **双模自适应 ASR**：既可享用云端高精度百炼大模型转写，亦能无 API Key 在 Apple Silicon / CPU 上离线私密飞奔。

---

## 🏛 自研 Skill 拓扑与架构

系统能力严格按三正交原则划分为 **3 个自研薄壳 Skill**，形成严密的生产闭环：

```mermaid
flowchart TD
    subgraph S1["1. talkcut (编辑态 · 保守忠实)"]
        A[原片视频/音频] --> B[前置诊断清洗<br>HDR转SDR / 提亮 / 死区粗砍]
        B --> C[双模词级 ASR<br>云端百炼 / 本地 MLX Qwen3 & Sherpa]
        C --> D[重读择优 & 10ms 压死气]
        D --> E[独立语义反审]
        E --> F[Gate 1 人工锁稿<br>Paper Edit Studio / 轻量确认页]
        F --> G[广电母带导出<br>48kHz PCM / -16 LUFS]
    end

    G --> H["talkcut.handoff/v1 (handoff.json)"]

    subgraph S3["3. video-broll (编导态 · 素材检索)"]
        H -.-> I[四源空镜分流]
        I --> J1[本地私房库<br>SQLite FTS5]
        I --> J2[免版权图库 API<br>Pexels / Pixabay / Coverr]
        I --> J3[Playwright 网页/终端取证]
        I --> J4[抽象图解卡片]
        J1 & J2 & J3 & J4 --> K[Gate B: Contact Sheet 选片锁版]
    end

    K --> L["talkcut.broll_plan/v1"]

    subgraph S2["2. video-polish (导演态 · 主动审美创作)"]
        H --> M[单遍 FFmpeg 复杂滤镜直出]
        L -.-> M
        M --> N1[Track A: 金色章节条 + 双行高亮字幕]
        M --> N2[Track B: rk / HyperFrames 透明动效]
        M --> N3[横转竖导播切镜: 纯FFmpeg / YuNet+Light-ASD]
        M --> N4[CC0 音效 & BGM 侧链压低]
        M --> N5[macOS Vision 抠图三画幅封面]
        M --> O[Gate 3: 零服务离线 HTML 批次看板]
        M --> P[OTIO / 剪映 6.0+ 草稿导出]
    end

    O --> Q[工业级交付成片 final.mp4]
```

---

## ✨ 核心能力亮点

### 1. 忠实编辑与广电级声学出口 (`talkcut`)
- **零改写铁律**：严守编辑态原则，只删词、删句、调序与压死气，绝不增字改字，绝不篡改原意；
- **全方位前置媒体运维**：全自动识别 iPhone Dolby Vision HDR 并无损映射 SDR（BT.709）、暗光自适应提亮、茶歇死区粗砍、外录麦与机位音画对齐；
- **自适应双模 ASR**：
  - **云端模式**：默认阿里云百炼 `qwen-audio-3.1-asr-flash-filetrans` 词级时间戳、置信度、说话人分离与云端热词；
  - **离线模式**：零 API Key 离线自动激活，Apple Silicon 原生 `mlx-qwen3-asr` 极速并行，Intel/Linux/Windows 稳健降级 `sherpa-paraformer`；
- **多遍重读择优与独立反审**：自动识别口播重录片段并智能择优，独立语义反审员实时阻断 8 类语义断章取义风险；
- **声学母带处理**：48kHz PCM 微淡拼接，静态 `-16 LUFS` 广电响度校准，`1.0×–1.5×` 保音高微加速与接缝防吃字回检。

### 2. 导演态视觉包装与导播切镜 (`video-polish`)
- **双轨视觉合成方案**：
  - **Track A 极速包装（10× 效率）**：Pillow 渐变基底 + ASS 原生动态金色章节进度条 + 像素测宽防溢屏双行高亮字幕，内置三端通用防遮挡安全区；
  - **Track B 透明动效双后端**：原生支持本机 Remotion (`rk`) 与全开源 Apache-2.0 `HyperFrames`，仅在必要区间执行稀疏渲染；
- **智能横转竖导播切镜**：
  - `center`：横屏居中 + 边缘虚化扩展；
  - `light-director`：固定机位纯 FFmpeg 嘴部活动差分切镜，20 秒级完成极速特写切换；
  - `heavy-director`：变机位/走动场景基于 YuNet 人脸检测 + Light-ASD 唇音多说话人智能追踪；
- **全套周边配套资产**：
  - 自研纯原生 CC0 拟音音效包，智能对齐转场与强调词，BGM 侧链自动避让语音；
  - macOS Vision 原生高精人像抠图，单次产出 3:4 (小红书)、4:3 (公众号)、16:9 (B站/横屏) 三画幅爆款封面；
  - 原生导出 OTIO 与剪映 6.0+ 草稿工程文件，保留时间线、音轨与标记便于二次微调。

### 3. 素材外延与私房空镜库 (`video-broll`)
- **四源分流检索**：本地私房库 → 免版权图库 (Pexels/Pixabay/Coverr/Unsplash) → Playwright 真实网页/终端录屏取证 → 抽象图解卡片；
- **词级硬时间锁防抢拍**：严格限制 `start_ms >= trigger_word.start_ms`，开场收尾保真人出镜；
- **本地私房空镜库飞轮**：基于 SQLite FTS5 本地全文索引与 SHA-256 去重，支持挂载团队共享 NAS，搜过的素材自动沉淀为团队私有资产。

### 4. 极致专业的人机交互界面
- **Paper Edit Studio**：Broadcast Editorial × Tactile Studio 双审美设计，三栏式词级切点微调台，支持鼠标拖拽接缝波形、毫秒级 Nudge 与实时接缝试听；
- **TalkCut 轻量审核确认页**：免依赖轻量 Web 服务，给团队非技术协作人员提供最直观的单句勾选与划线修改；
- **Gate 3 离线四态批次看板**：单个自包含 HTML 文件，零服务器运行，支持多成片并排试听、机器质检报告查看与终审决议一键回写。

---

## ⚡️ 3 分钟快速上手

### 步骤 1：安装环境依赖
```bash
# macOS
brew install ffmpeg uv

# Linux / Windows 详见 docs/team-onboarding.md
```

### 步骤 2：同步自研 Skill 与环境体检
```bash
# 1. 克隆代码并安装核心开发环境
git clone https://github.com/supermind-ai/talkcut-studio.git
cd talkcut-studio
uv sync

# 2. 同步 3 个自研 Skill 到本地环境
python3 scripts/sync_skills.py --mode link

# 3. 初始化全局配置与依赖健康检查
python3 scripts/pe.py doctor --init
```

### 步骤 3：配置或运行

#### 方式 A：无 Key 纯本地离线隐私模式 (零配置开箱即用)
```bash
# 直接对视频发起精剪（Apple Silicon 自动走 MLX，Intel/Linux 走 Sherpa）
python3 scripts/pe.py transcribe 访谈.mp4 --asr-mode local
python3 scripts/pe.py select <项目id> --brief "保留干货，去口癖重复" --redline
python3 scripts/pe.py review <项目id> --serve --open
python3 scripts/pe.py export <项目id>
```

#### 方式 B：有 Key 云端高精度模式
```bash
# 复制并配置百炼 Key
cp .env.example .env
# 编辑 .env 填入你的百炼 API Key
DASHSCOPE_API_KEY=your_dashscope_api_key_here

# 一条命令极速直出
python3 scripts/pe.py run 视频.mp4 --brief "保留精彩观点" --mode smartcut --redline --json
```

#### 方式 C：启动网页交互工作台
```bash
python3 scripts/studio_web.py --open
```

---

## 📚 详细文档导航

- 📘 [设计文档总索引 (docs/design/INDEX.md)](docs/design/INDEX.md) — 了解四层架构、12 节点增量缓存 DAG 与完整 JSON 契约规范。
- 👥 [团队协作上手指南 (docs/team-onboarding.md)](docs/team-onboarding.md) — 包含 Apple Silicon 与 Intel 详细调优、频道品牌定制与团队空镜 NAS 配置。
- 🤖 [AI 编码代理说明书 (AGENTS.md)](AGENTS.md) — 为 Codex、Claude Code 等代理定义严格的 Layer 1 零重依赖红线与执行规范。
- 🛠 [CLI 完整参数参考 (docs/cli-usage.md)](docs/cli-usage.md) — 查看全部 27 个子命令与参数速查表。

---

## 📄 开源许可

本项目遵循 [Apache-2.0 License](LICENSE)。系统内置音效资产均为 CC0 Public Domain 授权。
