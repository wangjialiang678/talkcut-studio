# Playwright 真实网页 / 滚动录屏 / 终端例证取证（`--sources proof`）

通过 `$PE broll plan <project_id> --sources proof --json` 规划取证槽位、经 `$PE broll review <project_id> --serve --open`（Gate B）锁定后，由 `$PE broll fetch <project_id> --json` 驱动 `plugins/broll_engine/` 沙箱执行 Playwright 取证。

## 1. 四种取证子模式

| 子模式 | 触发入口 | 输出产物 | 核心能力 |
|---|---|---|---|
| **`url-shot`** | `pe broll plan <id> --sources proof --json` → `pe broll fetch <id> --json` | 2× 高 DPI PNG + `.meta.json` | 支持精准裁取单元素（如 GitHub README 卡片、Benchmark 表）、高亮框坐标回传与弹窗净化 |
| **`url-scroll`** | `pe broll plan <id> --sources proof --json` → `pe broll fetch <id> --json` | **恒定 30fps `bt709` 静音 H.264 MP4** | 按 `easeInOutCubic` 缓动平滑滚动（首尾各停 `0.5s`），经 FFmpeg 强制转 CFR `30fps`、`yuv420p`、`-an`，彻底规避 VFR 掉帧 |
| **`term-card`** | `pe broll plan <id> --sources proof --json` → `pe broll fetch <id> --json` | 2× macOS 风格终端/代码卡 PNG | **真实性铁律：只接受真实命令输出文件或真实代码文件，严禁编造虚假终端结果**；支持错误红/警告琥珀/品牌荧光行高亮 |
| **`batch`** | `pe broll fetch <project_id> --json` 自动触发 | 批量生成全部已锁定 `proof` 槽位 | 单槽异常隔离，失败清单汇总 JSON 输出 |

## 2. DOM 框选高亮与品牌外壳联动

- **DOM 精准坐标回传（默认）**：传入 `--highlight-selector` 或 `--highlight-text` 时，通过 `getBoundingClientRect()` 回传归一化坐标 `boxes: [[x, y, w, h]]` 与推荐推近焦点 `focus`，写入 `broll_plan.json` 供 `video-polish` 渲染动态高亮框与 KenBurns 慢推近。
- **静态烧入模式（`--bake-highlight`）**：纯 Track A 极速出片时可直接在截图前注入高亮边框与聚光压暗（`spotlight`）。
- **弹窗净化与品牌联动**：截图前自动注入净化 CSS 隐藏常见 Cookie Consent / 客服浮窗并解除锁滚；自动读取 `brand_profile.json` 同步暗/亮主题（`color_scheme`）、品牌强调色与圆角阴影，可选 `--frame browser` 套极简域名顶栏。

## 3. 浏览器启动优先级

优先复用本机系统 Chrome（`channel="chrome", headless=True`），免去首次下载 300MB 独立 Chromium；不可用时回退 Playwright 内置 Chromium；两者均缺时给出明确安装命令 `uv run --project plugins/broll_engine playwright install chromium`。

## 4. 合规与反爬 / CAPTCHA 安全底线（严禁违反）

1. **仅抓公开网页、本地 HTML/Markdown 渲染页或用户本机合法内容**，严禁尝试绕过登录墙或抓取未授权私密页面。
2. **严禁绕过或破解任何反爬与人机验证**：页面加载后自动检测 HTTP `403/429` 或页面特征（`cf-turnstile`、`g-recaptcha`、`h-captcha`、`Verify you are human`、`Just a moment...`）。一旦命中，**立即中止抓取、绝不重试、绝不点击或计算绕过**，将该槽位状态标为 `status: "blocked_by_gate"`，在 Contact Sheet 中提示用户「该页面存在验证墙，请自行截图后指定本地文件，或一键改用 `graphic` 图解卡」。
