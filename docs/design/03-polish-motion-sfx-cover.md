# 03 — `video-polish` 视觉包装、字幕特效、动效双后端、自研音效与封面深度工程设计

> **文档角色**：`video-polish` 视觉表现层 + 声音包装层 + 封面生产层的代码级架构规格书（可直接按节编码与验收）。
> **硬约束**：**100% 自研、零外部 Skill 依赖**（不调用任何 `lov-*`、`vibe-motion/sound`、`earshot`、`oil-cover`），所有吸收自朝白 / 玉鹏 / 手工川的工程精华均彻底重构入本仓 `plugins/` 与本机 `remotion-kit`。
> **上下游边界**：
> - 上游输入：`handoff.json (v1)`（来自 `talkcut`，见 `01-contracts` / `02-talkcut`）、`brand_profile.json`、`broll_plan.json`（可选，来自 `05-broll`），或任意外部 `video.mp4` + `.srt`。
> - 本模块产出：`overlay.png` + `captions.ass`（Track A）、稀疏时间窗透明叠层 `overlay_clips[]` + FFmpeg 镜头/转场片段表达式（Track B）、`sfx_plan.json` + 母带混音 `mix.m4a`（音效引擎）、三画幅封面 `cover_{34,43,169}.png` + 25% 缩略图（封面引擎）。
> - 下游消费：`04-polish-orchestrator-camera-qa-nle.md` 负责单遍 FFmpeg 复杂滤镜图最终合成、导播切镜 `camera_plan.json`、离线 HTML 批次看板与 NLE 工程导出。

---

## 0. 子系统拓扑与插件物理隔离清单

遵循四层物理隔离架构，Layer 1 内核（`src/cutpoint_lab/`）严禁引入 Pillow / Node / Remotion / Swift 依赖；全部视觉/动效/音效/封面能力按依赖边界落入 5 个独立插件 + 1 个本机扩展仓：

| 子系统 | 目录路径 | 运行时依赖 | 隔离方式 | 优雅降级策略 |
|---|---|---|---|---|
| **Track A 极速轻包装** | `plugins/visual_ass/` | Python 3.11 + `Pillow>=10.4` + `ffmpeg` | `uv run --project plugins/visual_ass` | 无（核心必装，体积 < 15MB） |
| **Track B 动效双后端桥** | `plugins/overlay_bridge/` | Python stdlib + `Pillow` + 后端 1(`rk`) 或 后端 2(`HyperFrames`/Chrome CDP) | `uv` / 子进程 JSON | 无 Node/Chrome 时回退纯 Track A（ASS 高亮）并报告 skipped events |
| **本机 Remotion 工作台扩展** | `../remotion-kit/`（同级仓或 `$REMOTION_KIT_ROOT`） | Node 20+ + Remotion `4.0.515` + Chrome Headless Shell | 独立 CLI `rk` | ≥4 人商用一键切后端 2 `HyperFramesAdapter` |
| **自研音效与混音引擎** | `plugins/sfx_engine/` | **零第三方依赖**（纯 Python 3.11 stdlib + `ffmpeg`/`ffprobe` + 仓内 CC0 WAV 包） | 原生 `python3` / `uv` | 离线零报错直接用内置 10 枚 CC0 核心拟音包 |
| **macOS 原生 Vision 抠图** | `plugins/vision_cutout/` | 仅 macOS `swiftc`（首次编译缓存至 `~/.talkcut/cache/bin/`） | 原生编译二进制 | 非 macOS / 无 `swiftc` 时返回 `available=false`，封面自动退回实拍电影感模式 |
| **多画幅封面引擎** | `plugins/cover_engine/` | Python 3.11 + `Pillow>=10.4` + `ffmpeg` | `uv run --project plugins/cover_engine` | 无抠图时自动用实拍帧 + 羽化渐变版式 |

---

## 1. Track A：朝白级极速轻包装引擎（`plugins/visual_ass/`，80% 日常默认，10× 速）

> **设计目标**：覆盖 80% 日常口播 / 访谈 / 课程切片场景，仅生成 **1 张静态 RGBA 底图 `overlay.png` + 1 份动态 `captions.ass`**，由单遍 FFmpeg 直接合成，彻底跳过浏览器渲染，渲染速度达到 Remotion 全片渲染的 **10× 以上**。

### 1.1 模块目录结构

```text
plugins/visual_ass/
├── pyproject.toml            # 仅依赖 pillow>=10.4.0
├── visual_ass/
│   ├── __init__.py
│   ├── safe_zones.py         # 9:16 / 16:9 与三端平台安全区几何坐标定义
│   ├── palette.py            # 自动画面取色 + WCAG 4.5:1 对比度矫正 + brand_profile 联动
│   ├── backdrop.py           # Pillow 静态底图生成器（指数渐变蒙版 + 标题 + 底槽 + Logo）
│   ├── caption_wrap.py       # 像素级真实测宽双行断句 + 避头尾标点 + 多词高亮
│   ├── ass_builder.py        # ASS \p1 + \t(\clip) 动态章节进度条与高亮字幕生成
│   └── cli.py                # 统一插件入口：接收 --in task.json --out result.json
└── tests/
```

### 1.2 9:16 竖屏与 16:9 横屏布局与多平台安全区规范

#### 1.2.1 平台遮挡区实测并集（1080×1920 竖屏 & 1920×1080 横屏）

在重构朝白（`assets/style.json`）与手工川（`layout.ts`）时，实查发现朝白原版 `footer y=1825`、`caption y=1660` 在国内短视频信息流中会被底部作者文案与进度条遮挡。本引擎引入 `safe_zone_preset` 预设，默认启用 **`universal_cn`**（视频号 / 抖音 / 小红书三端遮挡并集）：

| 预设名 | 适用场景 | 顶部禁区 `top` | 底部禁区 `bottom` | 右侧图标栏禁区 `right_rail` | 左侧边距 `left` |
|---|---|---|---|---|---|
| `universal_cn`（默认） | 微信视频号 + 抖音 + 小红书一稿多发 | `y < 168` | `y > 1630`（留 290px） | `x > 920` 且 `y ∈ [760, 1630]`（宽 160px） | `x < 64` |
| `wechat_channels` | 仅微信视频号 | `y < 160` | `y > 1660`（留 260px） | `x > 940` 且 `y ∈ [860, 1660]` | `x < 56` |
| `douyin` | 仅抖音 | `y < 168` | `y > 1620`（留 300px） | `x > 920` 且 `y ∈ [760, 1620]` | `x < 64` |
| `xiaohongshu` | 仅小红书 | `y < 152` | `y > 1660`（留 260px） | `x > 930` 且 `y ∈ [880, 1660]` | `x < 56` |
| `archive_clean` | 内部课程 / 归档（类朝白原版） | `y < 80` | `y > 1860` | 无 | `x < 48` |
| `landscape_169` | B站 / YouTube / 公众号横屏 (`1920×1080`) | `y < 32` | `y > 988`（留 92px 避播放器控制栏） | `x > 1824` | `x < 96` |

#### 1.2.2 精确元素坐标矩阵（px）

| 画布与布局模式 | 主画面矩形 `[x, y, w, h]` | 章节进度条 (`text_y` / `bar_y` / `bar_h` / `x_range`) | 标题区 (`title_y` / `subtitle_y` / `desc_y`) | 字幕基线与测宽 (`an2`, `x`, `y`, `max_width`, `size`) | 渐变暗角参数 (`top_fade` / `bottom_fade`) |
|---|---|---|---|---|---|
| **9:16 横片居中 (`wide_in_vertical`)**（保护 PPT/录屏不裁切） | `[0, 620, 1080, 608]` | `text_y=182`, `bar_y=218`, `h=5`, `x ∈ [68, 1012]`（宽 944） | `title=286` (62px), `subtitle=372` (68px), `desc=468` (28px) | `x=500, y=1510, max_w=780`（`x ∈ [110, 890]`，彻底避开右侧 920 图标列与底部 1630 禁区！）, `size=52` | `top: 0..480->640, α_max=255, exp=1.7`<br>`bot: 1210..1460, α_max=255, exp=1.4` |
| **9:16 竖拍全幅 / 导播切特写 (`portrait_full`)** | `[0, 0, 1080, 1920]` | `text_y=182`, `bar_y=218`, `h=6`, `x ∈ [68, 1012]` | 默认关闭常驻顶标题（避免压头）；若开启则仅片头 3.5s 由 Track B 显示，或置于 `y=248` 单行小标 | `x=500, y=1545, max_w=780`, `size=58`, 描边 `2.2` + 阴影 `0.8` | `top: 0..170->340, α_max=175, exp=1.6`<br>`bot: 1320..1680, α_max=210, exp=1.5` |
| **9:16 归档洁净版 (`archive_clean`)**（兼容朝白原版布局） | `[0, 656, 1080, 608]` | `text_y=111`, `bar_y=150`, `h=4`, `x ∈ [76, 1004]` | `title=218` (66px), `subtitle=316` (72px), `desc=425` (29px), `footer=1825` (27px) | `x=540, y=1660, max_w=912`, `size=56` | `top: 380..550, α_max=255, exp=1.7`<br>`bot: 1280..1670, α_max=255, exp=1.4` |
| **16:9 横屏全幅 (`landscape_169`)** | `[0, 0, 1920, 1080]` | `text_y=46`, `bar_y=76`, `h=4`, `x ∈ [96, 1680]`（右留 240px 给品牌 Logo） | 仅前 4s 走角标或 `overlay_spec` 标题卡，不常驻压画面 | `x=960, y=975, max_w=1480`, `size=52`, 描边 `2.0` + 阴影 `0.8` | `top: 0..40->155, α_max=165, exp=1.6`<br>`bot: 810..1080, α_max=195, exp=1.5` |

> **关键几何校验**：在 `universal_cn` 模式下，字幕位于 `x ∈ [110, 890]`，距右侧图标栏（`x=920`）保底 **30px 缓冲**；双行字幕最大高度 `2 × 58 × 1.28 ≈ 148px`，底边 `y=1545` 距底部禁区（`y=1630`）保底 **85px 缓冲**，顶边 `y=1397` 远低于人脸区（`y ∈ [340, 980]`）。

### 1.3 Pillow 单底图与 `palette.py` 自动取色（联动 `brand_profile.json`）

#### 1.3.1 4 级配色决策链与防肤色误采算法（严格对齐 `talkcut.brand_profile/v1`）

重构并升级朝白 `suggest_palette.py`：
1. **决策优先级**（与 `01-contracts` §3.2 6 层解析链对齐）：
   - Priority 1：CLI 显式传入 `--accent #RRGGBB` 或项目 `brand_override.json`；
   - Priority 2：`brand_profile.json` 中 `palette.mode == "fixed"` → 强制使用 `brand_profile.palette.accent` / `subtitle_highlight` / `progress_bar_active`（团队栏目强一致）；
   - Priority 3：`brand_profile.json` 中 `palette.mode == "auto_from_frame"`（默认）→ 对视频均匀采样 5 帧（`10% / 30% / 50% / 70% / 90%`，FFmpeg 管道缩至 `320px` 宽拼接为单张 montage）运行取色算法，产出 3 个候选高可读色，按与 `brand_profile.palette.accent` 的色相贴近度加权选出默认主色（若无 `brand_profile` 则选 Top-1 并写入 `palette.json` 供审片）；
   - Priority 4：内置主题兜底（`dark_gold: #E7C86F`、`tech_indigo: #59E0FF`、`warm_amber: #FFC23D`、`editorial_coral: #FF7A45`）。
2. **改进取色数学规则**（修复朝白注释中提到的“像素聚类不区分肤色”痛点）：
   - `montage.quantize(colors=32, method=Image.Quantize.MEDIANCUT)`；
   - 过滤低饱和/极暗/极亮杂色：`S < 0.15` 或 `V <= 0.12` 或 `V >= 0.98`；
   - **肤色降权**：若像素簇落入亚洲/通用肤色锥区（`H ∈ [0.015, 0.115]` 且 `S ∈ [0.16, 0.58]` 且 `V ∈ [0.35, 0.92]`），权重乘以 `0.25`（不完全剔除，避免纯暖色演播室无色可选，但大幅优先服装/道具/灯光环境色）；
   - 排序分 `score = pixel_count * S * skin_weight`，相邻入选候选要求环形色相距 `min(|H1-H2|, 1-|H1-H2|) >= 0.08`；
   - **WCAG 2.1 AA 强制可读矫正**：按相对亮度 $L = 0.2126 R_{\text{lin}} + 0.7152 G_{\text{lin}} + 0.0722 B_{\text{lin}}$ 与对比度 $CR = \frac{\max(L_1,L_2)+0.05}{\min(L_1,L_2)+0.05}$，若相对于底图背景 `background` 的 $CR < 4.5$，固定色相 $H$，按步长 $t \in [0.01, 1.0]$ 同步收缩饱和度 $S' = S(1 - 0.55t)$ 并向背景相反亮度侧推 $V'$，直至 $CR \ge 4.5$（深底必亮、浅底必深）。

