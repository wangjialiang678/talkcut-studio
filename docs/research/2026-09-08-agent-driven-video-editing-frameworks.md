---
title: Agent 驱动的 AI 视频剪辑框架调研
date: 2026-09-08
status: active
scene: W1 方案发现
freshness: 2026-09-08 实时搜索（GitHub Search API + README 逐仓核实）
---

# Agent 驱动的 AI 视频剪辑框架调研

## 结论摘要

1. **"agent 驱动剪辑"在 2026 年已成为独立赛道**，且主流接入形态收敛为三种：**Agent Skills（SKILL.md）**（hyperframes / video-use / open-edit / diffusionstudio）、**MCP server**（OpenChatCut / ChatCut 官方插件 / short-video-maker）、**纯 CLI**（video-use 的 ffmpeg helpers / OpenCreator 直接拿 Codex CLI 当执行引擎）。
2. **与 cutpoint_lab 思路最接近的是 browser-use/video-use**（24.4k★，MIT）：转写打包成 ~12KB 文本作为 LLM 的"阅读视图"→ LLM 产出 EDL → ffmpeg 渲染 → 每个剪切点自评。差异在于它强依赖 ElevenLabs 付费转写、无持久时间线工程；cutpoint_lab 的本地转写 + 可编辑工程是明确的差异化点。
3. **hyperframes**（HeyGen 官方，46.9k★）验证了"HTML/代码即时间线"路线，但定位是**生成 motion graphics**，不做访谈选段，与 cutpoint_lab 互补而非竞争。**ChatCut** 是闭源云产品，agent 通过托管 MCP 端点接入，本地无法复用。
4. **借鉴价值最高的单点**：video-use 的 12 条制作硬规则（词边界剪辑、30ms 音频淡入淡出、`-c copy` 无损拼接、转写缓存、字幕最后叠加）和"渲染后自评循环"——这些是所有同类项目都在解决的工程正确性问题，可直接对照检查 cutpoint_lab 的导出链路。

## 参考锚点项目查证

### ChatCut — 查证结果

