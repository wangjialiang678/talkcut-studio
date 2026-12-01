# 当前进展与下一棒起手单 (Current Status)

> **更新时间**：2026-12-01｜**覆盖式文档（常保 ≤1 页）**｜**权威主干基线**：`main @ 3d94b2d`（`v3.1`，本地与双 GitHub 仓库已同步）

---

## 一、Sprint 1–4 已验证交付证据（TalkCut Studio v3.1）

1. **三自研 Skill 全线升级 `v3.1.0` & 分层快测落地**：
   - `python3 scripts/sync_skills.py --validate` **3/3 PASS**；`uv run scripts/run_tests.py --fast` **540 tests in 14.8s**；Layer 1 99 文件 AST 零重依赖静态门禁 0 违规。
2. **旗舰访谈体系与声道微切真片闭环**（9:16 & 16:9 双画幅真实访谈切片实测）：
   - **声道级 5 类全口癖 RMS 谷底微切（`trim-fillers`）**：大树 v5 实测实切 **42 处**声道口癖与卡顿，净压缩 **`-19.34s`**，0 双切闪跳；
   - **旗舰模板 `signature-interview-v1` + 声明式 `emphasis_presets`**：支持 `liuqin-hook-burst`（青蓝裂变冲击）与 `gold-seal-slam`（双层金框急坠盖章）+ 首镜自适应 S4 胸口真毛玻璃名牌（7/7 Chrome CDP 透明叠层过检）+ 展示字幕精校层（`--subtitle-polish`）+ 无字幕干净底片 `--cover` 三画幅封面；
   - **广播级音频母带与快路径**：实测 **`-14.4 LUFS / -1.2 dBTP`**（`<= -1.0 dBTP`）+ 分幕 BGM + `macro_swell` + `vad_exempt` 震撼音效 + `1.0s` 片尾气口；换 BGM 命中 `-c:v copy` 秒出；
   - **生态与工作台升级**：百炼 VLM 迁至 `qwen3.7-flash`（`enable_thinking=False` + 3 级降级链）；Gate 1 默认紧凑纯文字；`pe studio` 免 `state.json` 兼容多机位项目 + Gate 2 可视化选风格与 5 秒带人声混听 BGM。
3. **Codex v3.1 架构与工作流单轮只读终审完成**：
   - 完整报告已归档至 [../research/2026-12-01-v3.1-arch-and-workflow-codex-review.md](../research/2026-12-01-v3.1-arch-and-workflow-codex-review.md)（**P0 = 0 / P1 = 12 [代码 10 + 架构 2]**，明确裁决保留四层架构与 3 Skill，不新增第 4 个总路由 Skill）。

---

## 二、Sprint 5 起手单（按投入产出比 ROI 严格排序）

1. **ROI #1 · 恢复有效测试门禁 + 收紧微切默认策略（1–2 人日）**：把 Sprint 3 9 条 pytest 视觉用例纳入默认回归；`--fast` 补回 CLI/精校 AST 检查并对零收集报错；收紧 `filler_detect` 中文数字（如 `二｜二｜三｜号`）与实义词（「的话」）保护，RMS 保护窗无解时保留原音不硬切。
2. **ROI #2 · 对齐 Gate 2 可见文案/字幕/窗口指纹 + Gate 3 绑定成片 SHA（2–4 人日）**：`copy apply` 失效旧 `render_windows` 杜绝「锁 B 渲 A」；S4 `title_lines` 与精校 diff 纳入 Gate 2 哈希；Gate 3 审批导入强制校验成片 SHA 防旧审批写新版。
3. **ROI #3 · 微切共享帧/采样切表 + 可恢复原子提交 + NLE 同轴（4–7 人日）**：单遍/分批统一帧与采样时钟消除 25/59.94fps 累计音画漂移；先完整产出全部新契约再原子切换，消除中途失败留半套产物与二次误切；`multicam run --export-nle` 消费微切后同轴计划。
4. **ROI #4 · 收敛 `emphasis_presets` 校验、防叠与 720p 适配、SFX 峰点对齐（2–4 人日）**：入口拦 `duration_s: null` 与未知 preset ID；传 `multicam_plan` 给 `overlay_bridge`、消开场 `slam` 与 S4 450ms 重叠、720p 下自适应 S4 宽度；对齐金框落点与 SFX 峰点。
5. **ROI #5 · Studio 统一 Cut 与 4 Gate 状态总览 + 过期 B-roll 拦截（2–4 人日）**：统一单机/多机位 Cut 寻址与目录级并发锁；Polish 强校验 `broll_plan.handoff_sha256` 拦截微切后过期空镜；持续拆分 `orchestrator.py`（滤镜图/QC/快照）与 `server.py`（异步任务执行）。

---

## 三、Layer 4 原对话溯源

- **主控总装会话**：[Sprint 1–4 合流、真片打磨与 v3.1 终审](conversation://f52ead8d-3be3-438b-93db-1fb890b7a6b8) — 完成 Wave 0 文档合流、Sprint 1–4 全部核心功能落地与双仓库同步、大树 9:16/16:9 真片全流程验证、Codex v3.1 架构终审及 v3.1 Skill 与四层交棒蒸馏。
- **保留活跃调研会话**：`08421547-b5d9-4234-925d-0acb35ec5555`（微信视频号按账号批量下载调研，独立演进）。
