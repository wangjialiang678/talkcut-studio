---
title: TalkCut Studio Sprint 5 两轮 Codex 异构只读对抗终审纪要
date: 2026-12-01
status: active
audience: both
---

# TalkCut Studio Sprint 5 Codex 两轮只读终审纪要

> **审查范围**：`ccc607c..21cd8a0`（Wave 1 × 3 + Wave 2 × 3 + Round 2 定向修补 × 4，共 10 个提交）
> **审查模型**：`Codex CLI` (`gpt-6.2-sol`, `xhigh`, `--sandbox read-only`)，严格执行**两轮封顶有界止损**。
> **核心结论**：**P0 = 0**；v3.1 终审的 12 项原始 P1 反例与第 1 轮 10 项核心反例均已实质闭环（103 项专项/E2E + 587 项快测 + 3 套 Skill 含 12 份参考文档 CLI 校验全绿）；第 2 轮挖出的 10 项二阶边缘/并发/次级后端边界已如实收口入 Backlog，交由用户决策是否排入下一小波加固。

---

## 一、主链路闭环矩阵（v3.1 12 项 P1 + Skill/边界升级）

| 编号 | 事项 | 闭环状态 | 核心实证 |
|---|---|---|---|
| **A1** | 微切默认保护 | 主链路闭环（留 1 边缘） | 中文报号（`二｜二｜三｜号`）、实义「的话」、礼貌感叹重复（`谢谢！｜谢谢！`）均 0 误切；Studio `trim.js` 守住 140ms 与 `safe_audio_cut` 门槛 |
| **A2** | 原子提交与恢复 | **已闭环** | 事务前按当前视频 SHA 刷新 B 版基线快照，5 处故障注入点回滚后 5 份核心工件 100% 保持 B 版本 |
| **A3** | 共享帧/采样时钟 | **已闭环** | 25fps / 59.94fps × 28/29/48/49 段单遍与分批全量实测 `av_diff = 0ms`，零帧截断 |
| **A4** | RMS 保护与帧量化 | 主链路闭环（留 1 边缘） | 无解窗弃切、延后字幕删除登记、25fps 向外保词取整两侧 0ms 侵入 |
| **A5** | 成片/NLE/锁镜同轴 | **已闭环** | `multicam run --export-nle` 重载微切后计划与 handoff，镜头 ID 稳定且过期锁镜被拒 |
| **A6/A7** | Gate 2 缓存/文案/diff SHA | 主链路闭环（留 2 边缘） | 改字清旧窗、`position`/`size`/`title_lines_locked` 进指纹与哈希、精校 diff 内容 SHA 强检、换 BGM 保持 `-c:v copy` |
| **A8** | S4 人物/720p/防叠/计划版本 | 主链路闭环（留 1 边缘） | 透传 `multicam_plan`、移除相机名子串猜人、720p 自适应通过 Visual QC、消开场 450ms 重叠、解析层精确核对计划 SHA |
| **A9** | 声明式 `emphasis_presets` | **已闭环** | `null` / `stamp` / 未知 ID / `body_keypoint_slam` 槽位与 `event_kind` 不匹配全拦截 |
| **A10** | 测试门禁与防假绿 | **已闭环** | Sprint 3 9 条视觉用例迁入 `unittest`、`--fast` 补回 AST 门禁并排除重媒体、零收集强制非零退出 |
| **B-Broll** | 过期与无版本 B-roll 拦截 | **已闭环** | 有 handoff 时缺失或错配 `handoff_sha256` 一律判 `stale` 拒用，仅裸 MP4 豁免 |
| **B-Gate3** | Gate 3 磁盘真文件 SHA + 写锁 | 主链路闭环（留 3 边缘） | 常规目录强核验回执/清单/磁盘三方 SHA、替换视频前失效旧清单、接入 `cut_write_lock`、修正 Studio 命令提示 |
| **Skill/隔离** | 3 Skill CLI 防漂移 + AST 别名 | **已闭环** | 3 套 `SKILL.md` + 12 份 `references/*.md` 经真实 CLI 解析 0 报错，`description` 压至 213–224 字，3 份 `scripts/pe.sh` 统一，AST 补齐动态导入别名追踪 |
| **音频母带** | 720p Track B 真峰与响度 | **已闭环** | `mixer.py` 增补 AAC 二次封装真峰余量并解除 `too_quiet` 误截断，`test_sprint2_integration` 4/4 全绿 |

