# 关键架构与产品决策日志 (Decision Log)

> **维护纪律**：只追加、不删改历史条目；用于防止跨会话迭代时推翻已拍板边界或复辟已否决的过度设计。

---

## 2026-11-30 · TalkCut Studio v2 → v3 合流与防过度设计拍板

### 一、明确拍板项（Must Keep）
1. **零外部 Skill 依赖 + 单仓核心生产**：`talkcut`（含 `pe multicam`）、`video-broll`、`video-polish` 与本地 Studio Web UI 全部收口在本仓，不另起多机位抢词 Skill；`video-analyze` 永远做独立全局上游 Skill，单向输出报告与去身份风格包草稿。
2. **「场景 × 风格 × 品牌」三维正交解耦**：Style Pack 彻底抽离代码仓（存于 `~/.talkcut/style-packs/<pack_id>/`），新增风格零改引擎；`brand_profile` 仅保留身份/色板/字体/水印/禁词（向后兼容旧文件）；本机运行态 `engines` 归还 `~/.talkcut/runtime.json`。
3. **最小契约面演进**：v3 仅新增 `talkcut.style_pack/v1`、`talkcut.analysis_report/v1`，升级 `talkcut.sfx_plan/v2`（兼容自动上转 `v1`），其余既有 8+2 契约全部复用。
4. **复用既有 4 闸门，不增第 5 闸门**：BGM 人耳确认直接并入既有 Gate 2 同页（「带当前人声 5 秒混听」），文案与选曲各自独立哈希锁（换歌不伤已锁文案，且命中 `-c:v copy` 秒出）。
5. **人机协同北极星**：AI 稳稳交付 80–85 分且零低级错误底盘，通过 7 轨剪映/达芬奇工程供人类 10 分钟冲 95 分；北极星是 3–5 分钟口播人工总耗时 `<= 10–12 分钟`。
6. **双模离线与公仓零隐私**：ASR 默认云端 + 本机零 PyTorch 离线双模；公开仓库严禁任何真实密钥、个人机器绝对路径与私有隐私数据。

### 二、明确否决项（防复辟红线 —— 严禁重新引入）
| # | 严禁复辟项 | 否决理由 | 正确替代 |
|---|---|---|---|
| 1 | **多级模板继承（`A extends B extends C`）、风格 DSL、互斥冲突规则引擎** | 排查生效层极痛苦，且提前封死合法组合（如多曲+轻侧链） | 平级 JSON + 仅 1 层 `opening/body` 覆盖 + 物理真冲突硬拦 |
| 2 | **拆解时默认全片跑逐帧 VLM / 高密 OCR / 全量光流 / 全片音源分离** | 谈话片 90% 重复画面，拖慢 5–10× 且不改剪辑决策 | 粗地图（<30s）→ 导演列疑点 → 按需局部取证 |
| 3 | **强迫 Remotion 与 HyperFrames 100% 特性对等或自动赛马** | 共用 Chromium 肉眼无差，跨 React/GSAP 抽象维护成本翻倍 | 共同抽象止于 6 元组；默认 `rk`，创意/≥4 人商用切 HyperFrames |
| 4 | **毛玻璃卡片默认全走浏览器整段重编码内合成** | 耗时暴涨且大多数镜头肉眼近无差 | 按场景三选一（半透明底板 / FFmpeg 局部模糊 / 少数特写 4–6s 局部内合成） |
| 5 | **把单条标杆的统计比例写死成全站质量门禁**（如 23.9% 空镜 / 19% 断乐） | `n=1` 样本观察不是普适真理 | 只记入 `observations`，迁移规则严禁带绝对秒数 |
| 6 | **自动展开 200 字段大表单 / 打包 Tauri-Electron / 自造桌面 NLE 时间轴** | 认知过载 + 重复造轮子 | Studio 严格 3 层披露（快速开始 / 4 闸门 / 5 组人话微调）+ 导 7 轨 NLE |
| 7 | **把产品政策混同为物理定律硬编码**（如 `-16 LUFS`、空镜强制静音、必冷开场） | 不同场景需求不同，写死会误伤 Vlog/访谈 | 显式标注 `scope`，允许 Scene / Style 合理覆写 |
| 8 | **虚无的“高级感/电影感自动打分器”** 及 **使用剪映端内/未清权免费区音频做跨平台商用** | 零实操价值 / 明确版权维权红线 | 30 秒单变量手机盲测拍板 + 内置 CC0 / 清权 BGM |

