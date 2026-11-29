# 免版权多源 API、英文动作词转译、VLM 复审与飞轮沉淀

## 1. 中文概念 → 英文视觉动作词转译

国外素材库对中文检索及抽象商业术语质量极差。每个槽位固定转译为 **3 组 4–8 词动作导向英文检索词**：
1. `primary_action`（主体 + 具体动作 + 光线）：如 `"person typing laptop glowing screen dark studio"`；
2. `detail_closeup`（手部/物体微距特写，防抢镜正脸）：如 `"close up hands on mechanical keyboard monitor light"`；
3. `ambient_fallback`（宽泛氛围兜底词）：如 `"modern minimal workspace night desk lamp"`。

**抽象词黑名单硬拦截**：禁止出现 `empowerment`, `synergy`, `efficiency`, `strategy`, `innovation`, `solution`, `transformation`, `ecosystem`, `paradigm`, `methodology`, `abstract concept`, `ai brain`, `digital matrix`, `business success`。无 LLM 时内置 300+ 中英视觉词典兜底。

## 2. 四源并发检索、限流与合规红线

密钥统一按白名单顺序读取：**进程环境变量 → 仓库 `.env` → `~/.claude/api-vault.env`**（绝不打印、绝不写入 `broll_plan.json`）。单源超时 `8.0s`，异常完全隔离。

| Provider | 优先级 | 环境变量 | 限流与画幅筛选 | 合规硬要求 |
|---|---|---|---|---|
| **Pexels** | P0 主力视频 | `PEXELS_API_KEY` | `200 req/hr`，剩余 `< 15` 自动切 Pixabay；优先 **1080p MP4**，显式排除 4K 与 <720p | 保存 `author / source_url / license`；缩略图下载到本地 `cache/stock_thumbs/` |
| **Pixabay** | P1 备用视频 | `PIXABAY_API_KEY` | `100 req/min`；客户端严格检查 `height > width` 滤竖屏，优先接近 1080p | **双合规**：① JSON 响应本地缓存 `TTL >= 24h`；② **严禁盗链**，预览图全部本地化 |
| **Coverr** | P2 电影感补充 | `COVERR_API_KEY` | `50 req/hr`，仅在前两源候选不足或 `--cinematic` 时启用；按 `is_vertical` 过滤 | 保存署名与来源 ID，预览图本地化 |
| **Unsplash** | P3 静图补充 | `UNSPLASH_ACCESS_KEY` | `50 req/hr`；视频源 `< 2` 或偏好静物/建筑时启用，取 `urls.regular`（1080px） | **双规范**：① 仅在锁定 `fetch` 时回调 `download_location`；② 自动附 `kenBurns (1.0→1.12)` 推拉动效 |

## 3. 低成本缩略图 VLM 四维复审（零高清浪费）

选片前**绝不下载数百 MB 原片**，仅取每候选 3 帧低清缩略图拼成 ~40KB JPEG（每槽最多审 6 个）进行四维打分：
- `relevance`（语义贴合，权 0.45）、`cleanliness`（画面干净无杂物，权 0.25）、`face_safety`（无抢镜正脸，权 0.15）、`tone_harmony`（色调协调，权 0.15）。
- **硬淘汰门禁**：`has_watermark_or_text == true` 一票否决；`has_frontal_face == true`（且未允许）一票否决；`relevance < 3.0` 淘汰；加权总分 `< 3.2` 淘汰。
- 无云端与本地 VLM 时跳过复审，并在 Contact Sheet 挂出黄色提示「未经 VLM 复审，请人工目检」。

## 4. 飞轮沉淀闭环（越用越快、外网消耗趋零）

`pe broll fetch` 下载已锁定槽位高清流并经 `ffprobe` 验流后，自动同步归档到 `~/.talkcut/broll-library/media/flywheel/YYYY/MM/<sha256[:12]>_<slug>.<ext>`，直接复用本次 VLM 标签写入 `library.db` + `assets_fts`（零额外 VLM 成本），并记录 `attribution_json` 与 `usage_history`。