---

## 二、Codex 第 2 轮二阶边缘 Backlog（按需择优处理）

### A. 二阶边界与并发极端场景（均需特定构造条件触发）
1. **A8 插件回读残留**：`gate2_snapshot` 拒绝旧 `multicam_plan` 后，`plugins/overlay_bridge/auto_spec.py:948` 仍会尝试从 `handoff` 回读内嵌旧计划路径（应由编排器显式传 `multicam_plan_rejected=True` 禁止插件回读）。
2. **A1 无标点多词拆分的礼貌重复**：`大家｜辛苦了｜大家｜辛苦了` 按多词无标点拆分时第一遍仍可能进入切表（`src/cutpoint_lab/studio/filler_detect.py:547`）。
3. **A4 两刀间极短保留词（20ms）**：短保留段过滤（`src/cutpoint_lab/multicam/filler_trim.py:845`）在帧量化前过滤 `<25ms` 保留段时，可能吞掉夹在两处紧邻口癖间的 20ms 单字保留词。
4. **A6/A7 次级路径**：RK 后端 `plugins/overlay_bridge/rk_adapter.py:546` 仍从 `title/org` 拼 S4（未读显式 `title_lines`）；历史无 `output_file_sha256` 的旧缓存窗仍可被复用（`gate2_snapshot.py:320`）。
5. **Gate 3 / Studio 进阶一致性**：
   - 显式 `--workdir` 指向非源 Cut 目录时，渲染锁源 Cut 而审批导入锁 `--workdir`（需统一锁目标并在写盘前二次校验磁盘 SHA）；
   - 离线看板生成时（`review_dashboard.py:101,1735`）若磁盘 `final.mp4` 已被外部替换而清单未变，需按磁盘 SHA 复位显示状态而非沿用旧 `approved`；
   - Studio `delivered` 状态（`cut_resolver.py:1093,1316`）需把新锁 BGM 与同 handoff 新锁 B-roll 也纳入时效核对；磁盘失配标 `stale` 时应提示重渲而非导入旧回执。
6. **Cut 寻址与事务极端路径**：
   - `pe polish render <项目ID> --cut typo`（`cli.py:4315`）补齐同 `trim-fillers` 的严格报错不回退；目录入口取锁后直接复用锁前解析出的 `cut_dir`；
   - 覆盖已有 `--out-cut` 时补全崩溃恢复，且回滚失败时保留 staging 备份不删除（`filler_trim.py:3065,3287,3775`）；
   - `broll/planner.py:386,440` 改为单次读取 handoff 内容并同步算 SHA，消除并发微切 TOCTOU。

### B. 已知遗留与低优架构债
1. **3 条 Sprint 2/3 历史视觉断言漂移（非 Sprint 5 引入）**：`tests/test_visual_ass.py:114`、`tests/test_visual_ass_v3.py:133`、`tests/test_sprint2_p1_fixes_b.py:1254` 仍保留 Sprint 3/4 改版前的旧像素断言。
2. **P2 视觉与声画微调**：显式同时指定 `stop_ms=400` 与 `impact_offset_ms=260` 时 HyperFrames 视觉落点未同步消费 `impact_offset_ms`；Track A 无框主标题第 3 行截断；`orchestrator.py` 单遍滤镜图构建可后续抽出。
3. **历史依赖架构债**：`pyproject.toml` 中的 `smartcut==1.7`（v0.2.0 遗留 HEVC 后端，传递依赖 `numpy`/`av`）已显式登记白名单，待下个架构周期评估迁入 Layer 2 插件。
