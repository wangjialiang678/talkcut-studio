# 项目级实证踩坑与避坑手册 (Pitfalls)

> **维护纪律**：只记录经真实运行、真机实测或盲测验证的硬核踩坑与根治解法，只追加不删改。

---

## 1. 透明 ProRes 4444 `.mov` 叠层会 100% 丢失 `backdrop-filter` 毛玻璃（双引擎共有）
- **实证现象**：在 Apple M5 上实测 Remotion `4.0.515` 与 HyperFrames `0.9.106`，只要组件含 `backdrop-filter: blur()` 或 `mix-blend-mode` 并按纯透明 ProRes 4444 `.mov` 导出交 FFmpeg 叠加，毛玻璃折射 **100% 彻底消失**（退化成半透明灰膜，背后画面依然锐利）。
- **根因**：Chromium 渲染透明页时只能模糊自身画布像素（`alpha=0` 空背景），无法感知外部 FFmpeg 底片。
- **规避解法**：严禁对 `requires_live_backdrop: true` 组件走盲透明 MOV。按场景三选一：① 常规用深色半透明底板（零耗时）；② 需柔焦用 FFmpeg 局部 `boxblur`；③ 仅极少数高光名牌裁出 `±0.1s` 的 `4–6s` 局部底片进浏览器内合成再拼回。

## 2. 包装层存在 2 处底层执行断层，不修通则上层风格开关只是“纸面生效”
- **实证现象**：源码对账发现：① `src/cutpoint_lab/polish/orchestrator.py` 主合成路径对 BGM 硬编码了 `sidechaincompress`，与 `plugins/sfx_engine/mixer.py` 形成双轨分裂；② `plugins/visual_ass/plate.py` 在 `render_static_plate()` 中无条件烘焙顶部黑渐变，关掉进度条后顶部仍被压暗。
- **规避解法**：Sprint 1 优先删除 `orchestrator.py` 平行侧链拼图统一收口到 `sfx_engine`（`sfx_plan/v2`），并在 `plate.py` 彻底拆开 `scrim_enabled` / `progress_bar_enabled` / `title_appear_section`。

## 3. 两家独立外包团队踩中同一双品控盲区（右侧越界 + 音频削波）
- **实证现象**：人文访谈标杆（`n=1`）与单人口播外包系列（`n=5`）**全部**出现顶标副题越过竖屏右侧 `x > 0.88`（撞平台互动栏）及导出母带真峰值 `> 0 dBTP`（`+0.55` 至 `+2.8 dBTP`）；外包口播另存在 5/5 名牌漏字、末字后 `0–0.32s` 拦腰截断尾音与胸口印花撞白字幕。
- **规避解法**：`visual_ass` 硬锁竖屏安全区 `x∈[0.05, 0.85], y∈[0.08, 0.78]`；音频出口强制双遍限幅 `<= -1.0 dBTP` + `1.2s` 自动淡出；履历唯一真源收口进 `brand_profile` + Gate 2 锁字；前期拍摄避开玻璃反光与胸口大印花。

## 4. 多机位实拍大素材（81 GB 4K 10-bit）高频边界坑（已于 `d09eb6f` 根治）
- **实证现象**：真实多分卷 4K 10-bit 访谈素材暴露出：长录分卷 `camera_only` 未拼接、晚开机位扫描方向遗漏、10-bit 色彩采样路径异常、全量音频抽取过慢、以及 `sanitized` 包装模式原片泄露门禁与首帧打码时钟偏移。
- **规避解法**：已在 `d09eb6f` 落盘多分卷拼接、前向晚开扫描、窗口化音频抽取、10-bit 色彩匹配、首帧打码补齐与 `picture_locked` 防下游二次裁切守卫；后续测试大素材坚持短窗验证避免全量重编码。