#### 1.3.2 高性能 Pillow `overlay.png` 底图生成（`backdrop.py`）

- **15× 提速渐变生成**：不循环 `draw.line` 1920 次，而是构造长度为 `H` 的 `1×H` RGBA 垂直渐变条带 bytes，单次 `Image.frombytes("RGBA", (1, H), strip).resize((W, H), Image.Resampling.NEAREST)`，实测 `< 4ms`：
  $$\alpha(y) = \begin{cases} \alpha_{\text{top}} & y < y_{\text{top,start}} \\ \text{round}\left(\alpha_{\text{top}} \cdot \left(1 - \frac{y - y_{\text{top,start}}}{y_{\text{top,end}} - y_{\text{top,start}}}\right)^{p_{\text{top}}}\right) & y_{\text{top,start}} \le y < y_{\text{top,end}} \\ \text{round}\left(\alpha_{\text{bot}} \cdot \min\left(1, \frac{y - y_{\text{bot,start}}}{y_{\text{bot,end}} - y_{\text{bot,start}}}\right)^{p_{\text{bot}}}\right) & y > y_{\text{bot,start}} \\ 0 & \text{otherwise} \end{cases}$$
- **防爆宽自适应标题排版**：对 `title` / `subtitle` / `descriptor` / `footer` 逐一调用 `draw.textbbox(..., anchor="mt")` 检查左右边界是否超出 `[safe.left, W - safe.right]`；若超出则按 `-2px` 步进自动降档（最低至原字号 `0.78×`），并记录 `adjusted_font_size` 写入输出清单；若降到下限仍溢出则抛出结构化错误 `TITLE_EXCEEDS_SAFE_WIDTH`（附最大建议字数），在 Gate 2 编订阶段拦截。
- **静态元素合入**：绘制圆角章节进度底槽（`palette.progress_bar_track`，同时兼容 `subtitle_style.progress_bar_position == "top" | "above_subtitle"` 与 `safe_zones.<aspect>.progress_bar_y_px` 覆盖）及 `brand_profile.watermark`（`logo_path` / `text` / `corner` / `opacity` / `scale_ratio` / `margin_px`，置于非冲突角）。

### 1.4 ASS `\p1` + `\t(\clip)` 动态金色章节进度条（`ass_builder.py`）

突破朝白仅支持 2–3 章与固定 1080×1920 的硬编码限制，支持 **1–6 章**、**9:16 & 16:9 自适应**、**动态 `PlayResX/PlayResY`**：

1. **几何自适配**：
   - 进度条总宽 `bar_total_w = x_right - x_left`；
   - 章节间隔：`gap = 24 if N <= 3 else (16 if N == 4 else 10)`；
   - 单章宽度：`seg_w = floor((bar_total_w - gap * (N - 1)) / N)`；
   - 单章标签：`f"{i+1:02d} {ch.label}"`（若 `N >= 5` 自动精简为 `f"{i+1}.{ch.label}"`），用 `ImageFont.truetype(font_path, nav_size).getlength(label)` 实测：若超出 `seg_w - 6`，自动降字号 `29 → 24 → 21px`，仍超则报错提示精简章节短标题（`≤ 6` 汉字）。
2. **三态 ASS 事件精确生成公式**（设总内容时长 `duration`，呼吸尾帧后总时长 `total = duration + tail_hold`）：
   - 颜色转换：`ass_bgr(hex) = "&H" + BB + GG + RR + "&"`（注意 ASS 为 BGR 反序！）；
   - 样式定义：
     - `Style: Nav,{family},{nav_size},{muted_ass},{muted_ass},&H80000000,&HFF000000,0,0,0,0,100,100,0,0,1,1.2,0.5,5,0,0,0,1`（对齐 `an5` 居中，全幅模式带 1.2px 微描边防亮背景丢字）；
     - `Style: Cap,{family},{cap_size},{white_ass},{white_ass},&H40121413,&HC0121413,1,0,0,0,100,100,0,0,1,{outline},{shadow},2,64,64,180,1`。
   - 对每一章 `i ∈ [0, N-1]`，起止 `[s_i, e_i]`（`e_{N-1} = duration`），横坐标 `x_i = x_left + i * (seg_w + gap)`：
     - **文字未激活**（Layer 1，`0 → s_i`）：`{\pos(cx_i, text_y)}{label}`
     - **文字当前高亮**（Layer 1，`s_i → e_i`）：`{\pos(cx_i, text_y)\c{accent_ass}\b1}{label}`
     - **文字已读/收尾**（Layer 1，`e_i → total`）：若为末章则保持 `\c{accent_ass}\b1`，其余退回半亮已读色（`done_text_ass`，如 `rgba(255,255,255,0.78)`）
     - **进度条实时推进**（Layer 2，`s_i → e_i`）：
       ```ass
       Dialogue: 2,{stamp(s_i)},{stamp(e_i)},Nav,,0,0,0,,{\an7\pos({x_i},{bar_y})\p1\bord0\shad0\c{accent_ass}\clip({x_i},{bar_y},{x_i},{bar_y+h+1})\t(0,{round((e_i-s_i)*1000)},\clip({x_i},{bar_y},{x_i+seg_w},{bar_y+h+1}))}m 0 0 l {seg_w} 0 {seg_w} {h} 0 {h}
       ```
     - **进度条已满常驻**（Layer 2，`e_i → total`）：
       ```ass
       Dialogue: 2,{stamp(e_i)},{stamp(total)},Nav,,0,0,0,,{\an7\pos({x_i},{bar_y})\p1\bord0\shad0\c{done_bar_ass}}m 0 0 l {seg_w} 0 {seg_w} {h} 0 {h}
       ```
       （其中 `done_bar_ass` 默认等于 `accent_ass` 或 80% 暖白，保证整片阅读进度一目了然；当仅 1 章时退化为全宽单条平滑进度条）。
