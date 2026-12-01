# Track A 极速轻包装与 Track B 双后端透明动效

## 1. Track A：Pillow + ASS 极速轻包装（`plugins/visual_ass/`）

覆盖 80% 日常口播/访谈/课程切片，仅产出 1 张静态 RGBA 底图 `overlay.png` + 1 份动态 `captions.ass`，单遍 FFmpeg 合成速度达全片浏览器渲染的 10× 以上。

### 多平台防遮挡安全区预设
- **`universal_cn`（默认，视频号 + 抖音 + 小红书三端并集）**：顶部禁区 `y < 168`、底部禁区 `y > 1630`、右侧图标栏 `x > 920 & y ∈ [760, 1630]`、左侧边距 `x < 64`。字幕锁定 `x ∈ [110, 890]`、`y = 1510..1545`，彻底避开右侧互动栏与底部文案区。
- 其他预设：`wechat_channels`、`douyin`、`xiaohongshu`、`archive_clean`（归档洁净版）、`landscape_169`（1920×1080 横屏，底部留 92px 避播放栏）。

### 4 级配色链与 WCAG AA 矫正
1. CLI `--accent #RRGGBB` 或项目 `brand_override.json`；
2. `brand_profile.palette.mode == "fixed"`（栏目强一致）；
3. `auto_from_frame`（默认）：均匀采 5 帧做 MedianCut 量化，**对肤色锥区降权 0.25×** 避免错采人脸颜色，并对背景强制执行 WCAG 2.1 AA 对比度 `CR >= 4.5` 矫正；
4. 内置主题兜底（`dark_gold #E7C86F` / `tech_indigo #59E0FF` / `warm_amber #FFC23D` / `editorial_coral #FF7A45`）。

### 动态金色章节进度条与像素测宽字幕
- 支持 **1–6 章**、9:16 & 16:9 自适应；通过 ASS `\p1 + \t(\clip)` 逐章平滑推进，未激活/当前高亮/已读三态分离。
- **像素级双行断句**：按真实字宽切分，强制保护英文/数字/版本号原子性（不拦腰截断 `GPT-5.4`、`99.5%`）与中文避头尾标点；过长句优先按词级 `tokens[]` 拆分为 2 条连续字幕。
- **关键词高亮节制**：全片高亮句占比控制在 `25%–45%`，跨换行 `\N` 自动拆段闭合标签不污染后续文字。
- **单遍 Z-Order 关键教训**：尾帧延展 `tpad=stop_mode=clone` **必须在烧录 ASS 之前执行**，否则尾帧冻结会同步冻死字幕；字体软链至 `work/fonts/<ascii>.ttf` 避免中文路径击穿 FFmpeg 转义。

## 2. Track B：14 类字幕与剪辑动效（`plugins/overlay_bridge/`）

仅在 20% 高光时刻叠加，浏览器只渲染稀疏动效窗口（`merge_window_gap_ms: 1500`、`pad_ms: 100`），输出透明 `ProRes 4444 (.mov)` 或 `VP9 Alpha (.webm)`。对应时间窗内 Track A 自动写入 `suppress_ranges[]` 挖空，绝不出现双层重影字幕。

### 统一 DSL：`overlay_spec.json` (`talkcut.overlay_spec/v1`)
- **字幕特效组（4 项，`overlay_alpha`）**：`popIn`（弹性弹出）、`wordKaraoke`（直吃 `talkcut` 词级时间戳逐词高亮）、`typewriter`（按字或词对齐打字机 + 节流滴答）、`highlightPill`（荧光笔左到右涂抹底框）。
- **冲击与呼出卡片组（7 项 + 图解卡，`overlay_alpha`）**：`slam`（4 帧急停冲击大字 + 金色扫光/残影）、`stamp`（倾斜盖章大字）、`equation`（多步推导公式芯片）、`qaCard`（采访提问卡片）、`lowerThird`（嘉宾姓名职务条）、`chapterCard`（章节转场卡）、`dataCounter`（数字滚动 / 前后对比箭头）、`graphicCard`（承接 `video-broll` 的 5 类抽象图解卡）。
- **镜头与转场组（3 项，`ffmpeg_native`，零浏览器开销）**：`jumpCutZoom`（仅在 `Tier 0 center` 或 `wide` 段按 `cuts_ms` 做 `1.0 ↔ 1.14` 交替推近，**导播特写段自动禁用防裁脸**）、`kenBurns`（静图微推拉）、`transition`（硬切/交叉淡化）。

### 双后端切换、旗舰 `emphasis_presets` 与预演目检门禁
- **旗舰声明式重点动效（`signature-interview-v1`）**：
  - `liuqin-hook-burst`：冷开场电光青蓝 `#24CDFB` 大字裂变冲击（1.4–2.0× 常规字号），配 `vad_exempt` 开场 Whoosh；
  - `gold-seal-slam`：双层细金框急坠盖章大字 + 金光冲击波，配 `vad_exempt` 重低音冲击；
  - **首镜自适应 S4 胸口真毛玻璃名牌**：贴合人物胸口衣领安全区（绝不与顶部常驻标题混盒挂头顶），配合 FFmpeg 局部模糊底衬 + 透明前景卡片；**正文常规字幕严禁使用 `wordKaraoke` 逐词弹跳**。
- `backend.preferred: "auto" | "rk" | "hyperframes"`：
  - `rk`：本机 Remotion 透明动效引擎；
  - `hyperframes`：Apache-2.0 HTML+CSS+GSAP（内置 Chrome CDP）透明帧渲染后端。
- 渲染全片前推荐执行 `$PE polish render <dir> --style signature-interview-v1 --preview-window 12 --json` 快速预演并目检关键帧，确认文字完整、对比清晰、未压人脸与平台禁区。
