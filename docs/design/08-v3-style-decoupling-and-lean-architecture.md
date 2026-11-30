# 08 · v3 精简架构决策与「场景 × 风格 × 品牌」三维正交解耦

> **定位**：基于标杆拆片、外包系列盲验、双引擎 M5 真机实测与双模型（Swarm vs Codex Astra High）对抗终审确立的 TalkCut Studio v3 演进规范。  
> **核心原则**：一期不因工程量阉割刚需功能，但坚决拒绝大一统紧耦合与低 ROI 伪精致；所有无标准答案的视听品味交由真实素材 30 秒盲测拍板。

---

## 一、系统边界与合流拓扑

| 能力域 | 物理归属 | 耦合协议 | 边界铁律 |
|---|---|---|---|
| **核心生产套件**（`talkcut` 含 `pe multicam` / `video-broll` / `video-polish` + 本地 Studio Web UI） | 本仓库单仓合流 | 共享内核 `engine.py` + 文件契约总线 + `base_sha256` 并发锁 | 复用既有 4 个闸门（Gate 1 / B / 2 / 3），绝不重写桌面端 NLE |
| **热插拔风格包**（Style Packs） | `~/.talkcut/style-packs/<pack_id>/`（仓库仅附只读内置种子包） | `talkcut.style_pack/v1` 纯声明式 JSON | 彻底抽离代码仓；新增风格 = 放入文件夹，零改引擎、零发版 |
| **标杆拆片上游**（`video-analyze`） | 全局独立上游 Skill（不入本仓生产 Skill 校验面） | `talkcut.analysis_report/v1` + 去身份风格包草稿 | 单向投喂，经人工审定转正才进入风格池，永不自动改项目 |

---

## 二、「场景 × 风格 × 品牌」三维正交解耦

原 `brand_profile.json` 混装了 4 类生命周期不同的配置，v3 彻底解耦（同时保持旧项目向后兼容读取）：

1. **轴 1 · Scene Format（场景形态）**：管物理输入拓扑与硬护栏（`solo-talking-head`、`multi-person-interview`、`keynote-clip`、`product-demo`、`story-vlog`）。例：多机位走 `pe multicam` 锁画幅；录屏禁人脸追踪防切 UI。
2. **轴 2 · Style Pack（热插拔风格包）**：平级 JSON + **最多 1 层 `opening / body` 段落覆盖**（零继承、零 DSL、不存审批态）。管视觉层次（顶黑压暗 `scrim_enabled` / 进度条 / 标题起显时机）、镜头运动倾向、声音美学（单曲 vs 分段多曲+干声窗、静态/侧链/宏观推乐、花字音效开关）与空镜铺放几何。
   - **Sprint 1 首发 3 套种子包**：`dense-knowledge-v2`（现有硬核口播默认）、`ceibs-cinema-restraint`（克制电影感访谈）、`supplier-talking-head-v1`（经 3 训+2 留出盲验校准的单人口播进阶风）。
3. **轴 3 · Brand Profile（品牌身份）**：只管账号名、人物履历真源（防名牌错字）、色板、字体、水印与禁词，一份配置全场景全风格复用。
4. **运行态归位**：`engines`（ASR/动效后端/VLM）归还 `~/.talkcut/runtime.json`。

### 单一确定性配置解析链路（产出带内容哈希的 `effective_plan`）
> **引擎安全保底 → Scene 物理护栏 → Style Pack 平级默认值 → Brand 品牌身份叠加 → 本项目 5 组人工微调 → 当前段落覆盖（仅 1 层 `opening/body`）**

---

## 三、三抽屉全功能蓝图

### 抽屉 1 · 永久砍掉的 8 项纯负资产（防复辟红线）
详见 [../decisions/LOG.md](../decisions/LOG.md)：包括默认全片重型扫描、跨引擎 100% 特性对等赛马、全量毛玻璃走浏览器整段重编码、把单样本比例写死成质量门禁、多级模板继承与冲突规则引擎、200 字段大表单/自造桌面 NLE、把产品政策混同物理定律、以及虚无的“高级感打分”。