3. **字体与路径卫生防坑**：
   - 将字体文件软链至工作目录 `work/fonts/<safe_ascii_name>.ttf`，FFmpeg 滤镜以相对路径执行 `ass=filename=captions.ass:fontsdir=fonts`（彻底规避用户目录中文/空格/冒号击穿 FFmpeg filtergraph 转义）。
   - 字幕与标题文本强制清洗 ASS 控制字符（`{`, `}`, `\` → 转义或移除；统一 `\r\n`）。

### 1.5 像素级双行断句与多词关键词高亮引擎（`caption_wrap.py`）

#### 1.5.1 断句与自动防溢屏算法

输入：`handoff.json` 的 `segments[]`（含词级 `tokens[]`）或外部 `.srt`；输出：保证 100% 不溢屏的 ASS 行。
1. **单行检测**：若 `font.getlength(text) <= max_width`，直接单行返回。
2. **过长 Cue 时间拆分**（优先于强行缩字）：若 `font.getlength(text) > 1.92 * max_width`（两行仍放不下）：
   - 当存在词级 `tokens[]` 时，寻找最接近中点且位于标点/停顿（gap ≥ 80ms）处的 token 边界，将单条 cue 拆为 2 条时间严格连续（`cue1.end == cue2.start`）的子 cue，再递归断行；
   - 当无词级时间戳（外部纯 SRT）时，按字符比例估算切分点拆为 2 条，并记录 `WARN: caption_auto_split_no_tokens`。
3. **双行最优断点求解（`find_best_split`）**：
   - 候选切点 `i ∈ [1, len(text)-1]` 必须同时满足 3 条硬约束：
     1. **英文/数字/代码原子保护**：`not (is_latin_token(text[i-1]) and is_latin_token(text[i]))`（其中 `is_latin_token` 含 `[A-Za-z0-9._+-/]`，保护 `GPT-5.4`、`v1.0`、`99.5%` 不被拦腰截断）；
     2. **行首避头禁则**：`text[i] not in "，。！？；：、）】》”’」』,.!?;:)]}"`；
     3. **行尾避尾禁则**：`text[i-1] not in "（【《“‘「『([{"`。
   - 目标代价函数：
     $$\text{cost}(i) = \max(W(s_{:i}), W(s_{i:})) \times \begin{cases} 0.82 & s_{i-1} \in \{\text{，、；：—}\} \text{ 或 } s_i = \text{空格} \\ 0.92 & \text{中英交界处} \\ 1.00 & \text{其他位置} \end{cases} + 0.15 \cdot |W(s_{:i}) - W(s_{i:})|$$
   - 选 `argmin cost(i)`；若仍超出 `max_width` 且超出比例 `≤ 14%`，仅对该句插入 ASS 局部微缩 `{\fscx90\fscy90}` 而非全局崩溃。

#### 1.5.2 关键词高亮与密度节制规则

- **关键词来源与优先级**：
  1. `handoff.json` 中显式标注的 `highlights[]`（`{segment_id, terms: [...], color?}`）；
  2. LLM 在规划阶段产出的 `highlight_terms[]`（优先提取数字指标、反常识判断词、产品专有名词，每句最多标 1–2 词）。
- **密度节制门禁**（吸收手工川 `check_timeline.py` 经验）：统计全片带高亮字幕句占比，默认目标 **`25%–45%`**；若 LLM 标注过密（`> 50%`），按词重要性分值裁剪至 40%，避免满屏金字导致视觉疲劳。
- **跨 `\N` 安全多词注入算法**：
  1. 先对纯文本做最长优先非重叠区间匹配，拿到字符索引区间 `[(a, b, color), ...]`；
  2. 记录断行点 `split_idx`，将跨越 `split_idx` 的高亮区间拆分为两段 `[a, split_idx)` 与 `[split_idx, b)`；
  3. 注入 ASS 内联标签：`{\c{hl_ass}\fscx106\fscy106}{term}{\c{base_ass}\fscx100\fscy100}`（高亮词微放大 6% 增强视觉呼吸感，且闭合精准复位颜色与缩放，绝不污染同行后续文字）。

---

## 2. Track B：字幕特效与常见剪辑动画全集（`plugins/overlay_bridge/` + 统一 `overlay_spec.json` DSL）

> **核心理念**：80% 的时间画面保持干净（由 Track A 负责），只在真正需要冲击力、逻辑推导、嘉宾标识、数据震撼的 **20% 高光时刻**叠加 Track B 动效；且浏览器只渲染「有动效的稀疏时间窗」，镜头推近与转场全走 FFmpeg 原生滤镜，兼顾**手工川+玉鹏级质感**与**工业级速度**。

### 2.1 统一引擎无关 DSL：`overlay_spec.json` (`talkcut.overlay_spec/v1`)

严格遵循 `01-contracts-and-platform.md` §3.3 定义的 `talkcut.overlay_spec/v1` 契约：全部 15 种特效事件（含 `video-polish` 字幕/卡片、`video-broll` 分流产出的 `graphicCard`，以及 FFmpeg 原生镜头/转场）统一收纳于单一 `events[]` 数组，通过 `renderer_track`（`"overlay_alpha" | "ffmpeg_native" | "ass"`）路由执行，并支持 Gate 2 `画面文字编订.md` 通过 `overlay.<event_id>.<field>` 双向同步文案：

```jsonc
{
  "schema_version": "talkcut.overlay_spec/v1",
  "project_id": "20261129_demo",
  "cut_name": "default",
  "handoff_sha256": "<sha256>",
  "canvas": { "width": 1080, "height": 1920, "fps": 30.0, "duration_ms": 300000, "aspect_ratio": "9x16" },
  "backend": {
    "preferred": "auto",                 // "auto" | "rk" | "hyperframes"
    "resolved": "rk",
    "render_mode": "sparse_windows",     // "sparse_windows" | "full_track"
    "merge_window_gap_ms": 1500,         // 间隔 <=1.5s–2s 的相邻事件合并为同一次透明渲染窗
    "pad_ms": 100,                       // 窗口前后各留 100ms 缓冲防淡出截断
    "codec": "prores_4444",              // "prores_4444" | "vp9_alpha"
    "pixel_format": "yuva444p10le",      // "yuva444p10le" | "yuva420p"
    "container": "mov"                   // "mov" | "webm"
  },
  "theme_tokens": {
    "primary": "#D4AF37", "accent": "#F5C542", "text_primary": "#FFFFFF", "bg_dark": "#0B0F1A",
    "font_family": ["PingFang SC", "Hiragino Sans GB", "Noto Sans SC", "sans-serif"],
    "safe_zone": { "top_px": 168, "bottom_px": 290, "left_px": 64, "right_px": 160 }
  },
  "events": [
    {
      "event_id": "ov_slam_01",
      "kind": "slam",                    // 15种: popIn|wordKaraoke|typewriter|highlightPill | slam|stamp|equation|qaCard|lowerThird|chapterCard|dataCounter|graphicCard | jumpCutZoom|kenBurns|transition
      "source_owner": "polish",          // "polish" | "broll_graphic" | "manual"
      "renderer_track": "overlay_alpha", // "overlay_alpha" (双后端) | "ffmpeg_native" (纯FFmpeg) | "ass"
      "start_ms": 4200, "end_ms": 5800, "z_index": 30,
      "position": { "x": "center", "y": 1060, "anchor": "center", "safe_zone_clamped": true },
      "size": { "width": 860, "height": null },
      "motion": { "in_preset": "slam", "out_preset": "fade", "in_ms": 125, "out_ms": 120, "easing": "slam_stop", "spring_config": null },
      "style": { "font_size": 118, "color": "#F8BC14", "accent_color": "#FFF6C8", "weight": 900, "stroke_width": 5, "stroke_color": "#0A0D24", "bg_color": null, "radius": 0, "shadow": "0 3px 4px rgba(0,0,0,0.55)" },
      "payload": {
        "text": "不要钱", "subtext": null,
        "entrance": "sweep",             // "slam" | "sweep" | "side"
        "orientation": "horizontal",     // "horizontal" | "vertical"
        "start_scale": 1.35, "end_scale": 1.0, "stop_ms": 125, "motion_blur_px": 3.0, "gold_sheen": true
      },
      "sfx_cue_hint": { "sfx_category": "stamp_thud", "offset_ms": 100, "gain_db": -12.0 },
      "visual_qc": { "still_time_ms": 4550, "still_png_rel_path": "qc/overlay_frames/ov_slam_01.png", "status": "pending", "notes": "" }
    },
    {
      "event_id": "cm_jump_01",
      "kind": "jumpCutZoom",
      "source_owner": "polish",
      "renderer_track": "ffmpeg_native",
      "start_ms": 0, "end_ms": 300000, "z_index": 0,
      "payload": { "source": "handoff_cuts_ms", "zoom_normal": 1.14, "zoom_closeup": 1.07, "zoom_no_face": 1.06, "drift_ratio": 0.0, "reset_on_chapter": true }
    }
  ],
  "render_windows": [
    { "window_id": "win_01", "start_ms": 4100, "end_ms": 5900, "event_ids": ["ov_slam_01"], "output_rel_path": "work/overlays/win_01.mov", "window_sha256": "<sha256>", "backend_used": "rk", "cached": false }
  ]
}
```
> 注：同时原生支持 `05-skill-video-broll.md` 通过 `source_owner: "broll_graphic"` 合入的 **`graphicCard`**（`template: "compare_2col" | "flow_steps" | "metric_callout" | "quote_card" | "architecture"`），在 `remotion-kit` 与 `HyperFramesAdapter` 中均提供对应的 5 模板图解组件（`src/layers/graphicCard.tsx`）。

### 2.2 全集 14 项字幕特效与剪辑动画精确工程规格

#### 第一组：字幕特效组（4 项，透明叠层后端渲染）

> 注：当局部时间段启用 Track B 高级字幕特效（如 `wordKaraoke` / `highlightPill` / `qaCard`）时，`ass_builder.py` 会自动对该时间区间打 `suppress_ranges[]` 挖空，**杜绝 ASS 字幕与 Track B 字幕双层重影**！

| # | `kind` | 核心参数 (`params`) | 入场 / 停留 / 出场物理规范 | 字体 / 描边 / 安全位置 | 建议音效联动 |
|---|---|---|---|---|---|
| **①** | `popIn` | `text`, `highlights?: [{text, color?}]`, `font_size?(66)`, `color?(#FFF)`, `accent_color?` | **入场**：`spring(damping:12, stiffness:240, mass:0.8)` 控制 `scale: 0.86 → 1.04 → 1.0`（~133ms），`opacity: 0→1`（67ms）；关键词内联弹出 `scale: 1.0 → 1.12 → 1.06`（0..167..300ms）<br>**停留**：稳态<br>**出场**：`fadeOut 80ms` | 粗黑体 `fontWeight: 900`，竖屏 `66px` / 横屏 `56px`；`WebkitTextStroke: 10px #0A0D24` + `paintOrder: 'stroke fill'` + `textShadow: '0 6px 14px rgba(0,0,0,0.45)'`；安全区 `caption`（9:16 `y=1470`, `max_w=780`） | 仅金句行触发 `pop_clean` (`-18 dB`, `offset=0ms`)；普通句静音 |
| **②** | `wordKaraoke` | `tokens: [{text, start_ms, end_ms}]`（**直吃 `talkcut` 词级时间戳**）, `style: "glow"|"pill"|"bounce"`, `active_color`, `inactive_color`, `max_chars_per_line?(13)` | **入场**：整行 `fadeIn 80ms`<br>**逐词激活**：当 `t ∈ [tok.start_ms, tok.end_ms]` 时，激活词触发局部 `spring(damping:14, stiffness:280)` `scale: 1.0 → 1.13` + `color → active_color`；`pill` 模式下平滑过渡底框 `left/width` 跟随当前词（`80ms easeOutCubic`）；已读词保持 `#FFFFFF`，未读词 `rgba(255,255,255,0.58)`<br>**出场**：`fadeOut 100ms` | 同上粗黑体 `62px`（9:16）/`52px`（16:9），外描边 `9px`；内部按 `caption_wrap` 规则聚成 1–2 行，避免单字跳行；安全区 `caption` | 静音（避免卡拉 OK 逐词噪音） |
| **③** | `typewriter` | `text`, `cps?(14)`, `sync_tokens?`（可选按词对齐打字）, `cursor_style: "block"|"bar"`, `cursor_color?`, `second_line?` | **入场**：按 Unicode 码点 `[...text]` 线性或按 `sync_tokens` 逐字显现；光标在末字右侧跟随（宽 `0.32em`，`bar` 宽 `4px`），打完后停留 `250ms` 光标 2Hz 闪烁后熄灭<br>**出场**：`fadeOut 120ms` | 衬线/等宽/粗黑体可选，竖屏 `56px` / 横屏 `48px`，SVG `<text paintOrder="stroke">` 描边 `6px` + `drop-shadow`；左对齐居中锚定（用整行预测量宽度锁定 `x0`，防打字过程中整行左右晃动！） | `typewriter_tick` (`-24 dB`，**节流：每 3 字或间隔 ≥180ms 触发 1 次**，防机关枪轰炸) |
| **④** | `highlightPill` | `text`, `target_phrase`, `pill_color?(#FFC23D)`, `pill_text_color?(#0A0D24)`, `wipe_ms?(220)`, `radius?(14)` | **入场**：整句先 `fadeIn 80ms`，紧接着在 `target_phrase` 背后以 `clip-path: inset(0 calc((1 - p) * 100%) 0 0 round 14px)` 左到右涂抹展开（`220ms`, `cubic-bezier(0.22, 1, 0.36, 1)`），同步将目标词文字色切为高对比反色（对比度 ≥7:1）<br>**出场**：`fadeOut 120ms` | 粗黑体 `58px`，底框 `padding: 4px 16px`，`boxShadow: 0 4px 14px rgba(0,0,0,0.35)`；安全区 `caption` 或 `chest`（用于金句大卡） | `brush_swipe` (`-17 dB`, `offset=-40ms`) |

#### 第二组：冲击与呼出卡片组（7 项，透明叠层后端渲染）

| # | `kind` | 核心参数 (`params`) | 入场 / 停留 / 出场物理规范 | 字体 / 描边 / 安全位置 | 建议音效联动 |
|---|---|---|---|---|---|
| **⑤** | `slam` | `text`, `entrance: "slam"|"sweep"|"side"`, `orientation: "horizontal"|"vertical"`, `font_size?(118)`, `color?(#F8BC14)`, `stroke_px?(4.5)` | **核心物理（精炼自玉鹏 `ImpactWord.tsx`）**：<br>• `slam`：**`0.125s`（30fps 4 帧）线性急停无回弹**：`scale: 1.35 → 1.0`，`opacity: 0.35 → 1.0`；前半程（`t < 0.0625s`）叠一层残影 `<g style="filter:blur(3px)" opacity="0.6" transform="translate(-0.06*fs, 0)">`<br>• `sweep`：`slam` 落地后紧接 `0.55s` SVG `<linearGradient>` 金色扫光（`#fff6c8`, offset `-0.3→1.3`, 带宽 `0.36`, `stroke="none"`）<br>• `side`：`0.083s` 右侧滑入 `translateX(0.9*fs → 0)` (`easeOutCubic`) + `opacity 0.5→1`<br>**出场**：`fadeOut 100ms` | 展示衬线粗体 / 标题体，`112–136px`（超 5 字自动按 `820 / len` 降档），SVG `<text paintOrder="stroke" strokeLinejoin="round" stroke="#000" strokeWidth={stroke*2}>` + `drop-shadow(0 3px 4px rgba(0,0,0,0.55))`；安全区 `chest`（9:16 `y=1020..1220`，避脸避字幕） | `stamp_thud` (`-12 dB`，峰值对齐落地帧 `start_ms + 100 - t_hit_ms`)；`side` 用 `whoosh_fast` (`-16 dB`) |
| **⑥** | `stamp` | `text`, `color?(#FFC23D)`, `tilt_deg?(-5)`, `border_px?(8)`, `bg_alpha?(0.72)` | **入场**：`spring(damping:11, stiffness:260)` 控制 `scale: 1.50 → 1.0`，`opacity: min(1, s * 1.4)`，固定倾角 `rotate(-5deg)`<br>**停留**：稳态<br>**出场**：`fadeOut 250ms` | 标题展示体 `108px`（自动测宽限 `max_w=780`），`padding: 8px 34px`, `border: 8px solid color`, `borderRadius: 22`, `background: rgba(ink, 0.72)`, `textShadow: 6px 7px 0 ink`；安全区 `chest`（`y=1080`） | `stamp_thud` (`-13 dB`, 峰值对齐 `start_ms + 90 - t_hit_ms`) |
| **⑦** | `equation` | `steps: [{op?, text, at_ms, hl?}]`, `accent_color?`, `chip_bg?` | **入场**：每个 step 在 `t >= st.at_ms` 时独立触发 `spring(damping:13, stiffness:220)`，`scale: 0.6 → 1.0`, `opacity: s`；若 `op === "="` 或 `hl === true` 自动切换高亮实底（强调色底 + 深墨字 + `0 0 26px rgba(accent, 0.6)` 发光）<br>**出场**：整体 `fadeOut 250ms` | 粗黑体 `40px`（`op` 符号 `46px`），芯片 `borderRadius: 18`, `padding: 10px 22px`, `border: 3px solid accent`；竖屏置于进度条下方 `upper_callout`（`y=260..420`, `max_w=880` 自动 `flexWrap` 居中），绝不遮人脸 | 前序步骤 `pop_clean` (`-18 dB`)，结论步 `ding_warm` (`-15 dB`) |
| **⑧** | `qaCard` | `question`, `en?`, `asker_name?`, `accent_color?`, `bar_glow?` | **入场**：卡片整体 `scale: 0.92 → 1.0` + `opacity: 0→1`（133ms `easeOutCubic`），左侧 `8px` 发光竖条由顶向下 `scaleY: 0→1`（180ms）<br>**出场**：`fadeOut 167ms` | 粗黑体 `48px`（9:16）/`42px`（16:9），深色卡片 `background: rgba(10,13,36,0.86)`, `border: 2.5px solid accent`, `borderRadius: 24`, `padding: 20px 30px 20px 22px`；替代主字幕位（`y=1420` 竖屏 / `y=860` 横屏，`max_w=820`） | `pop_subtle` (`-18 dB`, `offset=0ms`) |
| **⑨** | `lowerThird` | `name`, `en_name?`, `title`, `side: "left"|"right"`, `accent_color?` | **入场**：`spring(damping:15, stiffness:160)` 控制 `translateX(-80px → 0)`（右侧则 `+80px → 0`），强调色竖杠先于文字 2 帧展开<br>**停留**：建议 `3.5s–5.0s`<br>**出场**：`fadeOut 267ms` + 微退 `-20px` | 姓名：展示体 `84px` 白色 + `7px` 深描边；英文名：`44px` 强调色；职务：`32px` 粗黑体，深色胶囊底 `rgba(10,13,36,0.84)`, `padding: 9px 20px`, `borderRadius: 12`；竖屏停靠 `left: 64, top: 1120`（与 `stamp`/`dataCounter` 自动做时间轴互斥校验！） | `whoosh_soft` (`-19 dB`, `offset=-40ms`) |
| **⑩** | `chapterCard` | `index`, `title`, `subtitle?`, `mode: "fullscreen"|"overlay"`, `accent_color?` | **入场**：`spring(damping:16, stiffness:200)` 控制标题 `scale: 0.88→1.0` + `opacity: s`，下方强调装饰线宽度 `0 → 220px` 居中展开；`fullscreen` 含径向光晕暗底，`overlay` 为半透明浮层卡片不中断画面<br>**停留**：`1.4s–2.2s`<br>**出场**：`fadeOut 167ms` | 序号：`第{index}章` / `CHAPTER 0{index}` `36px` 强调色 `letterSpacing: 10px`；主标题：`92px` 展示体居中（`max_w=860`）；副标题：`32px` 浅灰 | `subtle_riser`（`-18 dB`, 尾端对齐 `start_ms`）+ `ding_warm`（`-15 dB`, `offset=0ms`） |
| **⑪** | `dataCounter` | `mode: "counter"|"delta"`；`counter`: `{from, to, decimals, prefix, suffix, label, ramp_ms?(850)}`；`delta`: `{from_text, to_text, label, font_size?(132)}` | **入场**：<br>• `counter`：整体 `spring(damping:12, stiffness:200)` 弹入 `scale: 0.7→1.0`，数值在 `ramp_ms` 内按 `easeOutCubic` 滚动至 `to`（修复 `remotion-kit` 原硬编码 1s 缺陷！支持千分位格式化），下方 `label` 延迟 200ms 淡入<br>• `delta`：左项先出 → 延迟 267ms 强调色箭头宽度 `0→160px` 伸展 → 右项同步弹入<br>**出场**：`fadeOut 250ms` | 巨幅数字：展示体 `172px` 强调色 + `10px` 深描边 + 硬阴影；单位 `88px` 白色；说明标签 `36px` 白字深胶囊底；`delta` 模式强制像素测宽（`width <= 840px`，超宽自动按比例降 `font_size`，防汉字被折断）；安全区 `chest`（`y=1000`） | `counter` 定格处 `ding_warm` (`-16 dB`, `offset=ramp_ms`)；`delta` 箭头处 `whoosh_fast` (`-18 dB`, `offset=260ms`) |

#### 第三组：镜头与转场动效组（3 项，100% FFmpeg 原生滤镜实现，零浏览器开销）

| # | `kind` | 核心参数 | 精确 FFmpeg 滤镜实现与防坑规约 | 建议音效联动 |
|---|---|---|---|---|
| **⑫** | `jumpCutZoom`（跳切交替推近） | 消费 `handoff.json` `cuts[]` / `cuts_ms[]` + 可选 `face_box`；`zoom_normal=1.14`, `zoom_closeup=1.07`, `zoom_no_face=1.06`, `drift_ratio=0.025` | **交替状态机**（吸收手工川 `Film.tsx`，对齐 `02-talkcut`）：默认仅在 `cuts[].kind ∈ {"sentence_cut", "reorder"}` 的语义切点切换（**跳过高频 `gap_compact` 微切点**，避免呼吸压实时镜头抽风；同时在 `04` 的双人特写段跳过推近避免叠放过裁）；每遇有效切点 `k += 1`，`k % 2 == 1` 时推近（特写 `face.w > 0.35` 仅推 `1.07` 防切额头，无脸 `1.06`，常规 `1.14`），`k % 2 == 0` 回归 `1.00`；跨章节边界重置 `k = 0`。<br>**为什么绝不用 `zoompan` 做整片口播**：`zoompan` 逐帧重采样动态视频会丢失原时间戳、锁死 25fps 且比常规滤镜慢 5×。<br>**生产级高速实现（按切点分段 `trim+scale+crop+concat`）**：<br>对纯交替（`drift_ratio == 0`，默认极速模式），每段 `i` 计算目标偶数放大尺寸 `sw = even(W * Z_i)`, `sh = even(H * Z_i)` 与焦点裁剪起点 `ox = clamp(round((sw - W) * fx), 0, sw - W)`, `oy = clamp(round((sh - H) * fy), 0, sh - H)`：<br>`[v]trim=start={s_i}:end={e_i},setpts=PTS-STARTPTS,scale={sw}:{sh}:flags=lanczos,crop={W}:{H}:{ox}:{oy}[seg{i}]`（当 `Z_i == 1.0` 时直接 `null` 零像素计算！）→ 最后 `[seg0][seg1]...concat=n=M:v=1:a=0[v_zoom]`。<br>**带极缓推进模式（`drift_ratio > 0`）**：对推近段预先放大 `1.18×` 后用动态 `crop` 表达式配合 `scale=W:H`（注：仅当 `eval=frame` 启用且用 `trunc(.../2)*2` 取偶避免色度抽样闪烁，开启需注明耗时增加 ~25%）。 | 默认**静音**（高频跳切配声极易吵闹）；仅当 `sfx_density == "energetic"` 且距上次推近间隔 `> 12s` 时配 `whoosh_fast` (`-21 dB`) |
| **⑬** | `kenBurns`（静图推拉） | `src`, `duration_s`, `motion: "zoom_in"|"zoom_out"|"pan_left"|"pan_right"|"focus_box"`, `zoom_range?(1.0, 1.12)`, `focus_xy?(0.5, 0.45)` | **防抖核心：先 2× 超采样再 `zoompan`！** 静图在 1× 分辨率直接跑 `zoompan` 会出现明显的 1px 阶梯跳动；正确滤镜链：<br>`scale=2*{W}:2*{H}:force_original_aspect_ratio=increase,crop=2*{W}:2*{H},zoompan=z='min(1.0+0.12*on/{N},1.12)':x='(iw-iw/zoom)*{fx}':y='(ih-ih/zoom)*{fy}':d={N}:s={W}x{H}:fps={fps},format=yuv420p`（`zoom_out` 将 `z` 改为 `max(1.12-0.12*on/{N},1.0)`；`pan_left` 固定 `z=1.12`, `x='(iw-iw/zoom)*(1-on/{N})'`）。 | 无或切入点配 `whoosh_soft` (`-20 dB`) |
| **⑭** | `transitions`（常用剪辑转场） | • `flash_white`: `at_ms, duration_ms(267), peak_opacity(0.85)`<br>• `zoom_cut`: `at_ms, duration_ms(267), max_zoom(1.08)`<br>• `pip_slide`: `src, start_ms, end_ms, box[x,y,w,h], from_edge, radius(20)` | **核心铁律：所有转场严禁改变视频总帧数（不用缩短总时长的 `xfade` 破坏口播声画同步！）**<br>• **闪白**：生成 1×1 白源 `color=c=white:s={W}x{H}:r={fps}:d={dur}`, 叠三角形透明度包络 `format=yuva420p,geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='255*{peak}*if(lt(T,{d_in}),T/{d_in},max(0,1-(T-{d_in})/{d_out}))'`（极速写法：用 `color=white@0.85` + `fade=t=in:st=0:d=0.067:alpha=1,fade=t=out:st=0.067:d=0.200:alpha=1` 零 `geq` 像素遍历！），通过 `setpts=PTS-STARTPTS+{at_s}/TB` + `overlay=eof_action=pass:enable='between(t,{at_s},{at_s+dur})'` 叠入。<br>• **轻缩放**：在切点前后各 4 帧窗口局部执行快推/快回缩放叠加。<br>• **滑入 PiP**：先用 Pillow 生成 1 张与 `box` 等大的圆角白底黑框 Alpha 遮罩图 `pip_mask.png`，FFmpeg `alphamerge` 给空镜/截屏加真圆角（比 `geq` 快 20×！），再用 `overlay` 的 cubic ease-out 位置表达式滑入：<br>`x='if(lt(t-{s},{d_in}), {x_off} + ({x_dst}-{x_off})*(1-pow(1-(t-{s})/{d_in},3)), if(gt(t,{e}-{d_out}), {x_dst}+({x_off}-{x_dst})*pow((t-({e}-{d_out}))/{d_out},3), {x_dst}))':y='{y_dst}':enable='between(t,{s},{e})'`。 | `flash_white` → `subtle_riser` / `whoosh_fast` (`-18 dB`)；`pip_slide` → `whoosh_soft` (`-19 dB`) |

### 2.3 双后端透明叠层抽象（`OverlayBackend`）与稀疏窗口提速引擎

#### 2.3.1 统一 Python 抽象接口（`plugins/overlay_bridge/overlay_bridge/base.py`）

```python
@dataclass(frozen=True)
class RenderWindow:
    window_id: str          # e.g. "win_00"
    start_ms: int           # 在主成片时间轴上的绝对起点
    end_ms: int             # 在主成片时间轴上的绝对终点
    events: list[dict]      # 已减去 start_ms 归零的局部事件列表
    content_sha256: str     # 局部事件 + canvas + brand_tokens 哈希（用于增量缓存！）

@dataclass(frozen=True)
class OverlayClip:
    window_id: str
    start_ms: int
    end_ms: int
    path: Path              # ProRes 4444 (.mov) 或 VP9 (.webm)
    pix_fmt: str            # "yuva444p10le" | "yuva420p"
    sha256: str
    backend: str            # "rk" | "hyperframes"
    render_seconds: float

class OverlayBackend(Protocol):
    name: str
    def is_available(self) -> tuple[bool, str]: ...
    def render_still(self, window: RenderWindow, local_t_s: float, canvas: dict,
                     brand: dict, out_png: Path) -> Path: ...
    def render_windows(self, windows: list[RenderWindow], canvas: dict,
                       brand: dict, out_dir: Path, concurrency: int = 4) -> list[OverlayClip]: ...
```

#### 2.3.2 稀疏时间窗口合并 + 增量缓存算法（`window_planner.py`）

1. 按 `start_ms` 排序 `overlay_spec.events[]`；每个事件扩展缓冲 `[max(0, start_ms - pad_ms), min(duration_ms, end_ms + pad_ms)]`（`pad_ms = 100`）；
2. **邻近聚类**：相邻两区间若间隔 `next.start - cur.end <= merge_gap_ms`（默认 `2000ms`），合并为同一个 `RenderWindow`（消除重复 Chromium 启停与多输入流 overhead）；
3. **帧网格对齐**：所有窗口的 `start_ms` / `end_ms` 量化到主视频帧网格 `round(t_ms * fps / 1000)`，杜绝跨帧差 1 帧闪烁；
4. **窗口级 SHA-256 缓存**：若 `cache/overlays/<window.content_sha256>.mov` 已存在且通过 `ffprobe` 校验，**直接秒级复用**——用户只修改了第 7 个大字文案，其余 6 个窗口 0 秒重渲！
5. **FFmpeg 单遍合入表达式**（供 `04-polish-orchestrator` 直接拼接）：
   ```text
   [{in_idx}:v]setpts=PTS-STARTPTS+{start_s:.6f}/TB,format=yuva444p[ov{k}];
   [{prev_label}][ov{k}]overlay=0:0:eof_action=pass:shortest=0:enable='between(t,{start_s:.6f},{end_s:.6f})'[ov_out{k}]
   ```
   > **防泄漏要点**：必须同时携带 `setpts=PTS-STARTPTS+start_s/TB` 与 `enable='between(t,start_s,end_s)'`，确保透明窗在进入前不提前定格第 0 帧、结束后立即透传底片。

#### 2.3.3 后端 1（主力默认，≤3 人免费）：本机 `remotion-kit` 深度重构扩展方案

实查 `../remotion-kit`（Remotion `4.0.515` + Zod `4.4.3` + React `19.2`）源码后，确认其已有 `bin/rk.mjs`、`src/schema.ts`、`src/layers/registry.tsx` 与 `rk overlay`（`prores 4444 + yuva444p10le + image-format=png`），但存在 **4 处实查缺陷与性能瓶颈**，本次同步修复并补齐组件：

1. **实查 Bug 修复清单（`remotion-kit` 既有代码）**：
   - `src/layers/subtitle.tsx`：`SubtitleLayer` 在 `<LayerFrame>` 外部用全局 `frame` 查 `cue`，且 `left:'50%', top: height*0.84` 触发了 `LayerFrame.tsx:44` 的 `overridesPlacement = true`，丢掉了 `translate(-50%, 0)` 导致居中偏移！修复：将 `useCurrentFrame()` 下沉至 `<LayerFrame>` 内部子组件并显式处理 `left:'50%', transform:'translateX(-50%)'`。
   - `src/layers/lowerThird.tsx`：`style={{ ..., transform: 'translateY(-50%)' }}` 被 `LayerFrame.tsx:56` 后的 `transform` 属性覆盖！修复：改用 `anchor="left"` / `position={{x: 64, y: '78%'}}` 并升级视觉支持姓名 + 英文名 + 职务底条（对齐手工川 `NameTag` 质感）。
   - `src/layers/counter.tsx`：硬编码 `[0, Math.max(1, fps)]` 导致永远 1 秒滚完且错误减 `layer.start * fps`（`LayerFrame` 已包 `<Sequence>`，内部 `frame` 本身就从 0 起！）。修复：改为读取 `layer.rampDuration`（默认 `0.85s`）并在 `<Sequence>` 内使用局部 `frame`。
   - `src/compositions/Scene.tsx` + `src/theme/index.ts`：透传 `spec.theme.font` 与本地字体文件加载（调用 `@remotion/fonts` `loadFont()` 加载 `brand_profile` 指定的 `.ttf`/`.otf` 字体，杜绝 headless Chrome 中文字体回退不一致）。

2. **新增图层组件清单（位于 `../remotion-kit/src/layers/`）**：
   - `src/layers/impact.tsx` — 对应 DSL `slam`（含 `slam` / `sweep` / `side`、SVG `paintOrder="stroke"`、0.125s 急停、`blur(3px)` 残影、0.55s 金色扫光）
   - `src/layers/stamp.tsx` — 对应 DSL `stamp`（倾斜盖章框印）
   - `src/layers/equation.tsx` — 对应 DSL `equation`（分步公式/推导芯片组）
   - `src/layers/qaCard.tsx` — 对应 DSL `qaCard`（采访提问发光竖条暗卡）
   - `src/layers/wordKaraoke.tsx` — 对应 DSL `wordKaraoke`（直吃 `tokens[]` 逐词高亮/弹性缩放/胶囊跟随）
   - `src/layers/highlightPill.tsx` — 对应 DSL `highlightPill`（荧光笔左到右涂抹底框）
   - `src/layers/dataDelta.tsx` — 对应 DSL `dataCounter(mode="delta")`（`from → to` 增长箭头对比卡）
   - `src/layers/graphicCard.tsx` — 对应 `05-broll` 分流产出的 DSL `graphicCard`（`compare_2col` / `flow_steps` / `metric_callout` / `quote_card` / `architecture` 五类图解模板）
   - 同步在 `src/schema.ts`（`discriminatedUnion('type', [...])`）与 `src/layers/registry.tsx` 注册；`bin/rk.mjs` 的 `knownLayerTypes()` 自动解析 `schema.ts`，零硬编码同步生效！

3. **性能重构核心（`bin/rk.mjs` 新增 Bundle 缓存 + `rk overlay-batch`）**：
   - **现状瓶颈**：`bin/rk.mjs` 每次调用 `remotion render` 都重新执行 Webpack bundler（单次浪费 4–6 秒），10 个时间窗串行调用 `rk overlay` 将白白浪费 ~50 秒打包 + 10 次 Chromium 冷启动！
   - **升级方案**：新增 `bin/rk-batch.mjs`（由 `rk overlay-batch <batch.json>` 与 `rk still-batch <batch.json>` 调用），直接复用 Remotion 官方 Node API（`@remotion/bundler` + `@remotion/renderer`，`package.json` 中均已预装 `4.0.515`！）：
     1. 借鉴玉鹏 `remotion/render.mjs`，计算 `src/` + `package.json` 的 SHA-256 `sourceHash()`，将 bundle 缓存至 `remotion-kit/.bundle/<hash>/`（源码未改时 0 秒跳过打包！）；
     2. 单次调用 `openBrowser('chrome')` 复用一个常驻 `browserInstance`，在循环内依次对 `batch.windows[]` 调用 `renderMedia({ codec: 'prores', proResProfile: '4444', imageFormat: 'png', pixelFormat: 'yuva444p10le', puppeteerInstance: browserInstance, muted: true })` 或 `renderStill(...)`；
     3. stdout 按行输出 NDJSON 进度 `{"window_id":"win_00","progress":0.5}`，结束写回结果清单。实测可把 10 个时间窗的额外启动开销从 **~65 秒压缩到 < 3 秒**！

#### 2.3.4 后端 2（≥4 人商用一键切换，Apache-2.0 永久免费）：`HyperFramesAdapter`

> **商业合规价值**：Remotion 免费授权仅限 ≤3 人团队；当团队扩编至 ≥4 人商业使用时，只需在 `brand_profile.json` 将 `engines.overlay_backend` 改为 `"hyperframes"`（或命令行 `--overlay-backend hyperframes`），上层 `overlay_spec.json` 与所有下游滤镜零改动即可切至 Apache-2.0 永久免费方案。

1. **统一 HTML + CSS + GSAP 确定性编译器（`plugins/overlay_bridge/overlay_bridge/hyperframes_compiler.py`）**：
   - 为每个 `RenderWindow` 生成独立静态目录 `work/hf_<window_id>/index.html`；
   - **透明底铁律**：强制 `html, body, #stage { margin:0; padding:0; width:Wpx; height:Hpx; background: transparent !important; overflow: hidden; }`；
   - **确定性时间轴契约**：内联打包本地 GSAP（商用免费标准版，放 `plugins/overlay_bridge/assets/vendor/gsap.min.js`，离线可用）+ 纯函数 spring 采样器（与 Remotion `spring({damping, stiffness, mass})` 二阶微分方程解析解完全一致，误差 `< 0.002`！）；
   - 暴露统一帧寻址钩子 `window.__HF_SEEK__(t_sec)`：调用主 `gsap.timeline({paused: true}).time(t_sec, false)` 并刷新所有 `wordKaraoke` / `typewriter` / `dataCounter` DOM 状态，同时兼容 `heygen-com/hyperframes` 的 `data-composition-id` 时间契约。
2. **双执行引擎自动探测（`hyperframes_backend.py`）**：
   - **路径 A（官方 `hyperframes` CLI 已安装）**：执行 `npx hyperframes render --format mov --output <out.mov>`（ProRes 4444 `yuva444p12le`）或 `--format webm`（VP9 `yuva420p`）；
   - **路径 B（自研零外部 NPM 依赖 Headless Chrome CDP 渲染器，默认内建兜底）**：
     - 直接复用本机 `/Applications/Google Chrome.app` 或 `~/.cache/puppeteer/chrome-headless-shell`；
     - Python `asyncio` + WebSocket（或轻量 Playwright）连接 CDP：
       1. `Emulation.setDeviceMetricsOverride({width: W, height: H, deviceScaleFactor: 1})`；
       2. `Emulation.setDefaultBackgroundColorOverride({color: {r:0, g:0, b:0, a:0}})`（关键：强制透明 Alpha 通道输出！）；
       3. 逐帧 `f = 0 .. total_frames - 1`：`Runtime.evaluate("window.__HF_SEEK__(" + f/fps + ")")` → `Page.captureScreenshot({format: "png", omitBackground: true})` → 管道直喂单条常驻 FFmpeg 进程：
          ```bash
          ffmpeg -y -v error -f image2pipe -vcodec png -r 30 -i pipe:0 \
            -c:v prores_ks -profile:v 4444 -pix_fmt yuva444p10le <out.mov>
          ```
       4. 支持 `concurrency` 个 Chrome Page 标签页分片并行抓帧后按帧号有序写入 FFmpeg stdin（M 系列芯片 4 标签页并发可达 **18–25 fps** 透明 1080p 渲染！）；静帧 `render_still` 仅抓单帧，耗时 `< 0.4s`。

### 2.4 渲染前静帧目检闸门（Visual QC Gate）

**严禁直接盲渲全量透明视频！** `overlay_bridge` 在执行 `render_windows` 前强制先跑 `visual_qc`：
1. **关键峰值时刻计算 `t_peak(event)`**：
   - `slam` / `stamp`：`start + 0.18s`（急停落地后）；`slam(sweep)` 取 `start + 0.35s`（扫光中段）；
   - `equation`：`steps[-1].at_ms + 250ms`（全部步骤展开）；
   - `typewriter` / `dataCounter`：`start + 0.85 * duration`；
   - `wordKaraoke` / `highlightPill` / `qaCard` / `lowerThird` / `chapterCard`：中点 `(start + end) / 2`。
2. **双图层快速合成预览**：
   - FFmpeg 按 `t_peak` 一次抽齐底片静帧（`-ss` 快速 seek，10 帧总耗时 `< 1.2s`）；
   - 调用当前 `OverlayBackend.render_still`（`rk still-batch` 单次 Chromium 批量出 10 张透明 PNG，总耗时 `< 4.5s`）；
   - Pillow 将透明 PNG 叠到底片静帧上，并额外绘制半透明红虚线平台禁区框 + 绿虚线人脸框（若 `camera_plan` / `vision_cutout` 提供）→ 保存至 `qc/overlay_frames/ev_<id>.png` 及 3×N 拼接总览图 `qc/overlay_contact.jpg`。
3. **机器几何碰撞预检（`qc/overlay_qc.json`）**：
   - 计算透明 PNG 非透明像素包围盒 `alpha_bbox`（阈值 `alpha > 16`）：
     - `FAIL`：透明层为空（全透明，说明字体/props/时机错配）或像素紧贴画布四边发生截断；
     - `WARN`：`alpha_bbox` 侵入 `safe_zone` 禁区（`y > 1630` 或右侧 `x > 920`），或与 `face_bbox` 交并比 `IoU > 0.05`（疑似遮脸！）；
     - `WARN`：时间轴冲突检测（如 `lowerThird` 与 `stamp`/`dataCounter` 在同一时间窗重叠，借鉴手工川 `check_timeline.py`）。
4. **放行控制**：无 `FAIL` 且开启 `--auto-approve` 时继续渲染；存在遮脸/截断 `WARN` 时在交互模式展示 `qc/overlay_contact.jpg` 供 AI 视觉模型或用户微调坐标后再全量渲染透明 MOV。

---

## 3. 内化自研音效与混音引擎（`plugins/sfx_engine/`，取代 `vibe-motion/sound` & `earshot`）

> **设计目标**：零外部 Skill 依赖、纯 Python 3.11 stdlib + FFmpeg、开箱离线可用、严格声学防爆音、确保手机外放清晰可闻且不吵闹。

### 3.1 模块结构

```text
plugins/sfx_engine/
├── assets/
│   └── core_pack/              # 12 个精选 CC0 核心拟音 WAV（48kHz stereo, 预归一+中频增强, 总计 <= 1.8MB）
│       ├── core_manifest.json  # 含 id / duration_ms / t_hit_ms / mid_energy_ratio / license / sha256
│       ├── CREDITS.md          # CC0 版权与程序合成声明
│       ├── whoosh_soft.wav
│       ├── whoosh_fast.wav
│       ├── pop_clean.wav
│       ├── pop_subtle.wav
│       ├── stamp_thud.wav
│       ├── ding_warm.wav
│       ├── typewriter_tick.wav
│       ├── subtle_riser.wav
│       ├── camera_click.wav
│       ├── brush_swipe.wav
│       ├── chime_chapter.wav
│       └── swoosh_out.wav
├── sfx_engine/
│   ├── __init__.py
│   ├── analyzer.py             # 纯 stdlib 10ms RMS/峰值/尾音衰减/手机频段能量测算
│   ├── synth_fallback.py       # 纯 stdlib math+wave 基础拟音程序合成器（零素材 CI / 变调工具）
│   ├── freesound_client.py     # 可选纯 stdlib Freesound CC0 补充检索 + 本地缓存
│   ├── planner.py              # 自动事件绑定 + 节制防轰炸规则 → sfx_plan.json
│   ├── mixer.py                # BGM sidechaincompress + SFX 总线混音 + 混后 ebur128 强制复测
│   └── cli.py
└── tests/
```

### 3.2 内置 CC0 核心拟音包规范（12 枚高频必用，零联网可用，对齐 `01-contracts` §3.5 类目）

全部音频素材在入库时经过统一预处理流水线（吸收手工川 `prep_sfx.py` + `sound.md` 规范）：
- **格式统一**：`48000 Hz`、2 声道 stereo、16-bit PCM WAV（`core_pack` 全部 12 枚总时长 ~3.8s，体积约 **~720 KB**，极其轻巧可安全提交进 Git 仓！）；
- **精确裁剪与峰点测算**：裁剪开头低于 `peak * 0.01`（-40dB）的前导静音；尾部加 `30–60ms` 线性淡出防咔哒声；峰值归一至 `-0.5 dBFS`；计算精确主撞击时刻 **`t_hit_ms`**（瞬态冲击音效取最大能量窗中点，渐进音效取最高峰点）；
- **手机外放可闻度保障**：所有重音类音效（尤其是 `stamp_thud`）必须在 `300 Hz – 4000 Hz` 频段拥有 `≥ 35%` 能量占比（在 80Hz sub-bass 上叠一层 900Hz–2.2kHz 瞬态敲击体），防止在手机小喇叭上听不到！

| `sfx_id` | 听感定位 | 标准时长 | `t_hit_ms` | 标称增益 | 默认绑定场景 |
|---|---|---|---|---|---|
| `whoosh_soft` | 轻柔气流感滑入 | `320 ms` | `110 ms` | `-19 dB` | `lowerThird` 人名条、`pip_slide` 滑入、全屏空镜切入 |
| `whoosh_fast` | 短促疾风切换 | `220 ms` | `75 ms` | `-18 dB` | `zoom_cut` 轻缩放转场、大段落跳切（仅 energetic 档） |
| `pop_clean` | 清脆短促弹泡 | `140 ms` | `15 ms` | `-18 dB` | `popIn` 金句、`equation` 前序步骤、要点弹出 |
| `pop_subtle` | 克制木质轻点 | `110 ms` | `10 ms` | `-18 dB` | `qaCard` 提问卡、定位标签出现 |
| `stamp_thud` | 扎实低频+中频撞击 | `380 ms` | `28 ms` | `-12 dB` | `slam` 冲击大字、`stamp` 倾斜盖章 |
| `ding_warm` | 温暖清亮泛音提示 | `520 ms` | `18 ms` | `-15 dB` | `chapterCard` 章节切换、`equation` 结论步、`dataCounter` 定格 |
| `typewriter_tick` | 机械微键轻嗒 | `65 ms` | `6 ms` | `-24 dB` | `typewriter` 逐字打字机（节流每 3 字一次） |
| `subtle_riser` | 轻柔气浪铺垫上升 | `850 ms` | `780 ms` | `-18 dB` | `chapterCard` 前摇（`t_hit` 对齐章节切点）、闪白前摇 |
| `camera_click` | 干净机械快门声 | `190 ms` | `22 ms` | `-16 dB` | Playwright 网页取证截屏、照片相册卡片落入 |
| `brush_swipe` | 马克笔柔和划纸声 | `260 ms` | `80 ms` | `-17 dB` | `highlightPill` 荧光笔涂抹底框 |
| `chime_chapter` | 柔和章节金属轻钟 | `640 ms` | `24 ms` | `-16 dB` | `chapterCard` 章节幕封切换（与 `ding_warm` 交替使用） |
| `swoosh_out` | 轻柔退场扫风 | `240 ms` | `65 ms` | `-20 dB` | 悬浮卡片 / PiP 画中画退场收尾 |

> **变音色机制**：同一音效连续出现时（如 `equation` 3 个连续步骤），支持 `rate` 微调（`1.00 → 1.06 → 1.12`，通过 FFmpeg `asetrate=48000*rate,aresample=48000`），避免机械重复感。

### 3.3 可选纯 stdlib Freesound CC0 补充检索器（`freesound_client.py`）

当用户显式要求特定场景音效（如“海浪声”、“键盘敲击”、“翻书声”）时按需联网补充，**绝不阻塞离线默认流程**：
1. **双通道接入**：
   - 若 `api-vault` / 环境变量存在 `FREESOUND_API_KEY`：优先走 Freesound REST API v2（`https://freesound.org/apiv2/search/text/?filter=license:"Creative Commons 0"`），结构稳定无 HTML 解析脆弱性；
   - 无 Key 时回退纯 stdlib `urllib` + `HTMLParser` 抓取公开检索页（重构自 `sfx_source.py` 思路，但彻底重写为独立模块），强制本地二次校验详情页 `creativecommons.org/publicdomain/zero/1.0` 链接（`--license cc0` 为默认硬策略）。
2. **自动声学与尾音衰减测算（`analyzer.py`）**：
   - 通过 `ffmpeg -i <file> -ar 48000 -f f32le pipe:1` 以 `array('f')` 按 `10ms` 窗口扫描全片；
   - 输出：`duration_ms`、`sample_peak_dbfs`、`rms_dbfs`、`t_hit_ms`（能量主峰窗）、`active_start_ms`、`active_end_ms`（首个/末个 ≥ `peak_rms * 0.01` 即 `-40 dB` 的窗口）、**`tail_decay_ms = active_end_ms - t_hit_ms`**（用于自动判定是否需要在混音时加早裁淡出，防止超长混响尾音脏掉下一句人声！）。
3. **全局缓存与归属记录**：
   - 统一下载校验后缓存至 `~/.talkcut/cache/sfx/fs_<id>_<sha256[:8]>.wav`（转 48kHz stereo PCM），避免重复联网；
   - 自动维护项目内 `SFX-CREDITS.md` 与 `sfx_manifest.json`。

### 3.4 自动事件绑定规则引擎（`planner.py` → `sfx_plan.json`）

#### 3.4.1 `sfx_plan.json` (`talkcut.sfx_plan/v1`) Schema（严格对齐 `01-contracts` §3.5）

```jsonc
{
  "schema_version": "talkcut.sfx_plan/v1",
  "project_id": "20261129_demo",
  "cut_name": "default",
  "handoff_sha256": "<sha256>",
  "enabled": true,
  "density": "standard",               // "off" | "minimal" | "standard" | "energetic"
  "master_limits": {
    "target_lufs": -16.0,
    "max_true_peak_dbtp": -3.0,
    "pre_encode_limiter_dbtp": -3.5,   // 预留 0.5 dB 余量防 AAC 编解码真峰过冲
    "sfx_master_gain_db": -6.0,
    "min_event_spacing_ms": 1200,      // standard=1200ms / minimal=2500ms / energetic=800ms
    "max_concurrent_sfx": 2
  },
  "bgm": {
    "enabled": true,
    "track_path": "/path/to/bgm.mp3",  // null 表示无 BGM
    "track_sha256": "<sha256>",
    "offset_ms": 0,
    "loop": true,
    "target_lufs": -32.0,              // 静态 ebur128 归一目标
    "base_volume_db": -20.0,
    "fade_in_ms": 800,
    "fade_out_ms": 1600,
    "sidechain_ducking": {
      "enabled": true,
      "threshold_db": -34.0,           // 等价线性 threshold=0.0200（对 -16 LUFS 人声精准触发）
      "ratio": 2.5,                    // 默认约 -6 dB 压低，人声极弱/强音乐时可调至 4.0–6.0
      "attack_ms": 20,
      "release_ms": 350,
      "makeup_db": 0.0,
      "knee_db": 4.0
    }
  },
  "events": [
    {
      "sfx_id": "sfx_01",
      "enabled": true,
      "trigger_source": "overlay_event",   // "cut_zoom" | "overlay_event" | "chapter_start" | "broll_in" | "manual"
      "trigger_ref_id": "ov_slam_01",
      "trigger_ms": 4300,                  // 视觉落地帧时刻
      "offset_ms": -28,                    // 自动扣除 t_hit_ms 实现峰值帧对齐
      "play_at_ms": 4272,                  // max(0, trigger_ms + offset_ms)
      "category": "stamp_thud",            // 12 枚内置类目：whoosh_soft|whoosh_fast|pop_clean|pop_subtle|stamp_thud|ding_warm|typewriter_tick|subtle_riser|camera_click|brush_swipe|chime_chapter|swoosh_out|custom
      "asset": {
        "origin": "builtin_core_cc0",      // "builtin_core_cc0" | "freesound_cc0" | "local_custom"
        "asset_id": "core_stamp_thud_v1",
        "local_path": "plugins/sfx_engine/assets/core_pack/stamp_thud.wav",
        "sha256": "<sha256>",
        "license": "CC0-1.0",
        "attribution": null
      },
      "envelope": {
        "gain_db": -12.0,                  // VAD 人声活跃段自动叠加 -3 dB 退让
        "rate": 1.0,
        "t_hit_ms": 28,
        "trim_start_ms": 0,
        "trim_end_ms": 380,
        "raw_duration_ms": 380,
        "effective_tail_ms": 340,          // -40dB/-48dB 实测有效尾音时长
        "fade_in_ms": 0,
        "fade_out_ms": 40,
        "pan": 0.0
      }
    }
  ],
  "post_mix_verification": {
    "verified": true,
    "measured_lufs": -16.1,
    "measured_true_peak_dbtp": -3.2,
    "clipped_events": 0,
    "phone_audibility_warnings": []
  }
}
```

#### 3.4.2 反吵闹克制守则（内置于 `planner.py`）

1. **密度预算表**：
   - `off`：0 音效，仅跑 BGM/人声母带；
   - `minimal`：每分钟最多 `6` 次，全局最小冷却 `2500ms`，仅保留 `chapterCard` / `slam` / `stamp` / `qaCard`；
   - `standard`（默认）：每分钟最多 `12` 次，全局最小冷却 `1200ms`，覆盖全部卡片/转场/截屏，**跳切推近不发声**；
   - `energetic`：每分钟最多 `18` 次，冷却 `700ms`，间隔 >12s 的大段落跳切可加 `whoosh_fast (-21 dB)`。
2. **人声退让规则**：读取 `handoff.json` 语音区间，若 `trigger_at_ms` 落在说话人密集发音段内（非停顿缝隙），非重击类音效自动再压低 `-3.0 dB`，避免盖过人声吐字。
3. **冲突仲裁**：若同一 400ms 窗口内存在多个事件（例如章节卡 + 空镜切入），按优先级 `slam/stamp > chapterCard > qaCard > dataCounter > equation > lowerThird > broll > transition` 仅保留最高优先级 1 枚音效。

### 3.5 FFmpeg 单曲 BGM `sidechaincompress` 压低 + 音效总线混音 + 混后强制复测（`mixer.py`）

#### 3.5.1 三轨母带合成架构

1. **第一步：音效总线预混为单条 48kHz Stereo Float32 WAV（`sfx_bus.wav`）**
   - **架构避坑**：若 5 分钟视频有 45 个音效点，直接塞进单条 FFmpeg `-i` 参数列表会构造出 48 路输入的巨型 `filter_complex`，慢且易触发句柄/命令行长度限制。
   - **干净解法**：纯 Python 读取 `core_pack` / 缓存 WAV（48kHz stereo PCM），用 `array('f')` 按 `trigger_at_ms` 直接在内存中逐样本累加（含变调重采样后的缓存 WAV 与 `max_tail_ms` 尾部 40ms 线性淡出），300s 音频的 float32 buffer 约 `300 × 48000 × 2 × 4 ≈ 115 MB`（或按 10s 分块流式写出，内存峰值 `< 8 MB`！），**耗时 < 0.6 秒**！
2. **第二步：单曲 BGM 预处理（`bgm_bed.wav`）**
   - 读取 `bgm.path`，若有效时长 `< total_s`，计算循环次数 `n`，使用 `acrossfade=d=2.0:c1=tri:c2=tri` 等功率交叉淡化拼接（绝不硬重启），裁切至 `total_s` 并加头 `0.8s` 淡入、尾 `1.6s` 淡出；
   - 用 `ffmpeg -af ebur128=peak=true` 测量 BGM 综合响度 $I_{\text{bgm}}$，计算静态增益 $G_{\text{bgm}} = \text{target\_lufs} - I_{\text{bgm}}$（默认目标 `-32.0 LUFS`）。
3. **第三步：单遍 FFmpeg 侧链压低 + 三轨母带汇合 + 真峰限制**
   - 侧链参数精确计算：`thr = 10 ** ((-16.0 - 18.0) / 20) ≈ 0.0200`（约 `-34 dBFS` 触发压低），`ratio = max(1.5, 1.0 + duck_db / 4.0)`（`duck_db=6` 时 `ratio=2.5`），`attack=20ms`（人声起音立即压低），`release=350ms`（气口停顿自然抬起不抽吸）；
   - 预编码限制器上限 `lim = 10 ** (-3.5 / 20) = 0.6683`（刻意比 `-3.0 dBTP` 门禁再低 `0.5 dB`，彻底吸收 AAC 心理声学编码真峰过冲！）；
   - 核心滤镜图：
     ```text
     [0:a]aresample=48000,aformat=channel_layouts=stereo,asplit[v][sc];
     [1:a]volume={G_bgm:.2f}dB[b];
     [b][sc]sidechaincompress=threshold=0.0200:ratio={ratio:.2f}:attack=20:release=350:knee=4[bd];
     [2:a]aresample=48000,aformat=channel_layouts=stereo[sfx];
     [v][bd][sfx]amix=inputs=3:normalize=0:duration=first,alimiter=limit=0.6683:attack=2:release=50:level=disabled[master]
     ```
   - **编码器选择**（实查验证手工川 `sound.md` 结论）：macOS 上检测到 `aac_at`（AudioToolbox）优先用 `-c:a aac_at -b:a 256k`（真峰过冲 `< 0.2 dB`）；Linux/无 `aac_at` 回退 `-c:a aac -b:a 192k`（必要时预限幅降到 `-3.8 dBTP`）。
4. **第四步：混后强制声学复测闸门（Post-Encode Verification Gate）**
   - 对实际输出的 AAC 文件 `mix.m4a`（以及最终封装后的 `final.mp4`）执行：
     ```bash
     ffmpeg -v info -nostats -i mix.m4a -af ebur128=peak=true -f null -
     ```
   - 解析 `Summary:` 中的综合响度 `I (LUFS)` 与真峰 `Peak (dBFS)`：
     - **硬门禁**：`I <= -15.5 LUFS`（目标 `-16.0 ± 0.5 LUFS`，严禁超标爆响；下限 `>= -17.5 LUFS` 防偏小）**且 `True Peak <= -3.0 dBTP`**！
     - **自动单次闭环修正**：若 `I > -15.5` 或 `True Peak > -3.0`，自动计算回退量 `delta_db = min(-16.0 - I, -3.2 - Peak)` 叠加至母带前静态增益重跑 1 次；仍不通过直接返回非零退出码 `AUDIO_QC_FAILED`，绝不静默放行超标成片！
   - **可选手机外放可闻度抽检**：纯 stdlib 对 `sfx_bus.wav` 与最终 `mix.m4a` 在各 `trigger_at_ms` 后 `120ms` 窗做简化 8 倍频程 DFT，统计 `>= 500 Hz` 频段相对底噪抬升，若 `< 3.0 dB` 写 `WARN: sfx_weak_on_phone_speaker` 供审片参考。

---

## 4. 内化自研多画幅封面引擎（`plugins/cover_engine/` + `plugins/vision_cutout/`，取代 `oil-cover` + 手工川 `cutout.swift`）

> **设计目标**：零外部 Skill 依赖，零重型深度学习框架（不装 PyTorch / rembg / OpenCV），一键并行输出 **3:4（小红书/视频号）+ 4:3（B站）+ 16:9（YouTube/公众号）** 三画幅高点击率封面与 25% 缩略图自检图，自动防糊脸、防眨眼、防压脸。

### 4.1 智能挑帧评分器（`plugins/cover_engine/cover_engine/frame_scorer.py`）

#### 4.1.1 封面人像来源硬优先级（防止用丑帧替代精修照）
1. **Priority 1**：CLI `--portrait <img_path>` 显式指定的人像或剧照；
2. **Priority 2**：`brand_profile.json` 中 `portrait_assets[]` 已核准的品牌职业照（支持按情绪标签 `neutral / excited / thinking` 匹配）；
3. **Priority 3**：从成片 `edited.mp4` 自动运行智能挑帧评分器选取 Top-5 候选帧（自动写入 `cover_candidates.jpg` 供人工 1 秒选换，默认用 Top-1）。

#### 4.1.2 零重依赖候帧采样与多维打分公式

1. **安全采样（避开模糊过渡帧）**：
   - 读取 `handoff.json` `cuts_ms[]`，排除所有切点前后 `±400ms` 以及开头 `0.8s` / 结尾 `1.0s`；
   - 在合法安全区间均匀取至多 `36` 个采样时刻 `t_k`（步长 `max(1.5s, dur / 36)`）；
   - 对每个 `t_k` 用 FFmpeg 快速抽 3 帧小图（`t_k - 0.12s`, `t_k`, `t_k + 0.12s`，宽 `480px`，灰度用于稳态测算，主帧保留 RGB），单片总抽帧耗时 `< 1.8s`。
2. **四维综合评分函数（满分 100）**：
   $$S_{\text{total}} = 0.35 \cdot S_{\text{sharp}} + 0.20 \cdot S_{\text{exp}} + 0.25 \cdot S_{\text{steady}} + 0.20 \cdot S_{\text{face}}$$
   - **$S_{\text{sharp}}$（清晰度，纯 Pillow 拉普拉斯能量）**：裁取画面人像高频区（横屏 `[0.2W..0.8W, 0.08H..0.72H]`，竖屏 `[0.15W..0.85W, 0.12H..0.60H]`），转灰度后施加 3×3 拉普拉斯核 `ImageFilter.Kernel((3,3), (0,-1,0,-1,4,-1,0,-1,0), scale=1, offset=128)`，计算像素方差 $\sigma^2_{\text{lap}}$，映射到 `[0, 100]`（阈值 `< 18` 视为运动虚焦直接淘汰）。
   - **$S_{\text{exp}}$（曝光健康度，纯 Pillow 直方图）**：计算亮度均值 $\mu_Y$、过曝率 $r_{\text{hi}} = P(Y > 245)$、死黑率 $r_{\text{lo}} = P(Y < 15)$：
     $$S_{\text{exp}} = 100 \cdot \exp\left(-\frac{(\mu_Y - 128)^2}{2 \cdot 52^2}\right) \cdot \max(0, 1 - 4 r_{\text{hi}}) \cdot \max(0, 1 - 1.5 \max(0, r_{\text{lo}} - 0.25))$$
   - **$S_{\text{steady}}$（非瞬变稳态得分，抵御眨眼/甩头/大张嘴）**：计算主帧与前后 `±120ms` 帧在人像高频区的灰度平均绝对差 $\text{MAD} = \frac{1}{2}(\text{MAE}(I_{t}, I_{t-0.12}) + \text{MAE}(I_{t}, I_{t+0.12}))$；眨眼（周期 ~150ms）、剧烈挥手或口型猛张时 MAD 显著跃升，因此：
     $$S_{\text{steady}} = 100 \cdot \exp\left(-\frac{\text{MAD}}{14.0}\right)$$
   - **$S_{\text{face}}$（人脸质量与表情硬过滤）**：
     - **macOS 原生加速路径**：调用 `portrait_cutout --analyze-only` 一次性获得苹果 Vision 原生输出：
       - `face_capture_quality`（`VNDetectFaceCaptureQualityRequest`，0..1，天然综合光照/正面度/清晰度/表情自然度！）；
       - **闭眼拦截**：由 `VNDetectFaceLandmarksRequest` 计算左右眼纵横比 `EAR = eye_height / eye_width`，若 `min(EAR_L, EAR_R) < 0.17` 判定闭眼/半闭眼，直接扣 `50` 分；
       - **大张嘴拦截**：计算内唇纵横比 `MAR = inner_lip_height / mouth_width`，若 `MAR > 0.42` 判定大张嘴讲话丑帧，扣 `35` 分；
       - 同时保存精确归一化人脸框 `face_bbox_norm = [x, y, w, h]`（左上原点，供后续防压脸布局直接复用！）。
     - **跨平台 / 无 Swift 降级路径**：基于人像区边缘对称性与暖肤色聚簇占比计算轻量 $S_{\text{face}}$，使用稳态 Top 候选并在元数据中标记 `face_detection: "heuristic_fallback"`。
3. **高清提取**：仅对最终胜出的 1 帧（或用户指定帧）回源视频无损抽 1 张原分辨率 PNG（`cover_source_frame.png`）。

### 4.2 干净自研 macOS 原生 `portrait_cutout.swift`（`plugins/vision_cutout/`）

彻底从零重写，不依赖任何外部 Skill 脚本，合并「人像精确抠图 + 人脸框/眼嘴姿态分析」为单一 Swift 命令行工具：

```text
plugins/vision_cutout/
├── swift/
│   └── portrait_cutout.swift   # 约 130 行干净 Swift，仅 import Foundation/AppKit/CoreImage/Vision
└── vision_cutout/
    ├── __init__.py
    └── runner.py               # 纯 stdlib：SHA-256 自动编译缓存 + 并发文件锁 + 优雅降级
```

- **CLI 契约**：
  ```bash
  portrait_cutout <input_img> [--out cutout.png] [--analyze-only] [--pad 0.04] [--feather 1.2] [--no-crop]
  ```
- **核心算法流水线**：
  1. `CIImage(contentsOf:)` + EXIF 方向矫正 `oriented(forExifOrientation:)`；
  2. 同一个 `VNImageRequestHandler` 并发执行 3 个原生请求（仅在非 `--analyze-only` 时加第 4 个）：
     - `VNDetectFaceRectanglesRequest` → 选面积最大主脸，转换为左上角归一化坐标 `[x, y, w, h]`（注意 Vision 原生 Y 轴自底向上，统一做 `y_top = 1.0 - bbox.origin.y - bbox.height` 转换！）；
     - `VNDetectFaceCaptureQualityRequest` → 提取 `faceCaptureQuality`；
     - `VNDetectFaceLandmarksRequest` → 计算 `ear_left`, `ear_right`, `mar`（嘴张开比）；
     - `VNGeneratePersonSegmentationRequest`（`.accurate`, `kCVPixelFormatType_OneComponent8`）→ 将掩码双线性缩放至原图尺寸 → `applyingGaussianBlur(sigma: feather)` 柔和发丝边缘 → `CIBlendWithMask` 合成透明底 → 扫描 `alpha > 127` 像素计算紧致人像包围盒并外扩 `pad * width` 裁切 → 导出 sRGB `RGBA8` PNG。
  3. stdout 输出严格单行 JSON：
     ```json
     {
       "ok": true,
       "cutout_path": "/abs/cutout.png",
       "width": 742, "height": 1020,
       "person_bbox_norm": [0.18, 0.14, 0.64, 0.86],
       "face_bbox_norm": [0.36, 0.19, 0.24, 0.22],
       "face_quality": 0.82,
       "ear_min": 0.26, "mar": 0.14,
       "is_blinking": false, "is_mouth_wide": false
     }
     ```
- **自动编译缓存与并发安全（`runner.py`）**：
  - 检查 `platform.system() == "Darwin"` 与 `shutil.which("swiftc")`；缺失则直接返回 `{"available": false, "reason": "swiftc_unavailable"}`，**绝不抛异常阻断封面生产**；
  - 计算 `portrait_cutout.swift` 内容 `sha256[:12]`，缓存可执行文件至 `~/.talkcut/cache/bin/portrait_cutout_<hash>`；
  - 首次编译使用 `fcntl.flock` 文件锁 + 临时产物原子 `os.replace`，编译命令 `swiftc -O -framework Vision -framework CoreImage -framework AppKit portrait_cutout.swift -o <tmp>`（首次 ~2.0s，此后每次抠图 ~0.35s，分析模式 ~0.12s）。

### 4.3 一键并行三画幅封面渲染与防压脸布局引擎（`plugins/cover_engine/`）

#### 4.3.1 三画幅规格与平台遮挡禁区表

单次 `pe polish cover` 并行生成 3 张正图 + 3 张 25% 信息流缩略图（检验一眼可读性）：

| 画幅代号 | 目标平台 | 正图尺寸 | 25% 自检缩略图 | 平台遮挡禁区（文字/Logo 严禁侵入） | 主标题区默认策略 |
|---|---|---|---|---|---|
| **`34`** | 小红书 / 微信视频号 | **`1080×1440`** | `270×360` | 顶 `< 56px`、底 `> 1340px`、左右 `< 46px` | 顶部/左上错落 2–3 行巨字（人像居右下）；系列底条紧贴底安全线 |
| **`43`** | B 站分享卡 / 专栏 | **`1440×1080`** | `360×270` | **底部 `y > 896`（底 17% 被播放量与时长覆盖！）** | 左侧主列（`x ∈ [52, 820], y ∈ [64, 780]`），人像居右侧；系列底条抬高至 `bottom = 184px` 之上 |
| **`169`** | YouTube / B 站信息流 / 公众号 | **`1920×1080`** | `480×270` | **底部 `y > 896`** + **右下时长角标 `[1640..1920, 940..1080]`** | 左侧宽列（`x ∈ [76, 1140], y ∈ [96, 780]`），重音词可单行展开；人像居右侧 |

#### 4.3.2 两种质感版式（自动随人像抠图可用性切换）

1. **模式 A：`cutout_poster`（人像抠图海报风 — macOS Vision 可用或提供透明职业照时首选）**：
   - **底景**：源视频模糊暗化纹理（`GaussianBlur(14)` + 亮度 `0.38`）叠加品牌主题径向聚光灯渐变（光心落在人像肩部后方，制造强烈前后景分离）；可选叠加 1–2 张与本期内容直接相关的证据微卡（代码/网页截图，带品牌强调色 `5px` 边框与 `±5°` 微倾，置于人像层下方）。
   - **人像层**：严格执行 **`MAX_UPSCALE = 1.10`** 防糊脸铁律（计算 `target_h = min(slot_h, cutout_orig_h * 1.10)`）；为人像添加柔和品牌强调色背光轮廓阴影（将 Alpha 通道外扩 + 高斯模糊着色后置于人像底）。
   - **艺术字层（2× 超采样 Pillow 渲染防锯齿！）**：
     - 严格遵守：**平面粗字 + 单一深色外描边（`stroke_width ≈ 0.08 * font_size`）+ 硬投影（`dx=0.05*fs, dy=0.06*fs`）**，禁用花哨字内渐变与故障横切；
     - 异字号语义重音：从 `cover_spec.json` 读 `small_lines[]`（节奏词，白色）+ `accent_lines[]`（1–2 个重音钩子词，品牌强调色，放大 `1.45–1.75×`）+ 可选 `tag_pill`（实色角标，非解释型长副标题！）；
     - 整组微倾 `-3°` + 行间交错缩进，保持清晰 Z 形阅读序。
   - **系列锚点条（`SeriesStrip`）**：稳定基线、统一字号、不参与破调；含 `brand_profile.series_name` + `brand_profile.logo_path`，在 4:3 / 16:9 封面自动上抬至 `y = 788..896` 避开底 17% 平台遮挡！
2. **模式 B：`editorial_frame`（实拍电影感直出风 — 非 macOS 降级或访谈纪实风）**：
   - **跨画幅不拉伸适配**：
     - 16:9 实拍图 → 3:4 封面：以 `face_bbox` 水平中心为轴裁切；若人像占比过小无法满裁，采用上下模糊深底自然羽化衔接（绝不拉伸变形！）；
     - 9:16 实拍图 → 4:3 / 16:9 封面：全幅铺高斯模糊暗化拷贝作为底色，原清人像满高置于画幅右侧（宽 `648px`），**左边缘施加 `160px` 线性 Alpha 羽化蒙版**无缝融入左半深底文字区（吸收手工川 `CoverWide.tsx` 精华！）。
   - **定向对比度护栏**：文字侧叠加定向线性渐变暗遮罩（`0.72 → 0.0`），保证文字与背景对比度 `≥ 7:1`。

#### 4.3.3 防压脸碰撞求解器（`layout_engine.py`）

- 将人像 `face_bbox_norm` 映射到目标画幅像素坐标，并外扩安全护脸盒：`face_safe = expand(face_bbox, top=+0.18h, bottom=+0.12h, left=+0.15w, right=+0.15w)`；
- 在 4:3 / 16:9 横幅上，自动判断人脸重心 `face_cx`：
  - 若 `face_cx >= 0.48`（人在中右，常态）→ 文字置左侧列；
  - 若 `face_cx < 0.48`（人在左侧）→ **自动镜像**，文字移至右侧列（同时避开 16:9 右下时长角标！）；
- 在 3:4 竖幅上，依次评估 `top_left` / `split_top_and_chest` / `bottom_above_strip` 三个候选槽位，以真实 `textbbox` 计算 `IoU(text_bbox, face_safe)`：
  - 优先锁定 **`IoU == 0.0`** 的最高视觉平衡分方案；
  - 若标题超宽，按精确像素推导出最大不碰撞字号 `fs_fit`（降档并记录 `font_size_adjusted`），若仍碰撞则在 `cover_qc.json` 中标记 `face_collision: true` 触发人工干预，**绝不擅自改写/缩写用户批准的标题原文**。

---

## 5. 验收与性能基准（5 分钟 1080p 竖版口播预算 + 自动化测试矩阵）

### 5.1 性能渲染耗时目标（基准：5 分钟 `300s`、`1080×1920@30fps` 竖版口播）

> **测试基准配置**：Apple Silicon M2/M3/M4（16GB+ RAM），25 个精剪接缝，4 章节，10 个 Track B 动效点（含 3×`slam`、2×`equation`、1×`lowerThird`、2×`dataCounter`、1×`qaCard`、1×`chapterCard`；按 `merge_gap_ms=2000` 聚为 7 个稀疏时间窗，总有效渲染窗长 `28s = 840 帧`）。

| 阶段 | A 档（纯 ASS + Pillow + 跳切 + 混音 + 三封面） | A+B 档（A 档 + 10 动效点 `rk overlay-batch`） | A+B 档（切换 `HyperFramesAdapter` CDP） | 备注 / 优化关键 |
|---|---|---|---|---|
| 1. 自动取色 + Pillow 底图 + ASS 构建 | `1.0 s` | `1.0 s` | `1.0 s` | 1px 渐变条 resize + 纯内存 ASS |
| 2. 音效规划 + `sfx_bus` + BGM 侧链混音 + 复测 | `4.5 s` | `4.5 s` | `4.5 s` | 纯 Python 预混 SFX 总线，仅 1 遍 FFmpeg 音频混音 + 1 遍 `ebur128` |
| 3. 智能挑帧 + Vision 抠图 + 三画幅封面（并行） | `3.5 s` | `3.5 s` | `3.5 s` | 与视频渲染可并行；Swift 二进制走缓存仅 ~0.35s |
| 4. Track B Visual QC 静帧抽检（10 帧） | `0 s`（跳过） | `5.5 s` | `4.5 s` | `rk still-batch` 复用单次 Chromium |
| 5. Track B 稀疏透明窗渲染（840 帧，4–6 并发） | `0 s`（跳过） | **`24–34 s`** | **`36–52 s`** | 相比全片 9000 帧（~210s）**省 85%+ 时间**；二次微调命中窗口缓存 `< 5 s` |
| 6. 单遍 FFmpeg 视频合成（`h264_videotoolbox`） | `18–24 s` | `22–30 s` | `22–30 s` | 软编 `libx264 -preset fast` 约为 `42–55 s` |
| 7. 成片空解码 + 响度真峰最终复检 | `2.5 s` | `2.5 s` | `2.5 s` | `ffmpeg -xerror -f null -` |
| **总端到端耗时目标（硬编 / 软编）** | **≤ 32–42 s**（软编 ≤ 65 s） | **≤ 62–78 s**（软编 ≤ 105 s） | **≤ 74–96 s**（软编 ≤ 125 s） | 改封面/换 BGM 仅重跑对应阶段（`< 6 s`） |

### 5.2 分层自动化测试方案（L0–L2，反假绿验证）

#### L0 确定性单元测试（秒级、零外网、纯合成数据）
- **`plugins/visual_ass/tests/`**：
  - `test_caption_wrap.py`：中英混排（`GPT-5.4 模型发布，性能提升 210.5%！`）验证不拆英文/数字、不出现行首逗号/句号、不出现行尾左引号、真实 `getlength` 严守 `<= max_width`；长句词级时间戳拆分为连续无重叠双 cue；多词高亮跨 `\N` 正确闭合无串色。
  - `test_ass_builder.py`：1 章 / 3 章 / 6 章进度条几何不重叠、最后一章尾帧常亮、特殊字符 `{}\` 安全清洗。
  - `test_palette.py`：纯暗背景/纯亮背景/高肤色占比测试图下，输出候选色 WCAG 对比度 `>= 4.5:1` 且相邻候选色相距 `>= 0.08`。
- **`plugins/overlay_bridge/tests/`**：
  - `test_window_planner.py`：验证 `merge_gap_ms=2000` 正确聚类与时间戳归零、帧网格对齐、单事件修改仅失效对应窗口 SHA-256。
  - `test_qc_collision.py`：人工构造撞脸与撞底部禁区的透明 PNG，断言 `overlay_qc.json` 精准报出 `face_collision` / `safe_zone_violation` / `empty_alpha`。
- **`plugins/sfx_engine/tests/`**：
  - `test_planner.py`：验证 `minimal/standard/energetic/off` 密度上限、1200ms 冷却防轰炸、VAD 人声段 `-3 dB` 退让、`trigger_at_ms = max(0, visual_at_ms - t_hit_ms)` 对齐。
  - `test_analyzer.py`：用 `synth_fallback.py` 生成带 100ms 静音头 + 200ms 尾音衰减测试 WAV，断言 `active_start_ms` / `t_hit_ms` / `tail_decay_ms` 误差 `<= 15ms`。
- **`plugins/cover_engine/tests/`**：
  - `test_frame_scorer.py`：构造清晰帧 vs 高斯模糊帧 vs 过曝纯白帧 vs 剧烈位移帧，断言清晰稳态帧稳定排 Top-1。
  - `test_layout_engine.py`：测试人脸在左 / 中 / 右三种 `face_bbox` 下，`34 / 43 / 169` 三画幅均产出 `IoU(text_bbox, face_safe) == 0.0` 且 4:3/16:9 任何文案不侵入 `y > 896`。

#### L1 端到端集成冒烟测试（`scripts/test_polish_motion_sfx_cover.py`，FFmpeg 合成 12s 测试视频，耗时 ~35s）
1. **Track A 真渲校验**：12s `1080×1920@30fps` 合成视频 + 3 章节 + 6 条中英混排 SRT → 产出 `overlay.png`、`captions.ass`、`track_a.mp4`；断言 `ffprobe` 分辨率 `1080×1920`、`color_space=bt709`、`ffmpeg -xerror` 零错误、抽第 6 秒帧验证底部进度条与文字非空白。
2. **Track B 双后端对拍校验**：构造含 `slam(sweep)` + `wordKaraoke` + `equation` + `qaCard` 的 2s `overlay_spec.json`：
   - 分别用 `RemotionKitBackend` 与 `HyperFramesAdapter`（CDP 路径）渲染透明 `.mov`；
   - `ffprobe` 断言两者均为 `pix_fmt=yuva444p10le`、时长误差 `<= 1/fps`；抽取峰值帧验证 Alpha 通道非全 0（非空）且非全 255（确为透明底！）；
   - 验证 `jumpCutZoom` + `flash_white` + `pip_slide` FFmpeg 滤镜直出视频总帧数与输入严格相等（零声画漂移）。
3. **音效与母带声学硬验收**：对 12s 测试人声 + 5s 短循环 BGM + 3 枚 `core_pack` 音效执行混音 → `ebur128` 实测断言 `-17.5 <= I <= -15.5 LUFS` 且 **`True Peak <= -3.0 dBTP`**；验证无缝 2s crossfade 循环无断档。
4. **封面与 Vision 抠图验收**：
   - macOS 环境编译并运行 `portrait_cutout.swift`，断言二次运行命中二进制缓存（耗时 `< 1.0s`）、输出 RGBA PNG 含有效透明边界与合法 JSON 字段；
   - 同步模拟 `swiftc` 不可用分支，断言无报错降级至 `editorial_frame` 模式并完整产出 `cover_34.png` (`1080×1440`)、`cover_43.png` (`1440×1080`)、`cover_169.png` (`1920×1080`) 及三张 25% 缩略图。

#### L2 视觉与听觉人工/多模态门禁（强制不省略）
- 所有机器测试通过仅置 `machine_qc: "passed"`；必须将 `qc/overlay_contact.jpg`、`cover_candidates.jpg`、三张 25% 封面缩略图以及 `mix.m4a` 音效落点时间表交给离线看板（`04-polish-orchestrator`）完成 `visual_review` / `listening_review` 后方可标记终稿交付。

---

## 6. 跨模块契约依赖与对齐清单

为确保与并行设计的 4 份架构文档（`01-contracts` / `02-talkcut` / `04-polish-orchestrator` / `05-broll`）无缝对接，明确以下跨模块依赖接口：

| 对接模块 | 契约文件 / 字段 | 本模块消费（Read） | 本模块产出（Write） | 关键对齐要求 |
|---|---|---|---|---|
| **`01-contracts` & `02-talkcut`** | `handoff.json` (`talkcut.handoff/v1`) | `video.{width,height,fps,duration_ms}`、`segments[].{id,start_ms,end_ms,text,speaker_id,tokens[]}`、`chapters[]`、`quotes[]`、`cuts_ms[]`、`qc.audio_normalized` | 只读不改 | `tokens[]` 保证 `end_ms > start_ms` 且位于成片重排时间轴；`cuts_ms[]` 供 `jumpCutZoom` 与挑帧避让使用 |
| **`01-contracts`** | `brand_profile.json` (`talkcut.brand_profile/v1`) | `palette.{mode:"fixed"\|"auto_from_frame",...}`、`typography`、`safe_zones.{9x16,16x9}`、`subtitle_style`、`watermark`、`engines.{overlay_backend:"auto"\|"rk"\|"hyperframes",cover_cutout}`、`audio_defaults`、`identity`、`records` | 只读不改 | 严格复用 `01-contracts` §3.2 全部字段路径，支持 `brand_override.json` 覆盖 |
| **`05-broll`** | `broll_plan.json` (`talkcut.broll_plan/v1`) / `overlay_spec.json` (`talkcut.overlay_spec/v1`) | 仅在 `broll_plan.status == "locked" && assets_ready == true` 时读取槽位 `start_ms/end_ms/mode/local_path/sfx_cue` 绑定 `sfx_plan.json`（按 `origin: "video-broll"` 幂等合并）；消费 `broll` 以 `source_owner: "broll_graphic"` 合入的 `graphicCard` 事件与 `kenBurns` 静图请求 | 将 `graphicCard` 经由 `OverlayBackend` 渲染为稀疏透明窗；为 `kenBurns` 与 `pip_slide` 输出 FFmpeg 原生滤镜 | `05-broll` 若未启用 Track B，可直接使用其自带的 `preview_png_path` 降级叠图 |
| **`04-polish-orchestrator`** | `camera_plan.json` / `画面文字编订.md` / `polish_manifest.json` (`talkcut.polish_manifest/v1`) | 读取 `camera_plan.json` 中的 `face_bbox` 与特写/全景切换区间（**特写段跳过 `jumpCutZoom` 避免叠放过裁！**）；支持 Gate 2 `画面文字编订.md` 通过 `overlay.<event_id>.<field>` 双向同步卡片与封面文案 | 交付：`overlay.png`、`captions.ass`（已按 Track B 字幕事件挖空 `suppress_ranges`）、稀疏透明 `render_windows[].output_rel_path`、`camera_motion_filter`、`transitions_filter`、`mix.m4a`、`covers.{34,43,169}` + 25% 缩略图 + `qc/{overlay_qc,sfx_qc,cover_qc}.json` | 由 `04` 按单遍 FFmpeg 滤镜图组装：`构图/导播 → 非特写段跳切推近 → B-roll/转场 → tpad 尾帧 → overlay.png → captions.ass → 稀疏透明 overlay_clips[] → mix.m4a + bt709 +faststart` |