## 5. 标杆拆片工具链冷启动盲测挖出的 5 处误报源（已于 `video-analyze` v1.1.0 根治）
- **实证现象**：纯耳听易把中文爆破音 `b` 误疑为 SFX；背景运镜检测易被白色常驻顶标带偏；冷开场纯包络互相关易误匹配；单特征音效模板误报高达 148 处；微条带易把标题突现误标为模糊帧。
- **规避解法**：强制频段硬验 + ASR 句锚对齐 + 8 频带余弦门控（`148→13`）+ 局部谷值模糊检出；且所有多样本系列拆解必须先做 SHA-256 去重与留出盲验防过拟合。

## 6. FFmpeg 8.0.1 多路音频滤镜图 `acopy`/`anull` + `sidechaincompress` + `amix` 约 20% 随机永久死锁坑（已于 `3ebc958` 根治）
- **实证现象**：在 FFmpeg 8.0.1 下，当 `asplit` 后的音频支路经冗余 `acopy`/`anull` 串联进 `sidechaincompress` 再汇入 `amix` 时，会以约 **20% 概率触发滤镜图内部帧队列互锁**，进程永久挂起直至超时强杀。
- **根因**：FFmpeg 8.0.1 多输入滤镜图在 `asplit` + 冗余透传节点 + 双输入 `sidechaincompress` + `amix` 环路拓扑中存在异步帧调度竞态。
- **规避解法**：彻底移除 `asplit` 到 `sidechaincompress` / `amix` 之间的冗余 `acopy`/`anull` 透传节点并保持直连拓扑，经连续 **50/50 次压测零死锁**验证通过。

## 7. 多段 BGM / SFX 叠加总线 16-bit PCM 限幅前硬削波与短曲时钟漂移坑（已于 `3ebc958` 根治）
- **实证现象**：多段 BGM 拼接叠加 SFX 时，若中间总线仍以 16-bit 整型 `pcm_s16le` 落盘，峰值超过 `0 dBFS` 在进入终级 `alimiter` 前即发生不可逆硬削波；同时不同采样率短曲循环拼接易产生微小时钟漂移，导致干声窗切点偏位或衔接咔嗒声。
- **根因**：16-bit 整型无头部余量（headroom），且异构采样率短曲在分段滤镜里累积舍入误差。
- **规避解法**：全音频内部总线统一改用 IEEE float32（`pcm_f32le`）保留无限动态余量至终级限幅器，全输入强制归一化至统一 **48 kHz** 时钟，并用逐样本精度 `aeval` 实施干声窗静音掩码。

## 8. FFmpeg 9.1 `-/filter_complex` 兼容与 macOS Homebrew 默认版缺 `libass` 坑
- **实证现象**：升级 FFmpeg 9.1 后部分旧式 `filter_complex` 脚本参数写法行为变化；同时 macOS 默认 `brew install ffmpeg` 未编入 `libass`，导致 ASS 字幕硬烧静默跳过。
- **规避解法**：统一规范 `-filter_complex_script` 传参；macOS 统一安装 `brew install ffmpeg-full` 并将 `/opt/homebrew/opt/ffmpeg-full/bin` 前置至 `PATH`，在 `pe doctor` 中显式核验 `libass` 滤镜。

## 9. 阿里云百炼 `qwen-vl-plus` 停服/限流与思考模型输出非 JSON 坑
- **实证现象**：空镜 VLM 打标默认调用旧 `qwen-vl-plus` 时频繁报错；切到新一代 `qwen3.7-flash` 若未关闭思考模式，会输出冗长思考过程拖慢耗时并破坏 JSON 解析。
- **规避解法**：云端 VLM 默认切换至 **`qwen3.7-flash`**，强制传 `enable_thinking=False`，并配置 3 级降级链 **`qwen3.7-flash → qwen3.5-flash → qwen3-vl-plus`**（遇 403/404 自动切换）。