### 抽屉 2 · Phase 1（Sprint 1）完整功能与 2 处底层执行断层修复
当前源码中存在 2 处真实执行断层，不先修通则上层切换风格只是纸面生效：
1. **断层 #1 · 音频双轨分裂**：`src/cutpoint_lab/polish/orchestrator.py` 主合成路径对有 BGM 音频硬编码了 `sidechaincompress`，而 `plugins/sfx_engine/mixer.py` 是另一套支持 `sc_enabled` 与 2-pass `ebur128` 复测的独立实现。→ **根治**：删除 `orchestrator` 平行侧链拼图，统一收口到 `sfx_engine`，升级 **`talkcut.sfx_plan/v2`**（支持 `bgm_segments[]` 分段换曲、`dry_windows[]` 纯干声窗、`gain_mode ∈ {static, sidechain, macro_swell}`、出口硬限幅 `<= -1.0 dBTP` 与自动 `1.2s` 淡出，兼容自动上转 `v1`），换歌 100% 命中 `-c:v copy` 秒出。
2. **断层 #2 · 顶黑渐变硬烘焙**：`plugins/visual_ass/plate.py` 在 `render_static_plate()` 中无条件调用 `render_gradient_layer()`。→ **根治**：拆出独立 `scrim_enabled`、`progress_bar_enabled`、`title_appear_section`（联动 FFmpeg `enable='gte(t,...)'`），补齐 9:16 像素级安全区硬锁（`x∈[0.05, 0.85], y∈[0.08, 0.78]`）与横屏空镜 `y=0.600` 模糊自填充。
3. **Studio Gate 2 轻量升级**：复用既有 Gate 2 页面补齐「带当前人声 5 秒混听 BGM」、独立 `bgm_confirm_sha256`（换歌不伤已锁文案）、5 组人话微调开关、30 秒代表窗极速预演与 `base_sha256` 乐观并发锁。

### 抽屉 3 · Phase 2 盲测实验池（7 张 30 秒单变量 A/B 实验卡）
在固定黄金测试片上每次只改 1 个变量，传手机按真实观看距离盲测拍板，赢家写回对应风格包：
1. `EXP-01`：静态铺底 + 干声窗 vs 动态侧链
2. `EXP-02`：极简无压暗顶标 vs 金色章节进度条
3. `EXP-03`：克制 `1.08×` 跳切微推 vs 纯硬切 vs 空镜遮缝
4. `EXP-04`：开场高能 / 正文零花字音效 vs 全片轻 SFX
5. `EXP-05`：半透明底板 vs FFmpeg 局部模糊 vs 局部浏览器真毛玻璃
6. `EXP-06`：竖屏插横屏空镜几何（居中 `y=0.600` 模糊自填充 vs 满裁 vs 浮卡）
7. `EXP-07`：多机位快切 vs 0.8s 防抖 + 倾听反应镜

---

## 四、Sprint 1 三波零文件重叠并行拆包规范

| 波次与泳道 | 独占文件白名单 | 验收标准 |
|---|---|---|
| **Wave 1-A · 契约底座** | `src/cutpoint_lab/contracts.py`、`tests/test_contracts_v3.py` | 新增 `style_pack/v1`、`analysis_report/v1`、`sfx_plan/v2`（含 `v1→v2` 上转），保持 `ALL_SCHEMAS` 兼容 |
| **Wave 1-B · 风格加载器** | `src/cutpoint_lab/style_pack.py`、`src/cutpoint_lab/style_packs_builtin/`、`tests/test_style_pack.py` | 热扫 `~/.talkcut/style-packs/` + 3 种子包 + 纯函数解析产出 `effective_plan` |
| **Wave 2-A · 音频收口** | `plugins/sfx_engine/{mixer,planner,worker}.py`、`plugins/nle_export/`、`tests/test_sfx_engine_v2.py` | 支持分段 BGM、干声窗、`static/sidechain/macro_swell`、`preview-5s`、`TP <= -1.0 dBTP` |
| **Wave 2-B · 视觉解绑** | `plugins/visual_ass/{plate,ass_builder,worker}.py`、`tests/test_visual_ass_v3.py` | `scrim_enabled=False` 顶部非文字像素 `alpha==0`，安全区越界硬拦 |
| **Wave 3-A · 编排合流** | `src/cutpoint_lab/polish/orchestrator.py`、`src/cutpoint_lab/cli.py`、`scripts/pe.py`、`tests/test_polish_v3_dual_style.py` | 同一素材跑出双风格一秒可辨，换 BGM 命中 `-c:v copy` 秒出 |
| **Wave 3-B · Studio Gate 2** | `src/cutpoint_lab/studio/server.py`、`src/cutpoint_lab/studio/static/*`、`tests/test_studio_gate2_bgm.py` | 同页 5s 带人声混听 BGM、独立确认哈希不伤文案锁、过期 `base_sha256` 返 `409` |
