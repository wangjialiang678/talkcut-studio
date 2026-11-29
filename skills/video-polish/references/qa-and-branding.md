# 品牌规范、Gate 2 文案锁版、增量缓存与 Gate 3 离线看板

## 1. 品牌配置体系与安全防火墙（`pe brand`）

```bash
$PE brand init [--name superbrain-org]       # 初始化 ~/.talkcut/brands/*.json
$PE brand show [--name <id>] --json          # 查看最终解析结果（6 层继承合并）
$PE brand set <key> <value> --confirm        # 必须显式 --confirm 才原子写回
$PE brand sync                               # 拉取仓库 assets/brands/ 最新团队模板（不覆盖个人记录与项目补丁）
$PE brand audit <dir> --json                 # 执行可见性防火墙、冷读者与禁用词审计
```

- **解析优先级**：CLI 显式参数 > 项目 `brand_override.json` > 项目同级 `brand_profile.json` > `~/.talkcut/brands/<active>.json` > `~/.talkcut/brands/default.json` > 内置默认主题。
- **密钥防火墙红线**：`brand_profile.json` 及 `brand_override.json` **严禁写入任何 API Key、Token、Secret、密码或本机隐私绝对路径**；写回校验器自动拦截敏感键名与密钥模式。

## 2. Gate 2：渲染前文案锁版（`画面文字编订.md`）

1. 运行 `$PE polish copy export <dir> --out 画面文字编订.md`，一站式汇总 5 类画面文字：
   - 底图文案：`title` / `subtitle` / `descriptor` / `footer`（`footer` 支持填 `[留空]` 显式省略）；
   - 章节进度条：`chapter.<N>.label` / `chapter.<N>.time`（`MM:SS-MM:SS` 单调递增）；
   - 金句高亮词：`highlights.keywords`；
   - Track B 动效卡片文案：`overlay.<id>.<field>`（自动检单行字数上限如 `slam <= 8 字`）；
   - 封面与配色：`cover.headline` / `subhead` / `badge`、`palette.accent_color`（`^#[0-9A-Fa-f]{6}$`）、`font_sizes.*`。
2. 单元格内换行用 `<br>`、竖线用 `&#124;`；严禁删行。
3. **防篡改与锁版**：文件头自带 `<!-- base-sha256: ... -->` 与 `<!-- copy-status: needs-user-review -->`。用户确认并将状态改为 `user-confirmed`（或明确口头授权）后执行：
   ```bash
   $PE polish copy apply <dir> 画面文字编订.md --approval "<用户确认依据>" [--accept-default]
   ```
   输出编译态 `polish_spec.compiled.json`（不覆盖原草稿），同步刷新 `overlay_spec.json` 并写入 `copy_sheet_sha256`、`copy_confirmation: "confirmed"`。

## 3. SHA-256 增量缓存 DAG（绝不返工重跑上游）

`polish/cache_state.json` 按节点精确哈希追踪输入与磁盘产物（双校验防假命中）：
- 只改封面标题 / 换帧 / 开关抠图 → 仅重跑 `covers` → `review_board`（~2–4s）；
- 只换 BGM / 调音量 / 增删音效 → 仅重跑 `sfx_plan` → 音频快路径 `-c:v copy` → `review_board`（~3–5s）；
- 只改单个 Track B 动效文案 → 仅重跑该稀疏窗口 `.mov` → `final_composite`；
- 切换导播档位或手改 `camera_plan.json` → 绝不重跑上游 ASR、精剪、B-roll 或 Track B 动效；
- 清理工具：`pe cache status` / `pe cache gc --older-than 30d`（默认永不删除私房空镜库与品牌目录）。

## 4. Gate 3：零服务离线 HTML 四态验收看板

- 执行 `$PE polish review <dir_or_batch_json> --out <review_dir> --open` 生成纯静态单文件 `index.html` + 相对路径 `clips/`（含 540p `preview.mp4`、原画 `polished.mp4`、封面、`opening/middle/tail` 实拍抽样帧、`qc.json`），**零外链 CDN、双击即可离线打开或打包发同事评审**。
- **四态独立徽章（严禁混为一谈）**：
  1. `machine_qc`（`passed | failed`）：仅由 `pe polish render` 自动质检写入；
  2. `semantic_review`（`passed | flagged | skipped`）：只读透传自 `handoff.json`；
  3. `copy_confirmation`（`confirmed | pending`）：由 Gate 2 `copy apply` 写入；
  4. `human_review`（`pending | approved | changes_requested`）：**仅允许人类在看板勾选并导出 `review_decisions.json`**，随后用 `$PE polish review <dir> --import review_decisions.json` 回写 `polish_manifest.json` 形成审计闭环。