## 10. 59.94fps 非帧对齐硬切引发“双切闪跳”坑
- **实证现象**：59.94fps 多机位实拍在毫秒级粗切时，相邻切点与物理帧边界存在半帧误差，叠加虚拟缩放后出现 1–2 帧画面闪跳。
- **规避解法**：启用物理多机位脚架锁画幅（零虚拟缩放）并将切点严格吸附至目标帧率 PTS 网格，彻底消灭双切闪跳（大树 v5 实测 0 闪跳）。

## 11. 顶部章节进度条误套竖屏右侧 `x_max=0.85` 导致整体偏左坑
- **实证现象**：将 9:16 竖屏右侧互动栏安全边界（`x_max=0.85`，本意仅针对中下部 `y ∈ [760, 1630]` 互动按钮区）全局套用到顶部章节进度条，导致顶部进度条明显左偏不对称。
- **规避解法**：顶部区域（`y < 360`）与右侧互动栏垂直区间解耦，顶部进度条按左右对称边距布局，仅对中下部字幕与卡片施加 `x_max=0.85` 约束。

## 12. `picture_locked` 护栏误压制显式传入的 9:16 `--camera-plan` 坑
- **实证现象**：物理多机位横屏成片带 `picture_locked=true` 防自动二次裁切，但当用户明确要把该横片做 9:16 竖屏并显式传入 `--camera-plan` 时，护栏误将其一并压制。
- **规避解法**：`picture_locked=true` 仅抑制自动生成的虚拟跳切推近与隐式裁切，显式传入 `--camera-plan` 时放行并与脚架锁画幅安全共存。

## 13. Gate 2 修改屏幕文案后残留旧 `highlights` 导致高亮错位坑
- **实证现象**：用户在 Gate 2 `画面文字编订.md` 修改了动效卡片或金句文字，若沿用旧的关键词 `highlights` 数组，会导致高亮词匹配失败或落到错误字符上。
- **规避解法**：`copy_sheet.py` 应用修改时自动检测文案变化并重新计算失效 `highlights`；同时注意需同步失效旧 `render_windows` 缓存（Sprint 5 彻底闭环）。

## 14. 音频规划器 VAD 误压制开场 Whoosh 与金框盖章震撼音效坑
- **实证现象**：常规抗噪规则在人声活跃期自动压低或丢弃 SFX，导致冷开场甩镜 Whoosh（提前硬切 `-150~-190ms` 重叠句尾人声）与 `gold-seal-slam` 盖章重击被误杀或压得听不见。
- **规避解法**：在 `sfx_engine/planner.py` 为开场转场与旗舰 `emphasis_presets` 冲击事件显式标注 `vad_exempt=True`，豁免常规人声期抑制。

## 15. `HTTP/1.0` 简易文件服务无 `Cache-Control: no-cache` 致浏览器看不到新渲染成片坑
- **实证现象**：覆盖渲染同名 `final.mp4` 后，在旧 `HTTP/1.0` 本地静态服务下刷新审片页，浏览器仍强缓存旧视频流，误以为改动没生效。
- **规避解法**：审片服务统一走 `HTTP/1.1`（支持 `Range` 拖动）并显式下发 `Cache-Control: no-cache, no-store`，或直接经 `pe studio` 预览。

## 16. `~/.talkcut/brands/default.json` 旧字段覆盖风格包字号并泄露占位名坑
- **实证现象**：早期生成的全局 `brands/default.json` 带有硬编码小字号与默认占位人名，在配置合并时反向覆盖了新风格包的排版字号或把占位名带进封面/名牌。
- **规避解法**：明确 Brand 仅覆盖身份/色板/字体/水印，排版字号由 Style Pack 优先主导；定期用 `pe brand audit` 清理空占位身份字段。

## 17. `trim-fillers` 收缩时间轴后旧 B-roll / BGM 锚点整体偏移坑
- **实证现象**：声道级微切（如实切 42 处口癖净缩 `-19.34s`）后，视频总时长与所有词级时间戳前移；若下游仍读取微切前生成的 `broll_plan.json` 或分幕 BGM 时间点，空镜会严重抢拍错位。
- **规避解法**：`trim-fillers` 必须前置在 `video-broll` 与 `video-polish` 之前执行；时间轴变更后强制基于新 `handoff.json` 重新规划并校验 `handoff_sha256`。

