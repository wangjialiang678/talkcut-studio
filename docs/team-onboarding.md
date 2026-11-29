# # TalkCut Studio 团队上手与配置指南

> **TalkCut Studio** 是全栈自研、**零外部 Skill 依赖**的专业级 AI 视音频精剪、视觉包装与空镜编排套件。  
> 本手册面向团队新加入成员与协作创作者，提供从零开始极速配置、离线无 Key 模式使用、品牌规范定制与常见问题排障的完整说明。

---

## 一、3 分钟快速环境安装

TalkCut Studio 运行在 macOS / Linux / Windows 平台上。推荐搭配 Apple Silicon Mac 或具备 NVIDIA GPU / 高性能 CPU 的开发机使用。

### 1. 基础系统依赖安装

#### macOS (推荐)
```bash
# 安装系统音视频编解码核心与新一代 Python 包管理器 uv
brew install ffmpeg uv
```

#### Linux (Ubuntu/Debian)
```bash
sudo apt update && sudo apt install -y ffmpeg
curl -LsSf https://astral.sh/uv/install.sh | sh
```

#### Windows
```powershell
winget install Gyan.FFmpeg
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

---

### 2. 仓库初始化与自研 Skill 同步

在终端进入项目根目录：

```bash
# 1. 虚拟环境与依赖极速同步
uv sync

# 2. 同步 3 个自研 Agent Skill 到本地开发环境 (~/.agents/skills)
python3 scripts/sync_skills.py --mode link

# 3. 运行环境健康体检并完成默认目录初始化
python3 scripts/pe.py doctor --init
```

> **提示**：`python3 scripts/pe.py` 也可以通过添加软链接或 alias 直接以 `pe` 调用：
> ```bash
> alias pe="python3 $(pwd)/scripts/pe.py"
> ```

---

## 二、运行模式选择：有 Key 云端 vs 无 Key 离线

TalkCut Studio 具备**自适应双模 ASR 与 AI 架构**，无需强行绑定云端 API。团队可根据工作场景自由选择：

```mermaid
graph TD
    A[启动转写任务] --> B{是否存在 DASHSCOPE_API_KEY ?}
    B -- 有 Key (默认) --> C[云端百炼转写: qwen-audio-3.1-asr-flash-filetrans]
    B -- 无 Key / 强制本地 --> D{探测硬件环境}
    D -- Apple Silicon (M1/M2/M3/M4) --> E[本地 MLX Qwen3-ASR: 零上传/极速并发]
    D -- Intel Mac / x86 CPU / Linux --> F[本地 Sherpa Paraformer: 稳健兼容]
```

### 模式 A：无 Key 离线隐私模式 (强烈推荐 Apple Silicon 开发者)
**零 API Key、零数据出境、零账单消耗**，所有转写、切点计算、断句与声学导出全部在本地芯片运行：

```bash
# 复制环境变量模板
cp .env.example .env

# 设置强制本地运行模式
# 编辑 .env:
# ASR_MODE=local
# ASR_LOCAL_ENGINE=auto

# 执行转写（自动激活 MLX / Sherpa 插件沙箱）
pe transcribe 访谈原片.mp4 --asr-mode local
```

- **Apple Silicon Mac**：自动调用基于 Apple 统一内存优化的 `mlx-qwen3-asr` 引擎，转写速度达 15×-30× 实时播放速度。
- **Intel Mac / Windows / Linux 兜底**：自动调用纯 CPU 优化的 `sherpa-paraformer`，内存开销低且完全离线。

### 模式 B：有 Key 高性能云端模式
适合需要长视频大批量切片、使用云端大模型做复杂金句挑选与语义理解的场景：

1. 访问 [阿里云百炼控制台](https://bailian.console.aliyun.com/) 申请 API-KEY；
2. 在 `.env` 中填入：
   ```ini
   DASHSCOPE_API_KEY=your_dashscope_api_key_here
   ASR_MODE=auto
   ```
3. 享受云端百炼 `qwen-audio-3.1-asr-flash-filetrans` 词级时间戳、高精度说话人分离与云端热词表同步。

---

## 三、网络与国内镜像加速配置

在国内网络环境下首次拉取模型或安装插件时，推荐配置国内镜像：

### 1. Hugging Face 权重下载镜像
在 `.env` 中确认已配置：
```ini
HF_ENDPOINT=https://hf-mirror.com
```

### 2. PyPI 与 Python 包加速
`uv` 原生支持清华源等镜像：
```bash
export UV_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
```

---

## 四、团队频道与品牌视觉规范定制 (`brand_profile.json`)

TalkCut Studio 拥有完善的品牌安全与视觉防火墙机制。所有视觉包装、安全区限制、主副配色与文案门禁均由品牌配置文件管理，**严禁在配置文件中写入任何敏感密钥**。

### 1. 查看与初始化品牌模板
```bash
# 查看当前生效的品牌规范
pe brand show