- **官方仓库**：[ChatCut-Inc/agent-plugin](https://github.com/ChatCut-Inc/agent-plugin)（857★，2026-09-08 仍在更新，README 未标注 license → **已核实**）
- ChatCut 本体是**闭源商业云产品**（chatcut.io），没有开源编辑器本体。agent 驱动方式：官方插件（Codex plugin + Claude Code plugin）连接托管 MCP 端点 `https://api.chatcut.io/api/external-mcp/mcp`，需 ChatCut 账号登录。
- 插件能力：导入媒体、改时间线、动效图形、生成素材、转写、加字幕、导出、在编辑器中验证改动（来源：README）。
- **第三方开源复刻**：[0xsline/OpenChatCut](https://github.com/0xsline/OpenChatCut)（1,643★，AGPL-3.0，Electron + Remotion，内置 agent 与外部 MCP agent 共享同一套编辑工具，词级转写、文本化剪辑、停顿处理、FCPXML 导出）——README 自述"独立开源，与商业 ChatCut 无关联"→ **已核实**。

### HyperFrames — 查证结果

- **官方仓库**：[heygen-com/hyperframes](https://github.com/heygen-com/hyperframes)（46,889★，2026-09-08 更新，Apache-2.0，npm 包 `hyperframes`，Node 22+ / FFmpeg）→ **已核实**
- 架构："Write HTML. Render video. Built for agents." HTML/CSS/媒体/可 seek 动画 → **确定性 MP4**。agent 介入：`npx skills add heygen-com/hyperframes` 安装 20 个 skills（`/hyperframes` 路由 + 创建工作流 + 领域技能），skills 教 agent 写合规 HTML，再用 CLI（`init/lint/check/snapshot/preview/render`，支持云渲染和 Lambda 渲染）出片。另有 Codex 插件包。
- 定位：产品介绍、PR→视频、口播包装（lower-thirds、嵌入字幕）、动效短片。**不做访谈粗剪/选段**。`/media-use` 领域技能含转写与打轴能力，`/talking-head-recut`、`/embedded-captions` 可给已有成片做包装。
- 生态：出现了大量第三方 skills/模板仓库（如 geekjourneyx/hyperframes-motion-director 433★、Endless1936/cut-motion 126★ 把 ChatCut 式口播剪辑流程与 HyperFrames 字幕结合）。

## 候选项目详表

标注说明：「已核实」= 打开了仓库 README/LICENSE 确认；「推测」= 仅依据搜索结果描述。

| # | 项目 | Stars | 更新 | License | agent 介入方式 | 转写/选段 | 核实状态 |
|---|------|-------|------|---------|----------------|-----------|----------|
| 1 | [browser-use/video-use](https://github.com/browser-use/video-use) | 24,384 | 2026-08-30 | MIT（LICENSE 已核） | SKILL.md + Python/ffmpeg helpers，任意有 shell 的 agent | ✅ 词级转写（ElevenLabs Scribe）+ 填充词/停顿选段 | 已核实 |
| 2 | [krillinai/OpenCreator](https://github.com/krillinai/OpenCreator) | 11,362 | 2026-09-08 | Apache-2.0 | **Codex CLI 作为执行引擎** + 本地 Runtime + 视觉 workspace + Desktop | 视频翻译/下载/字幕等创作工具集 | 已核实 |
| 3 | [FireRedTeam/FireRed-OpenStoryline](https://github.com/FireRedTeam/FireRed-OpenStoryline) | 3,377 | 2026-07-31 | Apache-2.0 | 对话式 + Claude Code/OpenClaw skills；ASR 粗剪去口水词 | ✅ ASR 粗剪（2026-03 加入） | 已核实 |
| 4 | [luoluoluo22/jianying-editor-skill](https://github.com/luoluoluo22/jianying-editor-skill) | 2,963 | 2026-06-12 | MIT（LICENSE 已核） | Skill 驱动剪映专业版草稿工程（Windows 优先） | 字幕/配音/解说分镜，无词级选段 | 已核实 |
| 5 | [diffusionstudio/editor](https://github.com/diffusionstudio/editor) | 2,567 | 2026-09-06 | MPL-2.0（LICENSE 已核） | **代码即时间线**：SolidJS 模块为文档源，`dapi` CLI 驱动桌面 app（macOS AS），`npx skills add diffusionstudio/skills` | 剪辑/去填充词/字幕/视频理解（摘要、按时间戳找引句） | 已核实 |
| 6 | [0xsline/OpenChatCut](https://github.com/0xsline/OpenChatCut) | 1,643 | 2026-09-08 | AGPL-3.0 | Electron 编辑器 + MCP + 内置 agent 共写真实工程 | ✅ 词级转写、text-based cuts、停顿处理 | 已核实 |
| 7 | [gyoridavid/short-video-maker](https://github.com/gyoridavid/short-video-maker) | 1,334 | 2025-06-21 | MIT（LICENSE 已核） | MCP + REST server（n8n 等编排） | ❌ 文本→TTS+字幕+背景视频合成 | 已核实 |
| 8 | [pireel/pireel](https://github.com/pireel/pireel) | 1,169 | 2026-09-07 | AGPL-3.0（agent 插件 Apache-2.0） | Web Studio（canvas/timeline）+ `npx skills add pireel/pireel-agent` | 口播节奏清理、长视频切条 | 已核实 |
| 9 | [GVCLab/CutClaw](https://github.com/GVCLab/CutClaw) | 971 | 2026-04-17 | 未确认（README/LICENSE 均无明确标注） | 学术 multi-agent pipeline：结构化 caption→`shot_plan`→`shot_point` 选时间戳→质检→渲染（LiteLLM） | ✅ 小时长素材选段 + 音乐节拍同步（arXiv 2603.29664）；MCP 在 roadmap 未实现 | 已核实 |
| 10 | [ChatCut-Inc/agent-plugin](https://github.com/ChatCut-Inc/agent-plugin) | 857 | 2026-09-08 | 未标注 | 托管 MCP（云）+ Codex/Claude 插件 | ✅ 云端转写 | 已核实 |
| 11 | [MartinDelophy/ai-video-editor](https://github.com/MartinDelophy/ai-video-editor)（Timeline Studio） | 792 | 2026-09-08 | MIT | 浏览器编辑器 + **Skill/CLI/MCP 三通道**，`.timeline` 便携工程 | Whisper 字幕 | 已核实 |
| 12 | [veedstudio/open-edit](https://github.com/veedstudio/open-edit) | 488 | 2026-09-03 | Apache-2.0（HTML 渲染器闭源免费） | **无 GUI、无 timeline 的纯 pipeline**，skills + AGENTS.md，Claude Code/Codex/Gemini | ✅ 转写可选 VEED 云或 **WhisperX 本地** | 已核实 |
| 13 | [heygen-com/hyperframes](https://github.com/heygen-com/hyperframes) | 46,889 | 2026-09-08 | Apache-2.0 | CLI + 20 skills + Codex 插件 | 包装性字幕/口播包装，不做选段 | 已核实（锚点） |
| 14 | [diffusionstudio/agent](https://github.com/diffusionstudio/agent) | 288 | 2025-02-10 | 未确认 | 旧版 Python agent（smolagents + 文档向量检索），MCP 是 TODO | ❌ | 已核实，**已停滞，被 editor 取代** |

筛掉的纯 GUI 项目：旧调研覆盖的 OpenCut/Kdenlive/Shotcut 等未再纳入；本轮候选中 open-ribbi/velocut（浏览器 WASM 引擎，无 agent 接口证据）未深挖。

## 与 cutpoint_lab 的对比

cutpoint_lab = 转写字幕 → AI 选段 → 导出成片，CLI 入口供 AI 驱动。对照结论：

| 维度 | cutpoint_lab 现状 | 竞品主流做法 | 差异判断 |
|------|-------------------|--------------|----------|
| 转写 | 本地转写（Whisper 系） | video-use 用 ElevenLabs 付费云转写（禁用本地 Whisper，因 Whisper 会规范化口癖词）；open-edit 支持 WhisperX 本地 | ✅ 本地转写是成本优势；但需验证口癖词（"嗯/呃"）的时间戳精度——这是选段质量的关键 |
| 上下文设计 | 转写字幕 | video-use 把全部素材压成 ~12KB `takes_packed.md` + 决策点按需出 filmstrip PNG（对标 browser-use 的"DOM 而非截图"） | 🟡 值得对照审视自己的转写表示是否 token 高效 |
| 选段产物 | 自有时间线 | video-use 产出 EDL；CutClaw 拆成 `shot_plan`（叙事规划）与 `shot_point`（精确时间戳）两阶段 | 🟡 两阶段分离 + 渲染前质检可借鉴 |
| 工程持久性 | 可编辑工程 | video-use 只有 `project.md` 会话记忆，无真实时间线工程；OpenChatCut/Pireel 强调"agent 写真实工程，人可继续编辑" | ✅ 若 cutpoint_lab 工程可回写/可二次编辑，是相对 video-use 的优势 |
| 正确性保障 | 导出链路 | video-use 12 条硬规则 + 渲染后自评循环（最多 3 轮） | 🟡 直接对照检查：30ms 剪切点音频淡入淡出、词边界剪辑、`-c copy` 拼接、字幕最后叠加、转写缓存 |
| agent 接口 | CLI 入口 | skills（最普遍）、MCP（GUI 混合型偏好）、CLI | 🔵 CLI + 补一份 SKILL.md 是最低成本增强 |
| 渲染 | 自有导出 | ffmpeg 为主流；hyperframes/open-edit 用 HTML 渲染器做动效叠加 | 🔵 需要动效时可外挂 hyperframes |

## 复用策略

### 🟢 直接用
- 无需引入整个框架；cutpoint_lab 自有链路完整。若未来要做**动效包装/片头/数据图表叠加**，直接 `npx hyperframes` + skills（Apache-2.0，Node/FFmpeg，本地渲染免费）。
- 需要给"视频转短视频/分发"场景加 MCP 入口时，short-video-maker（MIT）是现成的 MCP server 参考实现。

### 🟡 借鉴
- **video-use 的 12 条制作硬规则**（SKILL.md）：词边界剪辑、30ms 淡入淡出、无损拼接、字幕最后叠加、转写缓存等——逐条对照 cutpoint_lab 导出链路补齐。
- **video-use 的上下文压缩**：转写打包成紧凑文本 + 只在模糊决策点渲染 filmstrip PNG，控制 LLM token 成本。
- **video-use 的自评循环**：渲染后对每个剪切点做程序化检查（画面跳变/爆音/字幕遮挡），失败自动修复，上限 3 轮。
- **CutClaw 的 shot_plan / shot_point 分离**：叙事规划与时间戳选择解耦，便于人工审核中间产物。
- **OpenChatCut 的 MCP 工具面**：agent 与人共享同一套编辑工具、编辑写入真实工程的接口设计。
- **video-use 的转写选型教训**：本地 Whisper 若规范化掉口癖词会破坏选段目标，需确认所用转写引擎保留逐字输出。

### 🔵 参考
- 各家 agent 接入形态对比：skills 是 2026 年事实标准（安装即用、agent 无关）；MCP 适合需要状态会话/双向验证的场景（ChatCut 官方、OpenChatCut、Timeline Studio）；纯 CLI 最简单但对 agent 的"可发现性"最差——给 cutpoint_lab 加一份 SKILL.md + AGENTS.md 是低成本高收益。
- veedstudio/open-edit 的"无 GUI、无 timeline、纯 pipeline"产品形态与 cutpoint_lab 定位最像，可跟踪其 skill 设计（Apache-2.0，但渲染器闭源）。

## 不确定项与推测

1. **CutClaw 与 ChatCut-Inc/agent-plugin 的 license 未确认**（LICENSE 文件拉取为空、README 无标注）；CutClaw 若无明确 license，代码不可复用，仅论文思路可借鉴。
2. **diffusionstudio/editor 的 headless 模式**（README 提到 "A headless mode is available too"）具体形态未核实，其桌面 app 仅 macOS Apple Silicon。
3. **OpenCreator 的 agent 驱动深度**：README 明确"Codex CLI 作为执行引擎"，但 Creator 工具与 agent 的耦合程度（能否脱离其 Desktop 纯 CLI 使用）**推测**有限制，未实测。
4. video-use star 数在不同来源间有滞后（11k→14k→20.5k→24.4k，项目 2026-04 发布后快速增长）；本报告以 2026-09-08 API 查询值 24,384 为准。
5. hyperframes 与 Remotion 的关系：官方提供 `/remotion-to-hyperframes` 迁移 skill，两者是竞品关系而非依赖关系（已核实 README）；Remotion 本身 license 为双许可（公司规模限制），本次未深挖。

## 参考来源

- GitHub API / raw 检索与仓库 README、LICENSE（2026-09-08，经代理）：
  - https://github.com/ChatCut-Inc/agent-plugin
  - https://github.com/heygen-com/hyperframes
  - https://github.com/0xsline/OpenChatCut
  - https://github.com/browser-use/video-use
  - https://github.com/krillinai/OpenCreator
  - https://github.com/FireRedTeam/FireRed-OpenStoryline
  - https://github.com/luoluoluo22/jianying-editor-skill
  - https://github.com/diffusionstudio/editor · https://github.com/diffusionstudio/agent
  - https://github.com/gyoridavid/short-video-maker
  - https://github.com/pireel/pireel
  - https://github.com/GVCLab/CutClaw
  - https://github.com/MartinDelophy/ai-video-editor
  - https://github.com/veedstudio/open-edit
- 中文报道（video-use 架构与 12 条硬规则交叉验证）：
  - 腾讯网《用 Claude Code 剪视频，自动去口癖、加字幕、调色，完全免费开源》 https://new.qq.com/rain/a/20260420A08K7R00
  - 「每日开源」第 078 期（video-use MIT 协议、12 硬规则全文）
- CutClaw 论文：arXiv 2603.29664
- 旧调研（GUI 剪辑器，本轮未重复）：`2026-07-09-open-source-video-editor-ui-projects.md`
