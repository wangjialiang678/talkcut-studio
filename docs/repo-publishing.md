---
title: 双仓库结构与公开发布流程（私有，勿公开）
status: active
audience: ai + human
updated: 2026-07-22
---

# 双仓库结构与公开发布流程

> ⚠️ **本文件是私有运维文档，含私有功能清单与发布纪律，永远不要同步到公开仓 paper-edit-studio。**

## 两个远端

| remote | 仓库 | 性质 | 内容 |
|--------|------|------|------|
| `origin` | https://github.com/wangjialiang678/ai-video-paper-edit | **私有 dev**（main + legacy） | 完整开发史，含全部功能（公开+私有） |
| `public` | https://github.com/wangjialiang678/paper-edit-studio | **公开**，干净历史 | 只含可公开的核心 Studio 功能 |

- 本地 `main` 跟踪 `origin/main`（私有 dev）。
- 本地 `public-main` 分支对应 `public/main`（公开仓）。截至 2026-07-22 = `c5548de`。
- **公开仓尚无 LICENSE**（用户未定）。

## 🚫 绝不能进入公开仓的私有内容

dev main 里这些是**私有功能/内容**，发布公开仓时必须排除：

- `vibeloop.yaml`（反馈闭环项目宣言）
- `scripts/vibeloop_notify_relay.py`（通知中继，含凭证处理）
- `docs/vibeloop-cloud-ops.md`（云端运维手册）
- `docs/repo-publishing.md`（本文件）
- `CLAUDE.md`（项目私有指令）
- `tests/test_notify_relay.py`
- server.py / static 里的**反馈入口**（`STUDIO_FEEDBACK_URL` / `feedback_url` / 侧栏「反馈问题」面板）
- 任何真实人名、访谈截图、第三方版权全文（连私有库也不入）
- `.env`、`.env.bak*`（真实密钥；已 gitignore，永不 stage）

## 双仓库同步工作流（用户说「提交 github」时执行）

约定：**用户说「提交 github / 提交 / push」时，默认两条轨都做**，让私有仓保持完整超集、公开仓保持干净子集。两轨相互独立，**可用并行子代理各跑一轨**（不同分支/worktree/远端，互不冲突；但公开轨的泄漏扫描是强制闸门）。

**轨 1 — 私有 origin（全量，简单）**
```bash
git status                      # 先确认无 .env / .env.bak*（已 gitignore，应不出现）
git add -A
git commit -m "..."
git push origin main
```
私有仓拿本次**全部**改动（含 vibeloop/feedback 等私有功能）。

**轨 2 — 公开 public（挑拣，见下方「正确的公开发布流程」）**
把本次改动里**可公开的部分**挑到 `public-main`：整份私有文件跳过；混合文件逐块挑拣丢私有 hunk；泄漏扫描为空后 fast-forward push。

**判断某文件/改动进不进公开仓：**
- **整份私有文件（永不进公开仓）**：`vibeloop.yaml`、`scripts/vibeloop_notify_relay.py`、`docs/vibeloop-cloud-ops.md`、`docs/repo-publishing.md`、`CLAUDE.md`、`tests/test_notify_relay.py`。
- **混合文件（逐块挑拣，只带公开 hunk）**：`server.py`（丢 `feedback_url`/`STUDIO_FEEDBACK`）、`static/index.html|shared.js|main.js|style.css`（丢反馈入口：`feedbackLink` 注册与 `loadConfig` 的 feedback_url 逻辑；2026-07-22 起 `app.js` 已拆分为 ES modules，其余 `static/*.js` 无私有内容可整份进公开仓）、`README.md`（丢「反馈问题」段）、`docs/agent-prerequisites.md`、`scripts/studio_web.py`（端口 8765↔0 属内部差异，按目标保留）。
- **其余**（引擎、studio 核心、ASR、通用文档、测试）→ 公开。

> 现状漂移备忘：`tests/test_ffmpeg_export_integration.py` 是非私有测试，但目前只在私有仓、公开仓缺；下次公开轨可顺带补上。

## ⚠️ 旧同步方法已废弃且危险

历史上记录过用 `git commit-tree $(git rev-parse HEAD^{tree}) -p public-main ...` 把**整棵 dev 树** squash 到 public。**现在这样做会把上面的私有功能全部泄漏到公网**（dev main 自 2026-07-14 起加入了 vibeloop/notify/feedback）。**不要再用整树同步。**

## ✅ 正确的公开发布流程（逐功能挑拣）

用独立 git worktree 检出干净的 `public-main`，只把要公开的功能加上去：

```bash
# 1. 检出干净的 public-main 到独立 worktree（不扰动 dev 工作区）
WT=/tmp/public-main-wt
git worktree add "$WT" public-main

# 2. 把要公开的「新文件」整份拷进去（自包含、无私有内容的才行）
#    例：video2md ASR = video2md.py / asr_runner.py / bin/mp4-md-* / .env.example /
#        scripts/transcribe_media_recorded.sh / tests/test_video2md_* 等

# 3. 对 server.py / README.md / docs/agent-prerequisites.md 这类「混合文件」，
#    在 worktree 里【逐块手改】——只带目标功能的 hunk，绝不带 feedback/vibeloop。

# 4. 泄漏扫描：必须为空
cd "$WT"
find . -path ./.git -prune -o -type f \( -name '*.py' -o -name '*.md' -o -name '*.yaml' \
  -o -name '*.sh' -o -name '*.js' -o -name '*.html' -o -name '*.css' \) -print \
  | xargs grep -niE "vibeloop|notify.?relay|STUDIO_FEEDBACK|反馈闭环|feedback_url|通知中继"

# 5. 确认没有 .env / .env.bak（只应有 .env.example，且全是空 KEY= 模板）
ls -la .env .env.bak* 2>/dev/null

# 6. worktree 内跑测试
PYTHONPATH=src python3 -m unittest discover -s tests

# 7. 提交 + fast-forward 推公开仓（【绝不 force push main】）
git add -A && git commit -m "feat: ..."
git push public public-main:main

# 8. 清理
cd - && git worktree remove "$WT" --force
```

`.gitignore` 的 `.env` / `.env.bak*` 条目必须先于任何 `.env` 提交存在（公开仓的 .gitignore 也要有）。

## ASR 二进制（vendored）来源与重建

- 默认 ASR 走 `bin/mp4-md-*`，vendor 自 https://github.com/wangjialiang678/video2md-cli （`--emit-json` flag 在该仓 `cmd/mp4-md` + `internal/transcriptjson`）。
- 重建（本机 Go）：
  ```bash
  cd <repo_root>
  GOOS=darwin  GOARCH=arm64 go build -trimpath -o <studio>/bin/mp4-md-darwin-arm64     ./cmd/mp4-md
  GOOS=windows GOARCH=amd64 go build -trimpath -o <studio>/bin/mp4-md-windows-amd64.exe ./cmd/mp4-md
  ```
- 二进制是编译产物，随仓库分发（用户拍板 vendor，自包含免安装）；video2md-cli 更新后需手动重建同步。

## 网络

大陆网络下 `git push` 偶发 SSL 失败，重试即可（代理 `127.0.0.1:7897`）；gh CLI 常 TLS 超时，改用 git 命令重试。
