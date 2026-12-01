# 当前进展与下一棒起手单 (Current Status)

> **更新时间**：2026-12-01｜**覆盖式文档（常保 ≤1 页）**｜**权威主干基线**：`main @ 21cd8a0+`（TalkCut Studio `v3.1 + Sprint 5` 本地已收口，待用户确认推送）

---

## 一、Sprint 5 已验证交付证据（全部 ROI #1–#5 + Skill 体检优化）

1. **ROI #1（测试门禁与微切安全）**：
   - Sprint 3 全部 9 条视觉回归用例迁入标准 `unittest.TestCase`（零 pytest 运行时依赖）；`scripts/run_tests.py` 补回 `--fast` 全部 AST 门禁、剥离重媒体慢测并对 `Ran 0 tests` 强制非零失败；
   - `filler_detect.py` 与 `trim.js` 保护中文数字/序数（`二｜二｜三｜号`）、实义「的话」与礼貌感叹重复（`谢谢！｜谢谢！`），守住 140ms 安全门槛；RMS 保护窗无解或 `<40ms` 安全弃切、延迟登记字幕删除，且帧量化向外保词取整两侧 0ms 侵入。
2. **ROI #2（Gate 2/3 强一致与缓存闭环）**：
   - 新增 `polish/gate2_snapshot.py`：改字自动清旧 `render_windows`，窗口指纹覆盖文本/高亮/引导句/`position`/`size`/`title_lines_locked`，彻底根治「锁 B 渲 A」并 100% 保留换 BGM `-c:v copy` 快路径；精校字幕强制校验 `subtitle_polish_diff_sha256`；
   - `review_dashboard.py` 审批导入强制核验回执/清单/磁盘真文件三方 SHA + 替换 `final.mp4` 前先失效旧清单 + 共享写锁。
3. **ROI #3（共享帧/采样时钟 + 原子提交 + NLE 同轴）**：
   - `filler_trim.py` 统一 `Fraction` 帧率与精确采样数切表（取消 `-shortest`），真 FFmpeg 实测 25fps / 59.94fps × 28/29/48/49 段全量 `av_diff = 0ms`、零帧截断；
   - 全产物 staging 校验 + 按版本 SHA 刷新的成套 `.raw` 事务快照，5 点故障注入 100% 回滚至完整基线；`multicam run --export-nle` 消费微切后同轴计划与稳定 `shot_id`。
4. **ROI #4（预设严检、S4 720p/防叠、SFX 峰点与真峰余量）**：
   - `style_pack.py` 与 `auto_spec.py` 拦截 `null`、`stamp`、未知 preset ID 与规则槽位 `event_kind` 不匹配；透传 `multicam_plan` 并移除相机名子串猜人，720p 自适应 S4 过 Visual QC、消除开场 450ms 重叠，修复 `mixer.py` AAC 二次封装真峰余量（`test_sprint2_integration` 4/4 全绿）。
5. **ROI #5 + Skill 体检与边界加固**：
   - 新增 `cut_resolver.py`（统一单机/多机位 Cut 寻址、四闸门总览 API、跨进程 `cut_write_lock`、过期与无版本 B-roll 强拦截）；轻拆 `polish/machine_qc.py` 与 `studio/polish_runner.py`；
   - 三套自研 Skill（`talkcut` / `video-broll` / `video-polish`）清零幽灵命令、`description` 压至 213–224 字、配备一致本目录 `scripts/pe.sh`，`sync_skills.py --validate` 升级为覆盖 3 套 `SKILL.md` + 12 份 `references/*.md` 的真实 CLI 解析校验；`test_layer_isolation.py` 补齐动态导入别名追踪与跨层白名单审计。
6. **验证与 Codex 两轮有界终审回执**：
   - `python3 scripts/sync_skills.py --validate`：**3/3 Skill + 12/12 references PASS**；
   - `uv run scripts/run_tests.py --fast`：**587 tests OK**；12 套联合回归（含双风格 E2E、720p 集成、Sprint 3–5 全量）：**103/103 OK**；
   - Codex 两轮只读对抗终审（**P0 = 0**）归档见 [../research/2026-12-01-sprint5-codex-final-review.md](../research/2026-12-01-sprint5-codex-final-review.md)。

---

## 二、下一棒候选起手单（供拍板）

1. **优先真片实跑验收**：拿一条新访谈/口播原片跑通 `talkcut`（含新时钟微切）→ `video-broll` → `video-polish` 全链路，检验真实成片体感与 Studio 四闸门总览；
2. **二阶边缘加固小包（可选，0.5–1 人日）**：按 [Codex 终审纪要](../research/2026-12-01-sprint5-codex-final-review.md) 收口剩余二阶边缘项（`auto_spec` 禁回读被拒计划、无标点多词礼貌重复、`polish render --cut typo`、`--workdir` 锁统一、离线看板磁盘 SHA 校验与 Studio BGM/B-roll 时效）；
3. **历史测试与架构债清理（可选）**：对齐 3 条 Sprint 2/3 遗留像素断言（`test_visual_ass.py` / `test_visual_ass_v3.py` / `test_sprint2_p1_fixes_b.py`），并评估将历史遗留 `smartcut==1.7` 迁入 Layer 2 插件。

---

## 三、Layer 4 原对话溯源

- **Sprint 5 Swarm 攻坚会话**：[TalkCut Studio Sprint 5 · Codex P1 加固与新视频复用](conversation://76a95f43-0c93-41bd-bdeb-c271dea6bb2a) — 完成 Wave 1/2 全部 5 项 ROI + 3 套 Skill 体检优化 + 2 轮 Codex 对抗终审与反例闭环。
- **上一棒总装会话**：[\[Done\] TalkCut Studio v3.1 旗舰模板、声道去口癖与大树 v5 全链路验收](conversation://f52ead8d-3be3-438b-93db-1fb890b7a6b8)。