## 18. `unittest discover` 静默漏收 pytest 顶层测试函数坑
- **实证现象**：主测试入口 `scripts/run_tests.py` 使用 `unittest discover`，不会收集非 `unittest.TestCase` 子类的纯 `pytest` 顶层 `def test_*` 函数（导致 Sprint 3 视觉对齐的 9 条用例在全量跑中静默收集为 0 条）。
- **规避解法**：所有入仓测试统一继承 `unittest.TestCase`（或在 `run_tests.py` 显式校验零收集即失败），严禁混写裸 pytest 函数造成假绿。

---

## 2026-12-01（晚）· 实拍 Dogfood & Stage 1+2 句内去口癖实证踩坑

## 19. 手机 MP4 容器 `audio_start_s` 偏移在本地抽 WAV 与云端抽 `.m4a` 两处同时被丢弃（已于 `22e03e9` / `defd8e1` 根治）
- **实证现象**：实拍手机竖屏 MP4 携带 `video_start_s = 0.0`、`audio_start_s = +0.144s`；本地 `extract_audio()` 抽 WAV 与云端 `Qwen3AsrRunner` 抽 `.m4a` 均丢弃容器起点偏移，导致全片 ASR 词时间戳与 RMS 帧相对 MP4 播放时间系统性提前 `144ms`，删「然后」实际切在静音期而把真发音完整留下。
- **根因**：FFmpeg 默认抽音未补偿 MP4 `elst` / `start_time` 正偏移，导致抽出的音频 `t=0` 与视频展示时间 `t=0` 脱节。
- **固化防线**：本地 `features.py` / `multicam/filler_trim.py` 与云端 `studio/asr_runner.py` 抽音统一加 `-af aresample=async=1:first_pts=0`（云端带滤镜不支持时的受控回退），并固化零点对齐回归单测（误差 `< 2ms`）。

## 20. FFmpeg 8.x 原生 AAC `twoloop` 编码器在 16kHz/64k 前导静音帧上死锁（已于 `defd8e1` 根治）
- **实证现象**：云端 ASR 抽 `.m4a` 叠加 `-af aresample=async=1:first_pts=0` 补齐前导静音后，FFmpeg 8.x 默认原生 AAC 编码器在 `16kHz / 64k` 码率下偶发/必现挂起死锁。
- **根因**：FFmpeg 8.x 原生 AAC 默认 `twoloop` 码率控制算法在低采样率前导纯静音帧上会陷入收敛死循环。
- **固化防线**：`studio/asr_runner.py` 云端抽音强制显式传入 `-aac_coder fast` + `-nostdin`，彻底绕开 `twoloop` 死锁与子进程 stdin 阻塞。

## 21. 句首/句尾删词未锁护栏导致 padding 吞回已删口癖（已于 `22e03e9` 根治）
- **实证现象**：删掉句首「然后」或句尾「呢/啊」后，字幕已净空，但 `plan.ranges` 被向前/向后外扩（如 `6400 → 6240ms`、`90490 → 90410ms`），已删口癖在成片音频中再次完整出现。
- **根因**：`strategies.py` 仅对句内拆分段锁定内侧边界；句首/句尾删词时边界词被直接丢弃，下游 `hybrid_valley` / `token_padding` 无约束地向外扩 `-80 ~ -160ms`，重新包入已删词发音段。
- **固化防线**：在 `paper_edit/state.py` 与 `strategies.py` 记录并锁定被删首尾词边界 `explicit_start_floor_ms` / `explicit_end_ceiling_ms`，严禁 padding 侵入已删词区间，同时允许在删词与保留词间的真实声学谷底微调。

