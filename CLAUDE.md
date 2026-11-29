# AI视频剪辑工具（Paper Edit Studio）— 项目指令

> ⚠️ 本文件是**私有**项目指令，**永远不要同步到公开仓** paper-edit-studio。

## 双仓库：提交前必读

本仓库有两个远端，**内容不对等**：

- `origin` = https://github.com/wangjialiang678/ai-video-paper-edit —— **私有 dev**，含全部功能。
- `public` = https://github.com/wangjialiang678/paper-edit-studio —— **公开**，干净历史，只含可公开的核心功能。

**用户说「提交 github」= 双仓库同步（两条轨都做）：**
- **轨 1 — 私有 origin（全量）**：`git add -A`（先确认无 `.env`/`.env.bak*`）→ commit → `git push origin main`。私有仓是**完整超集**，拿全部改动。
- **轨 2 — 公开 public（挑拣）**：worktree 检出 `public-main` → 把本次改动里**可公开的部分**加上去（整份私有文件跳过；混合文件逐块挑拣，丢掉私有 hunk）→ **私有关键词泄漏扫描（必须为空）** → 跑测试 → `git push public public-main:main`（fast-forward）。
- 两轨相互独立（不同分支/worktree/远端），**可用并行子代理**各跑一轨；但泄漏扫描是公开轨的强制闸门，务必在 push 前通过。
- 完整步骤与私有排除清单见 [docs/repo-publishing.md](docs/repo-publishing.md)。

**铁律：**
- **绝不 `git push public main`**（会把私有功能推上公网），**绝不 force push 任何 main**。
- **绝不进入公开仓的私有内容**：`vibeloop.yaml`、`scripts/vibeloop_notify_relay.py`、`docs/vibeloop-cloud-ops.md`、`docs/repo-publishing.md`、本 `CLAUDE.md`、`tests/test_notify_relay.py`、server.py/static 的**反馈入口**（`STUDIO_FEEDBACK_URL`/`feedback_url`）、真实人名/截图/第三方版权全文。
- 提交任何东西前先 `git status`：**`.env`、`.env.bak*` 含真实密钥，永不 stage**（已 gitignore）。

## 分工规则（用户拍板，2026-07-23）

- **后端一律派 Codex**（codex-worker skill / tcd 驱动，模型 gpt-5.6-sol + xhigh）：`src/cutpoint_lab/**`、`tests/**` 的实现类任务打包派发（契约摘要 + 指向设计文档 + 交付物清单 + 测试门槛）。
- Claude 负责：前端（`studio/static/**`）、提示词内容、集成验收（全量测试 + 浏览器端到端）、code review、双仓提交、文档同步。
- 小修（几行内的 bug fix / 配置改动）不必开 Codex 包，Claude 直接改。

## ASR（默认已换 video2md）

- 默认走内置 `bin/mp4-md-*`（video2md，DashScope fun-asr，**免 OSS，只需 `DASHSCOPE_API_KEY`**，mac+win 自包含）。
- 旧版自建 OSS 路径保留在 `--asr-script scripts/transcribe_media_recorded.sh`。
- 二进制 vendor 自 https://github.com/wangjialiang678/video2md-cli ，重建命令见 [docs/repo-publishing.md](docs/repo-publishing.md)。

## 网络

大陆网络 `git push` 偶发 SSL 失败，重试即可（代理 `127.0.0.1:7897`）。

## 云端开发约定（2026-07-24 创始人拍板）

- **权威副本在东京服务器** `/home/ubuntu/apps/ai-video-paper-edit`，提交即自动推 GitHub（post-commit/post-merge hook）。本机与其他副本 pull-only，不直接向 origin main 推送。
- **服务器只有权威副本，没有运行环境**（2026-07-26 实测）：`/home/ubuntu/apps/ai-video-paper-edit` 无 `.venv`、无 `uv`、系统 python 未装项目依赖，无法直接跑测试或导出。机器上运行的 `vibeloop-paperedit` / `vibeloop-notify-relay` / `vibeloop-workbench` 三个 systemd 服务属于反馈闭环，与剪辑管线无关。机器已有 ffmpeg 6.1.1。
- CI 矩阵盖 Linux+Windows，macOS 手动触发。
- **Owner 指定的真实测试素材**在服务器 `~/paperedit-fixtures/`（不入 git、0700）；配套金标准文件（owner 认可的转写/EDL）用于回归评测。涉及真实 ASR/LLM 调用的评测属于独立 opt-in 套件，不混入默认离线测试。
- 云端验证不了的（真实素材观感、studio 界面视觉、剪辑质量）：交付时必须附「验了什么/没验什么」清单，本地 pull 后由人验收。