---

## 2026-12-01 · Sprint 2–4（v3.1）旗舰模板、声道微切与 Skill/Studio 演进拍板

### 一、明确拍板项（Must Keep）
1. **旗舰模板 `signature-interview-v1` 融合定义**：以声明式风格包固化「前导冷开场青蓝大字 (`liuqin-hook-burst`) / 金框急坠盖章 (`gold-seal-slam`) + 正文延迟暖白常驻顶标 + 首镜自适应 S4 胸口真毛玻璃名牌 + 展示字幕精校层 + 9:16 脚架锁画幅与显式 `--camera-plan` 共存 + `-14.0 LUFS / <= -1.0 dBTP` 分幕 `macro_swell` + `vad_exempt` 震撼音效 + `1.0s` 片尾气口 + 无字幕底片 `--cover`」。
2. **保留 3 生产 Skill 正交拓扑，绝不新增第 4 个总路由 Skill**：`talkcut`（编辑态+多机位+微切）、`video-broll`（编导态）、`video-polish`（导演态）各有独立输入与 HITL 决策；全流程下一步应由 Studio 与 CLI 直接按 Cut 与 Gate 状态读出，不在认知层堆第 4 个抢词总路由。
3. **`pe studio` 作为 Gate 1 / B / 2 / 3 统一门户演进方向**：统一项目入口、Cut 寻址与四闸门状态总览，同时保留各 Gate 独立交互与离线 HTML 交付能力（弹窗审片强制 `HTTP/1.1` + `Cache-Control: no-cache` 防缓存旧片）。
4. **分层快测策略（`scripts/run_tests.py --fast`）**：日常开发用 `--fast` 秒级跑纯逻辑与 AST 门禁（15s 级反馈），合并与发布前跑完整全量测试（含真实 FFmpeg / 插件 / 视觉用例）。

### 二、新增明确否决项（防复辟红线）
| # | 严禁复辟项 | 否决理由 | 正确替代 |
|---|---|---|---|
| 9 | **正文常规字幕启用 `wordKaraoke` 逐词弹跳** | 破坏人文访谈与知识口播的沉静阅读尊严，且易引入渲染开销 | 正文坚持干净衬线/无衬线硬切，高光动效仅留给稀疏 `emphasis_presets` |
| 10 | **头顶毛玻璃黑框混拼常驻标题与人物履历** | 视觉臃肿、压迫感强、遮挡画面上方留白与章节条 | 顶部暖白无框双行常驻标题 + 首镜胸口衣领区自适应 S4 真毛玻璃名牌分离 |
| 11 | **Gate 1 多机位审核页默认批量抽取 45 张逐句缩略图** | 启动慢、页面重、信息噪音高，反而拖慢审片 | Gate 1 默认紧凑纯文字审看，按需才显式开启抽帧 |
| 12 | **正片默认全静音 SFX（一刀切扼杀开场/盖章震撼音效）** | 导致冷开场甩镜与金框盖章失去物理冲击感 | 正文常规花字保持 0 弹窗音，开场 Whoosh 与金框重击按 `vad_exempt` 精准放行 |
| 13 | **新增第 4 个总路由 Skill 包装 3 个生产 Skill** | 增加常驻路由表膨胀与跨 Skill 抢词误触发 | 精炼维护现有 3 个 Skill，由 `pe studio` / CLI 承接状态引导 |

---

## 2026-12-01（晚）· AI for Good 真片实跑默认规则与 Stage 1+2 声学去口癖拍板

