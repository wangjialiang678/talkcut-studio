# 当前进展与下一棒起手单 (Current Status)

> **更新时间**：2026-12-01（晚）｜**覆盖式文档（常保 ≤1 页）**｜**权威主干基线**：`main @ 1c8c3d1+`（TalkCut Studio `v3.1 + Sprint 5 + 句内去口癖 Stage 1+2 & Codex 两轮对抗加固` 全量合流并推送 GitHub）

---

## 一、已验证交付证据（Sprint 5 基线 + Stage 1+2 句内去口癖 & Codex 加固）

1. **2026-12-01（晚）Stage 1+2 句内去口癖、实拍 Dogfood & Codex 两轮异构加固（12 commits 已合流）**：
   - **音画零点统一 + 首尾删词防侵入护栏**：本地抽 WAV、云端 ASR 抽 `.m4a`（加 `-aac_coder fast -nostdin -hide_banner` 避开 FFmpeg 8.x `twoloop` 死锁与横幅误判）及多段重编码微淡链统一加 `aresample=async=1:first_pts=0`，消灭手机 MP4 `+144ms` 容器漂移；句首/句尾删词锁 `explicit_start_floor_ms` / `explicit_end_ceiling_ms` 杜绝 padding 吞回口癖。
   - **三档声学可切性门控 + 等功率 `qsin` 淡化 + 删后去叠词**：落地 `cutability.py`（谷峰比 `>= 12 dB` 门控、紧贴词界严禁侵入保留邻词、物理连读自动降级 `subtitle_only` 且持久化 `user_subtitle_only`、多词长口癖 `>= 360ms` 内部搜索窗自适应放宽至 `120ms` 并夹紧回写切点）；拼接淡化升级为 `10ms qsin` 等功率；规则与 LLM 双路接入 `resolve_post_cut_duplicates`（含数字/序数/礼貌复述白名单与扩张后 `occupied` / `<=50%` 复验）。
   - **Studio 无缝试听 + 5 套预设 + 安全与状态机加固**：新增 `/api/projects/{id}/audition-slice` 浮点域 `fltp` + `alimiter` 防回绕爆音短窗直出（4MB 请求上限、`math.isfinite`、64 段/35s 上限、`BoundedSemaphore(4)` 并发保护、先读后驱逐缓存锁、0 帧拒存）；前端落地 5 套防截断命名预设、可切性元数据保留与服务端回填、局部 opcode 改字投影、空句占位、`escapeHtml` 引号转义、切 Cut 清撤销栈与 `lastTransportPlaying` 差分修暂停吃点击；本地私房 B-roll 无纯空景命中时自动放开纪实人脸/UI。
   - **验证与终审回执**：`uv run scripts/run_tests.py --fast` **634/634 全绿**；`tests/test_sprint4_audio_filler.py` **8/8 全绿**；`python3 scripts/sync_skills.py --validate` **3/3 Skill PASS** 并已同步本机 4 客户端；Codex CLI (`gpt-6.2-sol`, `--sandbox read-only`) **两轮有界终审 `P0 = 0`**，7 项首轮 P1 主干修复全部闭环；专题报告见 [../research/2026-12-01-intra-sentence-filler-removal-deep-dive.md](../research/2026-12-01-intra-sentence-filler-removal-deep-dive.md)。
2. **Sprint 5 底层稳健性基线（ROI #1–#5 + Skill 体检，P0 = 0）**：
   - 测试门禁（AST 零重依赖 + 零收集强失败）、Gate 2/3 窗口指纹与三方 SHA 强一致、共享 `Fraction` 帧/采样时钟 + `.raw` 事务快照回滚、720p 自适应 S4 与 AAC 真峰余量、`cut_resolver.py` 统一寻址与跨进程锁全部落地并过 Codex 两轮只读终审（见 [../research/2026-12-01-sprint5-codex-final-review.md](../research/2026-12-01-sprint5-codex-final-review.md)）。

---

## 二、当前起手单（下一棒直接开工）

1. **首要主线 · 实拍素材后半程全链路交付**：基于已完成 Gate 1 复听确认的实拍素材，依次跑通 **`talkcut` 导出** → **本地私房 B-roll 编排与 Gate B 选片确认** → **`video-polish` 9:16 竖屏视觉包装交付**（Gate 2 文案/选曲锁版 → 渲染成片 → Gate 3 四态看板验收）。
2. **二阶边缘加固 Backlog（Codex 第 2 轮残余极窄边界，按需排期，不阻断主线）**：
   - 句内口癖二阶 4 项极窄边界：① 邻词时间戳重叠（`prev_end_ms > start_ms`）时 `cutability` 区间倒挂兜底；② 同句相邻异模式切点合并与迟到 `autosave` 响应覆盖 `Shift+Alt` 竞态；③ 物理切分两侧恰好含同名重复词时插字防双写与全空句导出一致；④ `.audition_cache` 历史脏 0 帧缓存读校验与超大 JSON 整数（`10^400`）溢出返 400。
   - Sprint 5 历史 P2 项：`auto_spec` 禁回读被拒计划、loopback 白名单从父目录收紧为精确原片路径、`polish render --cut typo`、`--workdir` 锁统一与离线看板磁盘 SHA 校验。
3. **历史测试与架构债清理（可选）**：对齐 3 条 Sprint 2/3 遗留像素断言（`test_visual_ass.py` / `test_visual_ass_v3.py` / `test_sprint2_p1_fixes_b.py`），并评估将历史遗留 `smartcut==1.7` 迁入 Layer 2 插件。

---

## 三、Layer 4 原对话溯源

- **本棒攻坚会话（Sprint 5 + Stage 1+2 句内去口癖 & Dogfood）**：[TalkCut Studio Sprint 5 · Codex P1 加固与新视频复用](conversation://76a95f43-0c93-41bd-bdeb-c271dea6bb2a) — 完成 Sprint 5 全部 5 项 ROI、实拍 Dogfood 定位 4 大声学根因、Stage 1+2 全量合流与四层交棒沉淀。
- **上一棒总装会话**：[\[Done\] TalkCut Studio v3.1 旗舰模板、声道去口癖与大树 v5 全链路验收](conversation://f52ead8d-3be3-438b-93db-1fb890b7a6b8)。