## 22. 多词长口癖/假启动（`>=360ms`）内搜索窗固定 `60ms` 错过真静音谷底（已于 `747f4b3` 根治）
- **实证现象**：处理多词长口癖或假启动（时长 `>=360ms`）时，实测 ASR 边界误差 P95 达 `90–120ms`，固定 `60ms` 内部搜索窗落在高能元音腹地而错过 `-35dB / -48dB` 真静音谷底，导致误判不可切或切口残音。
- **根因**：谷底搜索窗按短单字口癖硬编码为 `60ms`，且测得的谷底边界未回写实际切点。
- **固化防线**：`cutability.py` 对 `duration_ms >= 360` 的长口癖/假启动自适应将内部搜索窗放宽至 `120ms`（上限受 `duration_ms // 3` 保护绝不侵入邻词），并将 `snapped_start_ms` / `snapped_end_ms` 回写切点与 `paper_edit/state.py` 生效。

## 23. 删掉句中口癖/假启动后左右幸存词撞成叠词（已于 `b29d4cb` 根治）
- **实证现象**：删掉句中填充词或假启动后（如「他们[生][这个]他们」），原本被隔开的左右幸存词直接相撞变成病句叠词（「他们他们」）。
- **根因**：口癖识别只孤立标记中间停顿词，未联动检查删除后左右幸存词的衔接重复。
- **固化防线**：规则引擎（`studio/filler_detect.py`）与 LLM 提示词（`prompts/filler-sweep.md`）双路接入 `resolve_post_cut_duplicates`，自动将左侧残余重复词向左吸收并入删除区间。

## 24. 原地重算对齐修改 `transcript.json` 未同步 `edl["transcript_sha256"]` 触发 Studio 清空 EDL
- **实证现象**：对既有项目原地重算对齐并覆写 `transcript.json` 后，重新打开 Studio 触发防错位重置，直接清空用户已完成的 EDL 勾删与编排记录。
- **根因**：Studio 加载 Cut 时强校验 `edl["transcript_sha256"]` 与磁盘 `transcript.json` 哈希一致，任何未同步哈希的原地改稿都会被视为底稿变更而重置 EDL。
- **固化防线**：原地重算/修补 `transcript.json`（且句子/词索引结构兼容）时，必须同步更新对应 Cut 的 `edl["transcript_sha256"]`；若结构不兼容则显式新建 Cut 而非静默覆盖。

## 25. 60fps `requestAnimationFrame` 每帧重写按钮 `innerHTML` 导致暂停按钮偶发吃点击（已于 `b8874fa` 根治）
- **实证现象**：Studio 播放视频期间点击播放/暂停按钮偶发无响应，必须连点多次才能停住。
- **根因**：`player.js` 的 `requestAnimationFrame` 循环以 60fps 每帧无条件重写 `el.playBtn.innerHTML`，在 `mousedown` 与 `mouseup` 之间销毁并重建 SVG 节点，导致浏览器丢弃 `click` 事件。
- **固化防线**：引入 `lastTransportPlaying` 差分状态守卫，仅在播放态真实切换时更新按钮 DOM，并在 `togglePlay()` 中即时触发一次状态同步。

## 26. 自有实拍纪实空镜因含正脸/界面文字被图库防侵权水印过滤器清零命中（已于 `b8874fa` 根治）
- **实证现象**：为活动分享或产品演示口播编排用户自有本地私房空镜时，检索命中清零，全部回退到线上图库。
- **根因**：面向在线免版权图库的防侵权/防水印过滤策略（默认 `allow_frontal_face=False`、`allow_text=False`）被一刀切套用到本地私房库，把活动纪实人物与产品屏幕 UI 录屏全部筛掉。
- **固化防线**：`broll/planner.py` 检索本地私房库时优先匹配纯空景，无干净命中时自动降级放开 `allow_frontal_face=True` 与 `allow_text=True`；线上图库继续严格拦截水印与抢镜正脸。