# 从内置模板初始化一个新品牌 (如 superbrain)
pe brand init --template standard --name superbrain
```

### 2. 核心品牌配置项说明 (`~/.talkcut/brands/default.json`)
```json
{
  "brand_id": "superbrain",
  "theme": {
    "palette": {
      "primary": "#E2A83B",      // 品牌金色进度条与高亮
      "secondary": "#FFFFFF",    // 正文主色
      "accent": "#F59E0B",       // 强调色
      "background": "#0D0F12"    // 深色基底
    },
    "fonts": {
      "heading": "PingFang SC",
      "body": "PingFang SC"
    }
  },
  "safe_zones": {
    "preset": "universal_cn",   // 三端通用安全区（防抖音/小红书/视频号右侧与底部遮挡）
    "top_margin_ratio": 0.12,
    "bottom_margin_ratio": 0.20
  },
  "watermark": {
    "enabled": false,
    "text": "@TalkCut"
  }
}
```

---

## 五、团队私房空镜库与 NAS 协同

在团队多人协同制作视频时，重复下载相同主题的空镜不仅浪费流量且素材风格容易脱节。TalkCut 提供了本地私房空镜库（基于 SQLite FTS5）与团队 NAS Sidecar 挂载方案：

### 1. 扫描个人历史剪辑积累
```bash
# 初始化个人本地空镜库 (~/.talkcut/broll-library/)
pe broll-lib init

# 增量扫描个人素材目录（SHA-256 智能去重 + 抽帧打标 + 存入全文检索索引）
pe broll-lib scan ~/Movies/MyBrolls/ --vlm cloud
```

### 2. 挂载团队只读共享 NAS
```bash
# 将公司 NAS 或共享同步盘挂载为只读素材源
pe broll-lib mount /Volumes/TeamNAS/GlobalBroll --name team-archive --readonly

# 增量同步团队索引缓存
pe broll-lib sync

# 毫秒级检索团队素材
pe broll-lib search "工程师 讨论 技术方案" --orientation landscape
```

---

## 六、常见问题排障 (FAQ)

### Q1: 运行 `pe` 提示找不到命令？
**解答**：请确保使用 Python 3 运行脚本：`python3 scripts/pe.py <子命令>`，或在您的 `~/.zshrc` 或 `~/.bashrc` 中配置别名：
```bash
alias pe="python3 $(pwd)/scripts/pe.py"
```

### Q2: 离线 ASR 首次运行速度较慢？
**解答**：首次运行本地 ASR 时，系统需拉取模型权重（约 260MB–1.4GB）。请确保已在 `.env` 中设置 `HF_ENDPOINT=https://hf-mirror.com` 加速下载。下载完成后权重将被缓存至本地，后续转写均为纯离线秒级拉起。

### Q3: 运行测试或导出视频提示找不到 `smartcut`？
**解答**：系统采用 `uv` 管理虚拟环境，请确保在运行测试或使用进阶导出功能时使用 `uv run` 执行：
```bash
uv run scripts/run_tests.py
```

### Q4: 封面抠图提示 `Swift/Vision [WARN]`？
**解答**：高精度人像抠图插件在 macOS 上依赖系统自带的 `/usr/bin/swift` 与原生 Vision.framework。如果未安装 Xcode 命令行工具，请在终端执行：
```bash
xcode-select --install
```
非 macOS 平台或缺失 Swift 环境时，系统会自动优雅降级为纯色/虚化背景方案。

### Q5: 团队成员导出的成片样式不一致？
**解答**：请确保团队共享并同步了相同的 `brand_profile.json`。可以通过以下命令将标准配置文件导出并同步给团队：
```bash
pe brand sync --export ./team_brand.json
```
各成员执行 `pe brand sync --import ./team_brand.json` 即可实现全团队视觉输出的绝对一致。
