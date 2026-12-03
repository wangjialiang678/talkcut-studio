# TalkCut 全量 CLI 子命令速查（24 个核心命令）

所有命令支持 `--json`（stdout 输出结构化单行 JSON，进度日志全走 stderr）与 `--workspace <DIR>`（默认 `~/talkcut-workspace`）。

## 1. 环境自检与品牌配置

| 子命令 | 常用参数 | 职责说明 |
|---|---|---|
| `doctor` | `[--full] [--init] [--json]` | 检查 Python 3.11+、ffmpeg/ffprobe、avconvert、uv、凭据状态（无 Key 不报错）、国内镜像与插件就绪态 |
| `brand` | `init\|list\|show\|set [--confirm]` | 管理 `~/.talkcut/brands/*.json` 与项目 `brand_override.json`；严格禁止写入密钥字段 |

## 2. 前置诊断、清洗与快捷媒体运维

| 子命令 | 常用参数 | 职责说明 |
|---|---|---|
| `prep` | `<VIDEO> [--probe] [--luma]` | 毫秒级 `ffprobe` 探针（HDR/DOVI/旋转/音轨）与可选 5 点亮度诊断 |
| `prep` | `<VIDEO> --hdr [auto\|avconvert\|ffmpeg] [--out PATH]` | iPhone Dolby Vision / HLG / PQ 转标准 `bt709` SDR |
| `prep` | `<VIDEO> --brighten [bright-documentary\|warm-studio] [--preview S]` | 暗光 `curves + colorbalance` 提亮（`-c:a copy` 无损原声） |
| `prep` | `<VIDEO> --strip-deadzones [--min-deadzone 15] [--silence-db -42] [--dry-run]` | 音频静音 + 黑屏/静止帧双证粗砍茶歇死区，生成时间映射表 |
| `prep` | `<VIDEO> --sync <EXT_AUDIO> [--offset-ms F] [--max-offset 30] [--keep-original-audio]` | 纯 stdlib 两阶段互相关音画对齐（`-c:v copy` 无损合轨） |
| `prep` | `<VIDEO> --compress [--crf 23 \| --target-mb 50] [--max-height 1080]` | 快捷体积压缩（按目标 MB 推算码率） |
| `prep` | `<VIDEO> --extract-audio [--format m4a\|wav\|mp3\|flac] [--ar 48000] [--mono]` | 快捷提取音轨（AAC→m4a 零损秒抽） |
| `prep` | `<VIDEO> --remux --to mp4\|mov\|mkv [--out PATH]` | 零重编码快速换封装并加 `+faststart` |

## 3. 双模转写与字幕缓存

| 子命令 | 常用参数 | 职责说明 |
|---|---|---|
| `transcribe` | `<VIDEO...> [--asr-mode cloud\|local\|auto] [--local-engine auto\|mlx-qwen3\|sherpa-paraformer] [--local-model SPEC] [--diarize\|--no-diarize] [--vocab ID_OR_PATH] [--auto-prep]` | 自动前置探针 + 词级时间戳转写（云端默认 `qwen-audio-3.1-asr-flash-filetrans`），产出 `transcript.json`、`vad.json` 与全文 `.srt` |
| `cache backfill` | `<PROJECT> [--namespace <ns>]` | 按内容 SHA-256 + `namespace` 补录全局字幕缓存 |

## 4. 选段、重读择优与长视频规划

| 子命令 | 常用参数 | 职责说明 |
|---|---|---|
| `retake-align` | `<PROJECT> [--script PATH] [--cut retake] [--apply]` | 纯 stdlib DP 多遍重读择优（支持有提词稿与无提词稿双模式） |
| `select` | `<PROJECT> --brief "..." [--redline [PATH]] [--cut default]` | 云端 LLM 一键口播精剪初选，可选生成 Markdown 划线修订对照稿 |
| `compose` | `<PROJECT> <SCRIPT> --cut <name> [--ai]` | 将外部定稿文案精准对齐回原视频词时间戳生成 Cut |
| `content-map` | `<PROJECT> [--analyze]` | 提取 1h+ 实录的论点、背景与大主题结构地图 |
| `quotes` | `<PROJECT> [--analyze]` | 按主题挖掘高密度金句候选 |
| `plan` | `<PROJECT> [--duration 3-5] [--tightness standard\|tight] [--no-split] [--repeat-hook] [--intent cut_fillers,hook_first] [--brief "..."]` | 端到端拆分多主题（或 `--no-split` 单主题）、挖掘金句并批量创建 Cut |
| `cuts` | `<PROJECT> [--create <name> --from blank\|copy:<c>\|topic:<id>]` | 管理同一母片下的多版本切片 Cut |
| `budget` | `<PROJECT> --cut <name> [--fit strict\|complete\|keep_quotes]` | 时长预算核算与超长删减建议 |

## 5. 字幕质量、语义反审与人工锁稿（Gate 1）

| 子命令 | 常用参数 | 职责说明 |
|---|---|---|
| `check` | `<PROJECT> [--json]` | 扫描低置信度识别词与参考字幕差异 |
| `fix` | `<PROJECT> [--dict-only \| --auto]` | 词典批量纠错或 AI 复核纠错 |
| `corrections` | `list \| add <wrong> <right> [--term]` | 管理工作区全局纠错词典与专有名词表 |
| `reference` | `<PROJECT> <SRT_OR_VTT>` | 登记外部参考字幕用于差异比对 |
| `undo` | `<PROJECT> <CHANGE_ID> [--cut <name>]` | 按 `CHANGE_ID` 撤销任意纠错或语义捞回变更 |
| `semantic-review` | `<PROJECT> [--cut default] [--json]` | 独立语义反审员：检逻辑断层/主语漂移/否定反转，仅建议最小捞回原句 |
| `review` | `<PROJECT> [--cut default] --serve --open` | 轻量文字确认页（阻塞至人工确认，高亮语义反审告警） |
| `studio` | `<PROJECT> [--open] [--port N]` | 完整 Paper Edit Studio 网页工作台（看画面、听接缝、双模 ASR 切换） |

## 6. 广电声学导出、自动回检与批处理

| 子命令 | 常用参数 | 职责说明 |
|---|---|---|
| `export` | `<PROJECT...> [--all] [--cut default] [--mode smartcut\|direct_copy\|reencode] [--denoise off\|auto\|deepfilter\|clearervoice\|ffmpeg] [--denoise-mix 0.90] [--normalize] [--target-lufs -16.0] [--true-peak -3.0] [--pcm-crossfade 6.0] [--speed 1.0] [--max-gap MS] [--max-intra-gap MS] [--qa fast\|full\|none] [--brand NAME] [--out DIR]` | 48kHz PCM 6ms 微淡 + 可选人声降噪 + 两遍 ebur128 静态增益 + 1.0–1.5× 保音高微加速，产出 `edited.mp4`、`edited.srt` 与 `handoff.json` (v1) |
| `qa` | `<PROJECT> [--cut default] [--mode fast\|full] [--asr-mode cloud\|local\|auto] [--window-ms 1500] [--max-seams 60] [--strict]` | `-xerror` 空解码 + 响度核验 + 接缝 ±1.5s 防吃字/残音 ASR 回检与 `nudge` 建议 |
| `run` | `<VIDEO...> [--asr-mode auto] [--brief "..."] [--redline] [--json]` | 一键串联 `prep探针 → transcribe → select → export → qa`（批量失败隔离） |