### 一、明确拍板项（Must Keep）
1. **单机口播默认走「3–5 分钟短视频筛选 + 金句置顶 + 自动语义反审捞回」**：`talkcut` 路径 A 默认执行 `pe plan --no-split --duration 3-5`（启用全部 6 条默认意图含 `hook_first`）+ `pe semantic-review --cut ai-plan --auto-apply`，不再默认退回只做保守删句的 `pe select`；筛选提示词明文要求压同义复述、严禁为去句内结巴而砍断前提或主语。
2. **Gate 1 停顿必须自动打开交互网站**：到达 Gate 1 时必须直接拉起 `pe studio <id> --open` 或 `pe review <id> --cut <cut> --serve --open` 自动弹开浏览器供用户逐条查看文案与勾选，**严禁只给静态 HTML 路径**。
3. **本地私房实拍空镜默认放行活动纪实人脸与产品界面 UI**：`broll/planner.py` 优先匹配纯空景，无纯空景命中时自动放开用户自拍本地库的 `allow_frontal_face` / `allow_text`，避免活动/产品演示素材 0 命中；在线图库继续严守零水印与防抢镜正脸门禁。
4. **全链路统一视频 `t=0` 时钟**：本地抽 WAV（`features.py` / `multicam/filler_trim.py`）与云端 ASR 抽 `.m4a`（`studio/asr_runner.py`）统一使用 `-af aresample=async=1:first_pts=0`（云端并显式加 `-aac_coder fast -nostdin`），将 MP4 容器 `audio_start_s` 正偏移永久归零（误差 `< 2ms`）；句首/句尾删词硬锁 `explicit_start_floor_ms` / `explicit_end_ceiling_ms` 严禁 padding 吞回口癖。
5. **三档声学可切性门控与 `subtitle_only` 降级持久化**：句内删口癖统一接入 `cutability.py` 谷峰比（`>= 12 dB`）与时长门控，多词长口癖/假启动（`>= 360ms`）内部搜索窗自适应放宽至 `120ms` 并回写 `snapped_start_ms/snapped_end_ms`；物理零谷底强连读虚词自动降级为 `subtitle_only`（不切音轨、仅净字幕），用户手动切换的 `user_subtitle_only` 强制持久化不被自动重算覆盖；删后左右撞词由规则与 LLM 双路 `resolve_post_cut_duplicates` 向左吸收。
6. **等功率 `10ms qsin` 淡化取代线性 `tri`**：微切与成片拼接统一采用 `acrossfade=d=0.010:c1=qsin:c2=qsin`（中文口播窗口严格控制在 `8–15ms`），消除线性 `tri` 在中点的 `-3dB` 响度凹陷，同时避免 `> 20ms` 引发声调重影。
7. **服务端 `/audition-slice` 短窗直出取代 `<video>.currentTime` 跳切试听**：Studio 单句与接缝预览经 `/api/projects/{id}/audition-slice` 按与终版完全一致的 `10ms qsin` 滤镜链实时渲染短窗音频流，所听即所得，彻底消除 `<video>` GOP I 帧寻址带来的 `50–300ms` 跳切卡顿与漏音假象。
8. **5 套清晰方案预设体系与防截断命名**：Studio Cut 生成统一收口为 5 套语义明确、自带 `short_label` 防截断命名的方案预设——`默认精选（3-5m·金句）`（`default_3_5m`）、`1 分钟爆款切片`（`viral_1m`）、`完整去口癖（保原序）`（`full_clean`）、`原片直包装（零删剪）`（`raw_polish`）、`重读择优（NG/提词版）`（`retake_best`）。

### 二、新增明确否决项（防复辟红线）
| # | 严禁复辟项 | 否决理由 | 正确替代 |
|---|---|---|---|
| 14 | **依赖 `<video>.currentTime` 轮询跳切作为句内微切音频验收手段** | 受 GOP I 帧回溯与解码冲洗影响存在 `50–300ms` 随机抖动与漏音假象 | 走服务端 `/api/projects/{id}/audition-slice` 与终版同链短窗直出 |
| 15 | **句内微切使用线性 `tri` 淡化或 `> 20ms` 长 Crossfade** | `tri` 在交点产生 `-3dB` 响度凹陷，`> 20ms` 在中文声调上产生重影 | 统一采用 `10ms`（`8–15ms`）`qsin` 等功率淡化 |
| 16 | **对物理无谷底强连读虚词强行硬切音轨，或自动重算覆盖用户 `user_subtitle_only` 裁决** | 强连读硬切必出残音或声调断崖，覆盖人工选择破坏 Gate 1 信任 | 三档声学可切性门控自动降级 `subtitle_only` 并持久化人工覆盖态 |
| 17 | **抽音忽略容器 `audio_start_s` 或将线上图库水印/正脸禁令一刀切锁死本地私房库** | 导致全片毫秒级系统偏移，或令自有活动/产品演示素材 0 命中 | 抽音统一 `aresample=async=1:first_pts=0`；本地库无纯空景时自动放开纪实人脸与 UI |
