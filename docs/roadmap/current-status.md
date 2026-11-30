# 当前进展与下一棒起手单 (Current Status)

> **更新时间**：2026-11-30｜**覆盖式文档（常保 ≤1 页）**｜**权威主干基线**：`main @ 46c2fa5`

---

## 一、Sprint 1 已完成交付与实证证据（Wave 0–3 + Codex 两轮封顶终审闭环）

1. **全仓硬门禁全绿（`main @ 46c2fa5`）**：
   - `uv run scripts/run_tests.py`：**792/792 PASSED**（0 failures, 0 errors，含 Layer 1 AST 零重依赖静态门禁）；
   - `python3 scripts/sync_skills.py --validate`：**3/3 PASS**；`uv build --wheel` 确认 3 份内置风格包（`dense-knowledge-v2` / `ceibs-cinema-restraint` / `supplier-talking-head-v1`）完整入包。
2. **Sprint 1 核心能力全量落地**：
   - **三维正交解耦与最小契约**：新增 `talkcut.style_pack/v1`、`talkcut.analysis_report/v1`、`talkcut.sfx_plan/v2`（兼容 `v1` 上转），落地 `style_pack.py` 热插拔目录扫描（`~/.talkcut/style-packs/`）与单一确定性配置解析器；
   - **2 处底层执行断层根治**：删除 `orchestrator.py` 平行硬编码侧链，音频终混 100% 收口至 `sfx_engine`（支持分段 BGM、干声窗、`static/sidechain/macro_swell`、`-1.0 dBTP` 硬限幅、IEEE float32 总线与 50/50 零死锁）；`visual_ass/plate.py` 彻底拆开 `scrim_enabled` / `progress_bar_enabled` / `title_appear_section` 并强化 9:16 安全区硬锁与横屏空镜 `y=0.600` 模糊自填充；
   - **Studio Gate 2 升级与安全边界**：同页集成「带当前人声 5 秒混听 BGM」、单一真源 `compute_bgm_confirm_sha256` 独立锁（换歌不伤文案锁）、5 组人话微调、30s 极速预演、`base_sha256` 乐观并发锁、以及 Studio `--auth-token` / 回环防重绑定 / 媒体目录白名单硬边界（Codex R2 条件性 P0 已闭环）。
3. **真实素材双风格对比验收通过**：
   - 15s 实拍口播（`corpus-mono-01`）双风格对比肉眼/人耳一秒可辨：`dense-knowledge-v2`（顶底压暗+进度条+开场顶标，`-16.4 LUFS / -6.4 dBTP`）vs `ceibs-cinema-restraint`（零顶黑+零进度条+正文起显顶标，`-14.4 LUFS / -4.2 dBTP`）；
   - 换 BGM 重跑仅 **`2.44s`**，100% 命中 `-c:v copy` 快路径，视频码流 MD5 逐字节一致。

---

## 二、非阻断边缘 Backlog（Codex R2 后留待用户决策 / 后续迭代）

1. `mixer.py` `clipped_events` 区分「实测零削波」与「解码/测量未完成（返回 `None` + 状态码）」；
2. 正式渲染与 `--preview-window` 分离 `.state.json` 或按文件锁序列化，消除并发写缓存登记风险；
3. 跨实例/CLI 同 Cut 渲染互斥由进程内集合升级为目录级锁文件；
4. `visual_ass/ass_builder.py` 双行字幕超窄安全区输出前像素边界复验 & `light_director.py` 颜色校验对齐六位十六进制正则；
5. `exporter.js` 同 Cut 并发保存/试听竞态防旧响应回填及前端状态微清理。

---

## 三、Sprint 2 起手清单（真片闭环 + A/B 盲测 + 素材冷启动）

1. **真实大素材全流程打磨**：以 `$TALKCUT_CORPUS_DIR` 下的 84.9 GB 双机位实录（`corpus-multicam-01`）与两条单机位原片（`corpus-mono-01` / `corpus-mono-02`）跑通端到端真实出片与 7 轨剪映/达芬奇精修链路，实测压降单片人工耗时至 `<= 10–12 分钟`；
2. **7 张 30 秒手机盲测 A/B 实验卡**（详见 [../design/08-v3-style-decoupling-and-lean-architecture.md](../design/08-v3-style-decoupling-and-lean-architecture.md)）：在固定黄金测试片上逐一拍板 `EXP-01..07`，赢家写回对应风格包；
3. **个人清权曲库与私房空镜冷启动**：备齐 3–5 首无歌词清权纯器乐 BGM + 10–15 段本土实景空镜入 `~/.talkcut/broll-library/`，消除“0 BGM / 全欧美面孔”缺口。

---

## 四、历史对话溯源指针

| 对话主题 | 会话 ID | 归档状态 | 核心产出归宿 |
|---|---|---|---|
| 早期剪辑 Skill 与本地素材摸底（对话 0） | `18f6a4c2-1d87-4e42-99d9-44796dfcb69e` | 已归档 | 已被 v2.0 底座取代 |
| TalkCut Studio v2.0 重构与交付（对话 1） | `ebe675a9-79e5-4608-9001-7e9356992fa4` | 已归档 | `docs/design/01..06`、主仓基线 |
| 三机位播客自动导播开发与真片验收（对话 2） | `bc508bfc-ac28-4876-808c-939d0c72b674` | 已归档 | `main @ d09eb6f`、`docs/design/07-*.md` |
| 标杆/外包拆片、双引擎实测与 v3 决策（对话 3） | `9e9bb021-b32a-4f32-8398-278b69ecf683` | 已归档 | `video-analyze` v1.1、`docs/design/08-*.md`、4 篇调研 |
| 微信视频号按账号批量采集调研（对话 4） | `08421547-b5d9-4234-925d-0acb35ec5555` | **保留活跃** | `docs/research/2026-11-30-wechat-channels-batch-download.md` |
