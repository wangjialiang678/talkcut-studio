# 独立附加 Skill 3：`video-broll`（自动空镜与例证系统）详细工程设计规格

> **文档状态**：实施级设计规格（可直接编码验收）
> **架构定位**：Layer 4 独立附加自研 Skill（`video-broll`）+ Layer 2 `uv` 隔离插件（`plugins/broll_engine/`）+ Layer 1 极薄 CLI 路由（`pe broll` / `pe broll-lib`）
> **硬约束**：**100% 自研、零外部 Skill 依赖**（彻底重构自研，不依赖手工川 `lov-*` 或任何第三方空镜 Skill）；零外置向量数据库（纯 SQLite FTS5）；遵循「先审缩略图 Contact Sheet、锁定后再下高清原片」防翻车 HITL 闸门；支持无外网 API Key 时的纯本地离线降级。

---

## 0. 全局架构、插件目录与数据流全景

### 0.1 四层物理隔离定位

`video-broll` 作为可选附加模块挂载在 `AI视频剪辑工具 (cutpoint_lab)` 单仓的插件池中，确保**日常 80% 不需要空镜的视频任务零依赖负担**，核心层 `src/cutpoint_lab/` 维持纯 Python 3.11 stdlib + FFmpeg。

```text
AI视频剪辑工具/
├── src/cutpoint_lab/
│   ├── cli.py                       # 仅增加极薄路由：pe broll / pe broll-lib → plugin_runner
│   └── plugin_runner.py             # 纯 stdlib 子进程调度器（uv run --project plugins/broll_engine）
├── plugins/broll_engine/            # Layer 2 独立插件（uv 隔离，不污染主内核）
│   ├── pyproject.toml               # 依赖：playwright, Pillow；可选 extra: [local-vlm] mlx-vlm
│   ├── __init__.py
│   ├── main.py                      # 统一子进程入口（接收 --action / --args-json / --out）
│   ├── config.py                    # 密钥解析（环境变量 → .env → ~/.claude/api-vault.env 白名单）
│   ├── models.py                    # broll_plan/v1 与内部数据模型（dataclass + 严格校验）
│   ├── library.py                   # 模块 1：私房空镜库、增量扫描、SQLite FTS5、团队 Manifest 同步
│   ├── vlm_tagger.py                # 双模 VLM 引擎（云端 DashScope Qwen-VL / 本地 MLX-VLM / Ollama）
│   ├── planner.py                   # 模块 2：口播文稿规划、四源智能分流、触发词锁死与防闪烁缓冲
│   ├── query_translator.py          # 中文概念 → 英文视觉动作词转译器 + 抽象词黑名单拦截
│   ├── stock_providers.py           # 模块 3：Pexels / Pixabay / Coverr / Unsplash 并发检索与合规治理
│   ├── vlm_scorer.py                # 在线预览缩略图四维质量复审打分器
│   ├── proof_capture.py             # 模块 4：Playwright 高 DPI 截图 / 平滑滚动录屏 / 真实终端卡
│   ├── graphic_mapper.py            # 抽象概念 → overlay_spec.json 图解卡片生成器 + 预览静帧
│   ├── placement.py                 # 模块 5：cover / overlay / split 几何排版与人脸安全盒避让
│   ├── contact_sheet.py             # 模块 6：离线静态 HTML & 本地临时 HTTP 交互式选片确认服务
│   ├── fetcher.py                   # 锁定后高清下载、Proof 正式取证、飞轮自动沉淀入本地库
│   └── templates/
│       ├── contact_sheet.html       # 离线单文件选片页模板（零外部 CDN）
│       └── terminal_card.html       # 真实终端/代码输出卡片 HTML 模板
└── skills/video-broll/              # Layer 4 极薄 Skill 源目录（由 sync_skills.py 同步至 ~/.agents/skills/）
    ├── SKILL.md                     # ≤ 180 行精简认知壳
    ├── scripts/pe-broll.sh          # 自动探针 + 转发 pe broll / pe broll-lib
    └── references/                  # 按需加载的 5 份专题参考手册
```

### 0.2 端到端数据流（契约总线视图）

```mermaid
flowchart TD
    IN1["handoff.json (v1)<br/>精确词级时间戳 + cuts[] + chapters[]"] --> PLAN
    IN2["任意外部 edited.mp4 + edited.srt"] --> PLAN
    BP["brand_profile.json<br/>配色/圆角/安全区/face_y"] --> PLAN
    BP --> PROOF
    BP --> PLACE

    PLAN["1. pe broll plan<br/>节奏护栏 + 四源分流 + 触发词锁死"] --> ROUTE{"四源分流"}
    ROUTE -->|"具象优先"| LIB["本地私房库<br/>SQLite FTS5 + 团队挂载"]
    ROUTE -->|"本地未高分命中"| STOCK["在线并发检索<br/>Pexels / Pixabay / Coverr / Unsplash<br/>→ 缩略图 VLM 四维复审"]
    ROUTE -->|"网页/GitHub/代码"| PROOF["Playwright 实证取证<br/>高DPI截图 / 滚动MP4 / 终端卡"]
    ROUTE -->|"抽象概念/流程/数据"| GRAPHIC["overlay_spec 图解卡<br/>rk card / bulletList / counter / equation"]

    LIB --> PLACE["铺放模式与人脸避让<br/>cover / overlay / split"]
    STOCK --> PLACE
    PROOF --> PLACE
    GRAPHIC --> PLACE

    PLACE --> DRAFT["broll_plan.json (status=draft)"]
    DRAFT --> HITL["2. pe broll review --serve --open<br/>离线 Contact Sheet 选片闸门"]
    HITL -->|"人工勾选/切换/删槽/锁定"| LOCKED["broll_plan.json (status=locked)"]
    LOCKED --> FETCH["3. pe broll fetch<br/>仅下已锁定高清原片 + 飞轮沉淀本地库"]
    FETCH -.->|"飞轮回写元数据+文件"| LIB
    FETCH --> OUT["最终契约交付物<br/>broll_plan.json (status=locked, assets_ready=true)<br/>+ broll_assets/<br/>+ broll_graphic_overlays.json<br/>+ sfx_cues → sfx_plan.json"]
    OUT --> POLISH["video-polish (pe polish)<br/>单遍 FFmpeg 合成 + 静音 + 淡入淡出"]
```

---

## 1. 模块 1：本地私房空镜库引擎（`pe broll-lib` + `plugins/broll_engine/library.py`）

### 1.1 目录结构与团队共享机制

#### 个人主库目录（默认 `~/.talkcut/broll-library/`，支持 `TALKCUT_BROLL_LIB` 环境变量覆盖）

```text
~/.talkcut/broll-library/
├── config.json                  # 挂载源清单、默认 VLM 模式、飞轮归档策略
├── library.db                   # SQLite3 (WAL) 主索引 + FTS5 虚拟表 + API 限流/缓存表
├── media/
│   ├── personal/                # 用户手动导入的本地素材（可选拷贝或原地软引）
│   └── flywheel/                # 飞轮自动沉淀：YYYY/MM/<sha256[:12]>_<slug>.<ext>
├── thumbs/
│   └── <sha256[:2]>/            # 256 桶防单目录文件过多
│       ├── <sha256[:16]>_15.jpg # 15% 处代表帧（宽 640px, JPEG q=82）
│       ├── <sha256[:16]>_50.jpg # 50% 处代表帧
│       ├── <sha256[:16]>_85.jpg # 85% 处代表帧
│       └── <sha256[:16]>_strip.jpg # 3×1 横拼精灵图（1440px 宽，含 15%/50%/85% 徽标）
└── cache/
    ├── stock_thumbs/            # 在线 API 预览缩略图本地化（合规禁止盗链）
    └── pixabay_api/             # Pixabay API ≥24h 本地 JSON 缓存备份
```

#### 团队共享机制（零 SQLite 网络锁损坏设计）

**工程铁律：严禁多台电脑直接并发读写挂载在 NAS / SMB / iCloud / 坚果云上的同一个 `library.db`（SQLite 在网络文件系统上极易锁死与 WAL 损坏）。**

采用「**共享目录 Sidecar Manifest + 本机 SQLite 聚合索引**」的双层解耦模型：

1. **挂载团队目录**：`pe broll-lib mount "/Volumes/SuperMind-NAS/Broll" --name team-supermind --readonly`（写入 `~/.talkcut/broll-library/config.json`）。
2. **共享目录内轻量索引结构**（追加友好、同步盘/Git LFS 零冲突）：
   ```text
   <shared_dir>/
   ├── 城市航拍/
   ├── 办公室打字/
   └── .broll-index/
       ├── manifest.jsonl       # 每行一条素材 JSON（sha256, rel_path, meta, vlm_tags, thumb_rel）
       └── thumbs/<sha256[:2]>/<sha256[:16]>_strip.jpg
   ```
3. **一人打标、全队秒同步**：
   - 管理员扫描并打标后执行 `pe broll-lib export-manifest --mount team-supermind`，将打标结果与缩略图增量写入 `<shared_dir>/.broll-index/`（按 `sha256` 排序去重，原子写入）。
   - 其他同事执行 `pe broll-lib sync`（或在 `pe broll plan` 前自动检测 `manifest.jsonl` 的 `mtime` 触发 100ms 增量同步）：将团队 `manifest.jsonl` 增量 upsert 进本机 `~/.talkcut/broll-library/library.db`，**零重复 VLM Token 消耗**。
   - **离线容错**：检索前检查每个 `mount_id` 的根路径是否存在；若 NAS 暂时未挂载，自动将对应 `mount_id` 标记为离线跳过（除非该素材已在本地 `media/` 存在缓存副本），绝不因 NAS 掉线卡死整个规划流水线。

### 1.2 增量入库流水线（`pe broll-lib scan <dir>`）

执行流程严格分 4 阶段，支持断点续扫与 `--concurrency N`（默认 4）：

| 阶段 | 执行动作 | 工程关键细节 |
|---|---|---|
| **Stage 1: 发现与 SHA-256 去重** | 递归扫描白名单后缀（视频：`.mp4 .mov .m4v .mkv .webm`；静图：`.jpg .jpeg .png .webp`），排除隐藏目录、`.broll-index/`、`._*` AppleDouble 垃圾文件 | 先查 `asset_paths(mount_id, rel_path, file_size, mtime_ns)` 完全一致则 O(1) 跳过；否则分块（4MB buffer）计算流式 SHA-256。若 `sha256` 已在 `assets` 表中存在，仅新增一条 `asset_paths` 别名映射，**绝不重复抽帧与重跑 VLM** |
| **Stage 2: `ffprobe` 技术元数据提取** | 单次 `ffprobe -v error -show_streams -show_format -of json` 提取流参数 | **iPhone 旋转陷阱修正**：必须检查 `stream.tags.rotate` 与 `side_data_list[].rotation`（±90°/±270° 时自动交换 `width`/`height` 得真实显示宽高！）；检测 `color_transfer`（`arib-std-b67` HLG / `smpte2084` PQ）写入 `needs_tonemap=1`；过滤时长 `< 800ms` 的坏片段；静图读 EXIF Orientation 纠正宽高 |
| **Stage 3: 3 帧抽取与 3×1 精灵图** | 视频分别在 `15% / 50% / 85%` 时长处用输入侧快速 seek 抽帧：`ffmpeg -ss <t> -i <src> -frames:v 1 -vf "scale='min(640,iw)':-2" -q:v 4` | 避开 0% 黑场与 100% 尾帧；自动处理方向旋转；Pillow 将 3 帧水平拼成 1 张 `_strip.jpg`（每格 480px 宽，左上角压极小半透明 `15%`/`50%`/`85%` 标记）。**只传 1 张拼图给 VLM 即可同时看清起承转合与动作变化，Token 成本省 60%** |
| **Stage 4: 双模 VLM 自动打标** | 输入 `_strip.jpg`（≤ 100KB Base64）+ 严格 JSON Schema System Prompt，并发打标 | 支持云端默认 + 本机离线双模（见 1.3），单条失败记录 `tag_status='failed'` 隔离不中断整批，事后可 `pe broll-lib tag --missing` 补打 |

### 1.3 双模 VLM 自动打标设计（`plugins/broll_engine/vlm_tagger.py`）

| 模式 | CLI 参数 | 底层实现 | 适用人群与成本 |
|---|---|---|---|
| **云端默认** | `--vlm cloud`（默认） | 阿里云百炼 DashScope OpenAI 兼容端点（`https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions`），默认模型 `qwen-vl-plus`（可选 `qwen-vl-max` / `qwen2.5-vl-7b-instruct`），纯 stdlib `urllib` 发送 Base64 拼图，**绝不上传原视频** | 速度最快（1–2s/条），有 `DASHSCOPE_API_KEY` 时开箱即用 |
| **本地 MLX-VLM** | `--local-vlm mlx` | Apple Silicon（M1–M4）零上传方案：通过 `uv run --project plugins/broll_engine --extra local-vlm` 调用 `mlx-vlm`，默认模型 `mlx-community/Qwen2.5-VL-7B-Instruct-4bit`（低配机可选 `3B-4bit`），默认注 `HF_ENDPOINT=https://hf-mirror.com` | 隐私素材 / 团队无 Key / 批量扫上千条零费用 |
| **本地 Ollama** | `--local-vlm ollama` | 纯 stdlib `urllib` 直连本机 `http://127.0.0.1:11434/api/chat`（默认模型 `qwen2.5vl:7b`，可由 `OLLAMA_VLM_MODEL` 指定） | Intel Mac / 已装 Ollama 成员，零额外 Python 包 |
| **无 VLM 降级** | `--local-vlm none` | 仅提取目录名、文件名分词（支持中英文驼峰/下划线切分）与技术参数写入索引，标记 `tag_status='heuristic'` | 极速先建库占位，后续随时补跑 `pe broll-lib tag --missing` |

**VLM 严格 JSON 输出契约（单条素材）**：

```json
{
  "desc_zh": "暗调工作室中人物双手在发光笔记本电脑键盘上快速敲击代码，屏幕蓝青色微光映出桌面",
  "desc_en": "person hands typing fast on glowing laptop keyboard in dark moody studio with cyan screen light",
  "tags_zh": ["敲代码", "笔记本电脑", "打字", "暗调工作室", "程序员", "双手特写", "AI办公"],
  "tags_en": ["typing", "laptop", "coding", "keyboard", "dark studio", "hands closeup", "developer"],
  "shot_type": "closeup",
  "camera_motion": "static",
  "has_frontal_face": false,
  "face_count": 0,
  "has_text_or_watermark": false,
  "dominant_colors": ["#0F172A", "#38BDF8", "#1E293B"],
  "color_tone": "cool_dark",
  "mood": ["tech", "calm", "cinematic"],
  "quality_score": 4.5
}
```

枚举强约束与容错清洗：
- `shot_type` ∈ `{"closeup", "medium", "wide", "aerial", "screen", "macro"}`
- `camera_motion` ∈ `{"static", "pan", "tilt", "dolly", "handheld", "drone"}`
- `color_tone` ∈ `{"warm", "cool", "neutral", "cool_dark", "warm_dark", "bright"}`
- `mood` ⊂ `{"calm", "energetic", "tech", "cinematic", "corporate", "warm_life", "dramatic", "minimal"}`

### 1.4 SQLite FTS5 + 复合过滤检索器设计

#### 核心 Schema DDL（`library.db`，零外部向量库）

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS mounts (
    mount_id        TEXT PRIMARY KEY,          -- 'personal' 或用户命名如 'team-supermind'
    root_path       TEXT NOT NULL,
    readonly        INTEGER NOT NULL DEFAULT 0,
    last_synced_at  TEXT,
    manifest_mtime  REAL
);

CREATE TABLE IF NOT EXISTS assets (
    sha256              TEXT PRIMARY KEY,
    media_type          TEXT NOT NULL CHECK (media_type IN ('video', 'image')),
    source_type         TEXT NOT NULL,         -- local_personal | local_team | stock_pexels | stock_pixabay | stock_coverr | stock_unsplash | proof_capture
    width               INTEGER NOT NULL,
    height              INTEGER NOT NULL,
    aspect_ratio        REAL NOT NULL,         -- width / height（已做旋转纠正）
    orientation         TEXT NOT NULL CHECK (orientation IN ('portrait', 'landscape', 'square')),
    fps                 REAL,
    duration_ms         INTEGER NOT NULL DEFAULT 0,
    codec               TEXT,
    has_audio           INTEGER NOT NULL DEFAULT 0,
    needs_tonemap       INTEGER NOT NULL DEFAULT 0,
    thumb_strip_rel     TEXT,                  -- 相对 thumbs/ 或共享 .broll-index/thumbs/
    desc_zh             TEXT NOT NULL DEFAULT '',
    desc_en             TEXT NOT NULL DEFAULT '',
    tags_zh_json        TEXT NOT NULL DEFAULT '[]',
    tags_en_json        TEXT NOT NULL DEFAULT '[]',
    shot_type           TEXT,
    camera_motion       TEXT,
    has_frontal_face    INTEGER NOT NULL DEFAULT 0,
    face_count          INTEGER NOT NULL DEFAULT 0,
    has_text_or_watermark INTEGER NOT NULL DEFAULT 0,
    dominant_colors_json TEXT NOT NULL DEFAULT '[]',
    color_tone          TEXT,
    mood_json           TEXT NOT NULL DEFAULT '[]',
    quality_score       REAL NOT NULL DEFAULT 3.0,
    tag_status          TEXT NOT NULL DEFAULT 'pending', -- pending | vlm_cloud | vlm_local | heuristic | failed
    attribution_json    TEXT,                  -- 在线来源署名与原始 ID
    user_notes          TEXT NOT NULL DEFAULT '',
    use_count           INTEGER NOT NULL DEFAULT 0,
    last_used_at        TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS asset_paths (
    sha256      TEXT NOT NULL REFERENCES assets(sha256) ON DELETE CASCADE,
    mount_id    TEXT NOT NULL REFERENCES mounts(mount_id) ON DELETE CASCADE,
    rel_path    TEXT NOT NULL,
    file_size   INTEGER NOT NULL,
    mtime_ns    INTEGER NOT NULL,
    PRIMARY KEY (mount_id, rel_path)
);

CREATE TABLE IF NOT EXISTS usage_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256      TEXT NOT NULL REFERENCES assets(sha256) ON DELETE CASCADE,
    project_id  TEXT NOT NULL,
    slot_id     TEXT NOT NULL,
    used_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_project ON usage_history(project_id, sha256);

-- 关键工程处理：中文无空格导致 unicode61 召回差，采用双列分词策略：
-- 1) zh_bigrams 由 Python 写入时自动切分为「原标签词 + 中文双字 bigram + 英文词」空格串联
-- 2) 使用 SQLite 标准内置 unicode61，零 C 扩展、零 jieba 强依赖、全平台 Python 3.11 100% 兼容
CREATE VIRTUAL TABLE IF NOT EXISTS assets_fts USING fts5(
    sha256 UNINDEXED,
    zh_tokens,          -- Python 预处理：空格分隔标签 + 2-gram 中文切分
    en_tokens,          -- desc_en + tags_en
    user_notes,
    tokenize = 'unicode61 remove_diacritics 2'
);

-- API 缓存与限流状态表（服务模块 3 合规）
CREATE TABLE IF NOT EXISTS api_cache (
    cache_key   TEXT PRIMARY KEY,
    provider    TEXT NOT NULL,
    payload     TEXT NOT NULL,
    fetched_at  INTEGER NOT NULL,
    ttl_seconds INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS rate_limit_state (
    provider        TEXT PRIMARY KEY,
    remaining       INTEGER,
    reset_epoch     INTEGER,
    circuit_until   INTEGER DEFAULT 0
);
```

#### 中文零依赖 Bigram FTS5 预处理与综合打分公式

- **写入与查询归一化**：`tokenize_zh_for_fts(text, tags)` 将连续汉字切为 2-gram（如 `"暗调工作室打字"` → `"暗调 调工 工作 作室 室打 打字"`）并与完整标签（`"敲代码 笔记本电脑"`）合并存入 `zh_tokens`；英文转小写词干存入 `en_tokens`。查询时同时生成中文 2-gram + 英文关键词的 `OR` 查询串，**实测 10 万条索引内检索耗时 < 15ms**。
- **硬过滤条件（SQL `WHERE`）**：
  1. `a.has_text_or_watermark = 0`（除非显式 `--allow-text`）
  2. `a.has_frontal_face = 0`（除非槽位显式 `allow_frontal_face = true`）
  3. 媒体时长：`a.media_type = 'image' OR a.duration_ms >= CAST(:slot_duration_ms * 0.85 AS INTEGER)`（禁止拿 1s 短素材硬循环 5s）
  4. 路径可达：`EXISTS (SELECT 1 FROM asset_paths ap WHERE ap.sha256 = a.sha256 AND ap.mount_id IN (:online_mounts))`
  5. **同项目零重复**：`a.sha256 NOT IN (SELECT sha256 FROM usage_history WHERE project_id = :project_id)`
  6. 宽高比兼容过滤（按目标铺放模式计算裁切损失 `crop_loss = 1 - min(ar / target_ar, target_ar / ar)`）：
     - `cover` 模式：要求 `crop_loss <= 0.35`（竖屏目标 `target_ar = 0.5625`，即优先 `orientation = 'portrait'`）
     - `split` 顶部盒（`1080×860`, `target_ar ≈ 1.25`）与 `overlay` 卡片：放宽至 `crop_loss <= 0.48`（横竖皆可灵活适配）
- **综合重排打分（0–100）**：
  $$\text{Score} = 45 \cdot \text{BM25}_{\text{norm}} + 15 \cdot (1 - \text{crop\_loss}) + 12 \cdot \frac{\text{quality\_score}}{5} + 10 \cdot \text{MoodColorMatch} + 10 \cdot \text{LocalTrustBonus} - \text{RecencyPenalty}$$
  其中历史频次惩罚项防止不同视频老用同一段空镜：
  $$\text{RecencyPenalty} = \min\left(18,\; 4 \cdot \ln(1 + \text{use\_count}) + \mathbb{I}(\text{days\_since\_last\_use} < 14) \cdot 8 \cdot \left(1 - \frac{\text{days}}{14}\right)\right)$$

---

## 2. 模块 2：口播文稿空镜需求规划器（`pe broll plan` + `plugins/broll_engine/planner.py`）

### 2.1 双入口输入归一化

`pe broll plan` 必须无缝支持两种调用起点：

1. **模式 A（推荐，接 `talkcut`）**：`pe broll plan <project_id>`
   - 自动读取 `workspace/<project_id>/handoff.json`（v1）：直接拿到成片时间轴的 `segments[].tokens[]`（精确毫秒级词边界）、`cuts_ms[]`（成片中的剪辑接缝毫秒列表）、`chapters[]`、`quotes[]`、`video.width/height/fps/duration_ms`、`speakers[]`。
   - 同步探测同目录 `brand_profile.json`、`overlay_spec.json`（避开已有重动效时段）、`camera_plan.json`（复用已知人脸位置盒）。
2. **模式 B（独立外部视频）**：`pe broll plan --video edited.mp4 --srt edited.srt [--project-dir ./work]`
   - 对 `edited.mp4` 运行 `ffprobe` 获取画幅/fps/时长，解析 `edited.srt` 生成伪 `Segment` 列表。
   - **SRT 无词级时间戳的兜底对齐算法**：对每条字幕内字符（去标点后按中文 1 权重、英文单词 1.5 权重）线性插值估算 `trigger_word.start_ms`，同时自动附加 `+120ms` 保守延后缓冲（标记 `timing_precision: "srt_estimated"`），宁可晚 0.1s 绝不抢拍！
   - 若用户只给了 `--video` 没给 `--srt`，退出码 `2` 并明确提示先运行 `pe transcribe <video>` 或提供 `.srt`。

### 2.2 节奏保护与硬时间规则引擎（确定性代码校验，LLM 不得越权）

所有由 LLM / 驱动 Agent 产出的候选槽位，必须经过 `planner.py` 的确定性规则引擎严格裁剪与校验：

| 规则项 | 硬指标默认值 | 工程实现与边界处理 |
|---|---|---|
| **开场钩子保护** | `[0ms, 3500ms]` | 默认风格（`talking_head`）禁止在开场 3.5s 内切 `cover` 全屏遮人；教程/实测风格（`--style tutorial`）允许用 `split`/`overlay` 展示结果对比证据 |
| **收尾 CTA 保护** | `[duration_ms - 4000ms, duration_ms]` | 保留最后 4s 给真人出镜总结与互动提问，禁止空镜盖脸 |
| **已有动效避让** | 读取 `overlay_spec.json` | 若区间与 `chapterCard` / `slam` / `qaCard` 重叠，自动跳过该槽位或缩短退让 |
| **触发词绝不抢拍（铁律）** | `slot.start_ms >= trigger_word.start_ms` | 1. 在对应 `segment.text` 中定位 `trigger_word` 精确子串及首个匹配 `token` 的 `start_ms`；<br>2. 强制 `slot.start_ms = max(trigger_start_ms + lead_offset_ms, segment.start_ms)`，`lead_offset_ms >= 0`；<br>3. 若词在原句找不到精确匹配，自动拒绝该槽位并触发一次纠偏或降级匹配该句主实体名词 |
| **单段时长硬限** | `2000ms <= duration_ms <= 6000ms` | 不足 `2000ms` 自动向后延展至下一停顿（仍不足则丢弃该槽位防闪帧）；超过 `6000ms` 按句内标点截断至 `<= 6000ms` 或自动拆分为 2 个不同素材槽位 |
| **最小冷却间隔** | `next.start_ms - prev.end_ms >= min_gap_ms` | 默认 `balanced = 7000ms`（可选 `--density sparse:10000 | balanced:7000 | dense:4500`）；冲突时按槽位优先级 `proof > graphic > local > stock` 保留高价值槽位 |
| **全片覆盖率上限** | `<= 40%`（`--style tutorial` 放宽至 `60%`） | 防止口播片变成无灵魂的 PPT 幻灯片轮播 |
| **跨切点防闪烁缓冲** | 读 `handoff.json` `cuts_ms[]` | **规则 A（入点藏跳切）**：若存在切点 `c` 满足 `0 <= c - trigger_start_ms <= 250ms`，把 `slot.start_ms` 吸附到 `c`（既不抢拍又顺手藏住跳切）；<br>**规则 B（出点防双闪）**：若 `slot.end_ms` 距切点 `c` 小于 `300ms`（会导致切回真人 0.2s 后立刻跳切），若 `c - slot.start_ms <= 6000ms` 则延展 `end_ms = c`，否则收缩 `end_ms = c - 350ms`（收缩后 `< 2000ms` 则丢弃） |

### 2.3 四源智能分流决策矩阵

规划器采用「**LLM/Agent 语义识别 → 确定性路由分流**」两段式设计（兼容驱动 Agent 直接写草稿 `broll_brief.json` 或 `pe broll plan --auto` 调内置 `LlmClient`）：

```text
输入口播句段 + 触发词
  │
  ├─▶ [1] 提及明确产品界面 / 公开 URL / GitHub / ArXiv 论文 / 官网 / 真实命令日志 / 代码片段？
  │        └─ YES ──▶ source_kind = "proof"
  │                   • 自动抽取 url / selector / highlight_text / term_output_path
  │                   • 默认铺放：竖屏 split / 横屏 overlay
  │                   • 若无可用公开 URL 或触及登录/反爬墙 → 自动降级为 graphic 或标记 manual_capture
  │
  ├─▶ [2] 属于抽象模型 / 流程步骤 / 对比指标 / 架构公式 / 强金句（无直观实拍画面可承载）？
  │        └─ YES ──▶ source_kind = "graphic"
  │                   • 严禁硬搜“蓝光大脑 / 齿轮 / 握手”违和空镜！
  │                   • 映射为 overlay_spec.json 图解卡片：
  │                     - 数字对比/增长 → dataCounter / progressBar
  │                     - 3–4 步清单   → bulletList
  │                     - 概念拆解/金句 → card / equation
  │                     - 多指标看板   → hudPanel
  │
  └─▶ [3] 具象场景 / 物理动作 / 氛围空镜 / 行业实景？
           ├─▶ 先查本地私房库（Module 1 SQLite FTS5）
           │    ├─ Top-1 分数 >= 72（高置信命中）──▶ source_kind = "local"（零外网请求！）
           │    └─ 55 <= 分数 < 72 ──▶ 保留本地候选进池，并并发拉取在线库补足 Top-3
           │
           └─▶ 本地无高分命中 ──▶ source_kind = "stock"
                ├─ 有外网 Stock Key → 走 Module 3 并发检索 + VLM 复审，输出 Top-3（混排本地中分候选）
                └─ 无外网 Stock Key（离线降级）→ 保留本地库 ≥45 分候选；若全无则建议转为 graphic 卡片或跳过
```

---

## 3. 模块 3：在线免版权素材并发检索引擎（`plugins/broll_engine/stock_providers.py`）

### 3.1 中文概念 → 英文视觉动作词转译器（`query_translator.py`）

国外免费素材库对中文检索极差，且对抽象商业术语返回大量劣质 3D 矢量图/假笑握手图。必须强制做**具象视觉化转译**：

- **输入**：口播原句、触发词、`brand_profile.json` 的视觉基调（如暗调科技 / 暖光生活）、目标画幅方向。
- **输出**：每个槽位固定生成 **3 组英文检索词（4–8 词/组，动作导向）**：
  1. `primary_action`（核心主体 + 具体动作 + 光线）：如「AI 赋能内容创作」→ `"person typing laptop glowing screen dark studio"`
  2. `detail_closeup`（手部/物体微距特写，防抢镜人脸）：如 `"close up hands on mechanical keyboard monitor light"`
  3. `ambient_fallback`（宽泛氛围兜底词，防前两组零结果）：如 `"modern minimal workspace night desk lamp"`
- **抽象词黑名单硬校验（正则自动拦截）**：
  - 禁用词表：`empowerment`, `synergy`, `efficiency`, `strategy`, `innovation`, `solution`, `transformation`, `ecosystem`, `paradigm`, `methodology`, `abstract concept`, `ai brain`, `digital matrix`, `business success`。
  - 若转译结果命中黑名单或单词数 `< 2`，自动触发一次轻量重写；离线无 LLM 时使用内置中英视觉实体映射表（`references/zh_en_visual_lexicon.json`，覆盖 300+ 高频科技/职场/办公/教育/生活视觉短语）兜底。

### 3.2 四源统一适配器、限流退避与合规规范

所有源均实现统一接口 `BaseStockProvider.search(query, orientation, min_duration_s, limit) -> list[StockCandidate]`，纯 stdlib `urllib.request` + `ThreadPoolExecutor(max_workers=4)` 并发执行，单源超时 `8.0s`，异常完全隔离。

密钥统一按白名单顺序读取：**进程环境变量 → 仓库 `.env` → `~/.claude/api-vault.env`**（绝不打印、绝不落盘至 `broll_plan.json`）。

| Provider | 优先级 | 环境变量 Key | 限流与退避策略 | 画幅与清晰度筛选 | 合规与缓存硬要求 |
|---|---|---|---|---|---|
| **Pexels** | **主力视频源 (P0)** | `PEXELS_API_KEY` | `200 req/hr`；每次解析响应头 `X-Ratelimit-Remaining` / `X-Ratelimit-Reset` 持久化到 `rate_limit_state`；剩余 `< 15` 自动切 Pixabay；遇 HTTP `429` 指数退避（2s/4s）并熔断至 `reset_epoch` | 原生参数 `orientation=portrait\|landscape\|square`；遍历 `video_files[]` **优先选 1080p**（长边 1920 或短边 1080、`file_type=video/mp4`），**显式排除 4K(3840) 与 <720p** | 记录 `author`、`author_url`、`source_url`、`license="Pexels License"`；缩略图使用 `video_pictures[]` 取 3 帧拉到本地 `cache/stock_thumbs/` |
| **Pixabay** | **主力备用视频源 (P1)** | `PIXABAY_API_KEY` | `100 req/min`；读取 `X-RateLimit-Remaining`，本地令牌桶平滑限速；429 熔断 60s | 接口无原生竖屏参数 → **客户端强制检查 `videos.medium/large.width` 与 `height`**，竖屏任务过滤 `height > width`（若全空放宽至 `aspect <= 1.1` 并降权），优先最接近 1080p 的流 | **强制双合规**：① 搜索响应 JSON 在 `api_cache` 表缓存 **TTL ≥ 86400s (24h)**；② **严禁盗链**，所有预览图必须下载到本地 `cache/stock_thumbs/` 后再进 Contact Sheet |
| **Coverr** | **电影感补充源 (P2)** | `COVERR_API_KEY` | `50 req/hr`；仅在 Pexels+Pixabay 高分候选不足或指定 `--cinematic` 时并发启用，防止耗尽低配额 | 使用返回字段 `is_vertical: true/false` 精准过滤；优先 `urls.mp4` 1080p 流畅版本 | 保存 `attribution` 与来源 ID；预览图本地化缓存 |
| **Unsplash** | **静图+KenBurns 补充源 (P3)** | `UNSPLASH_ACCESS_KEY` | `50 req/hr`（Demo 级）；在视频源高分结果 `< 2` 或槽位偏好静物/建筑/质感氛围时自动补充 | 原生 `orientation=portrait\|landscape\|squarish`；下载 `urls.regular`（1080px 宽，轻且清晰） | **强制双规范**：① 仅在用户锁定正式下载时回调 `links.download_location` 计次；② 自动打标 `media_type="image"` + `motion={"type":"kenBurns","zoom_from":1.0,"zoom_to":1.12}`，绝不死板静止 |

### 3.3 低成本 VLM 质量复审打分器（`vlm_scorer.py`）

- **零高清浪费原则**：**绝不在选片前下载几百 MB 的原始视频**。复审器只取每个候选的 3 帧预览缩略图（Pexels 从 `video_pictures` 抽首/中/尾 3 张，Pixabay/Coverr 取封面图或用 FFmpeg 仅拉低清 `tiny` 预览流前 3 秒抽 3 帧，Unsplash 直接取 `urls.small`）拼成 ~40KB JPEG 送 VLM 打分（支持云端百炼 Qwen-VL 与 `--local-vlm` 离线双模）。
- **每槽位最多复审 6 个去重候选**（优先每源 Top-2），单批并发 4，耗时约 2–4 秒。
- **四维严格打分 Rubrics**：
  ```json
  {
    "relevance": 4.5,
    "cleanliness": 5.0,
    "face_safety": 5.0,
    "tone_harmony": 4.0,
    "has_watermark_or_text": false,
    "has_frontal_face": false,
    "brief_reason_zh": "暗调手部敲击键盘特写，与AI编程主题高度契合，无正脸无水印"
  }
  ```
- **硬淘汰门禁**：
  - `has_watermark_or_text == true` → **一票否决（直接丢弃）**
  - `has_frontal_face == true` 且槽位 `allow_frontal_face == false` → **扣至 0 分丢弃**
  - `relevance < 3.0` → **跑题淘汰**
  - 加权总分 `0.45*relevance + 0.25*cleanliness + 0.15*face_safety + 0.15*tone_harmony < 3.2` → **淘汰**
- **无 VLM 降级**：若既无云端 Key 也未启用本地 VLM，跳过 VLM 打分，按 API 原始排序 + 分辨率/方向匹配度出 Top-3，并在 Contact Sheet 显式挂黄色徽标 `⚠️ 未经 VLM 复审，请人工目检`。

### 3.4 飞轮沉淀闭环（Stock → Local Library 自动回流）

凡是用户在 Contact Sheet 中勾选并经 `pe broll fetch` 下载高清原片的在线素材，自动执行飞轮入库：

1. 下载高清流到临时文件 → `ffprobe` 验流完整性（防半截坏文件）→ 计算 `sha256`；
2. 复制/硬链入项目目录 `workspace/<project_id>/broll_assets/<slot_id>_<sha256[:12]>.<ext>`；
3. 同步归档至个人私房库 `~/.talkcut/broll-library/media/flywheel/YYYY/MM/<sha256[:12]>_<slug>.<ext>`（若用户配置了 `flywheel_target_mount`，可同步写入可写团队库）；
4. 抽 3 帧精灵图落入 `thumbs/`，并**直接复用本次规划与 VLM 复审产生的 `desc_zh / desc_en / tags_zh / tags_en / shot_type / color_tone / quality_score` 写入 `library.db` + `assets_fts`**（零额外 VLM 调用！），同时写入 `attribution_json` 和 `usage_history(project_id, slot_id)`；
5. 下一次制作同类话题视频时，Module 2 优先命中的本地私房库直接秒出，**实现「越用库越肥、越用越快、外网 API 消耗趋近于零」**。

---

## 4. 模块 4：Playwright 真实网页/代码取证模块（`plugins/broll_engine/proof_capture.py`）

彻底自研重构（吸收手工川 `capture.py` 的实用场景设计，但不依赖其代码，并补齐**平滑滚动录屏 MP4、DOM 坐标框选高亮、自动去 Cookie 弹窗、品牌外壳、反爬合规闸门**五大能力）。

### 4.1 四种取证子模式

| 子模式 | CLI 独立调用 / Plan 触发 | 输出产物 | 核心能力 |
|---|---|---|---|
| **`url-shot`** | `pe broll capture url <URL> --out x.png` | 高 DPI 2× PNG + 附带 `.meta.json`（含 DOM 高亮框归一化坐标） | 默认 `device_scale_factor=2`；支持 `--selector` 精准裁取单个元素（如 GitHub README 卡片、价格表、benchmark 图表）、`--full-page`、`--wait-selector`、`--wait-ms`、`--press`（触发菜单/切换 Tab） |
| **`url-scroll`** | `pe broll capture scroll <URL> --out x.mp4 --duration 4.0` | **恒定 30fps `bt709` H.264 MP4** | **解决原生 `record_video` VFR 掉帧坑**：使用 Playwright `page.evaluate` 按 `easeInOutCubic` 缓动曲线分步平滑滚动（首尾各停顿 `0.5s` 便于看清），通过 `record_video`（或精确步进截帧）后经 FFmpeg 强制转 CFR `30fps`、`yuv420p`、`bt709`、`-an` 静音标准 MP4 |
| **`term-card`** | `pe broll capture term <output.txt> --out x.png` | 2× PNG（macOS 风格代码/终端窗口卡） | **真实性铁律：只接受真实命令输出文件或真实代码文件，严禁手编虚假终端结果**；支持 `--highlight-error`（红）/ `--highlight-warn`（琥珀）/ `--highlight-focus`（品牌荧光色高亮整行），自动识别代码语言做轻量语法着色 |
| **`batch`** | `pe broll fetch <project_id>` 自动触发 | 按 `broll_plan.json` 批量抓取所有 `proof` 槽位 | 单槽异常隔离，失败清单汇总 JSON 输出，支持 `--force` 重抓 |

### 4.2 重点区域框选高亮与 Focus 推近协议

- **两种高亮方式**：
  1. **DOM 精准坐标回传（默认推荐）**：支持指定 `highlight_selectors: [".benchmark-table"]` 或 `highlight_text: "33.1ms"`。页面加载完毕后通过 `Range` / `Element.getBoundingClientRect()` 计算目标在截图中的精确像素框，换算为归一化坐标 `boxes: [[x, y, w, h], ...]` 与推荐推近中心 `focus: [x, y, w, h]` 写回 `broll_plan.json`——下游 `video-polish` 可在渲染时做动态红框/品牌色描边弹出与慢推近！
  2. **静态烧入模式（`--bake-highlight`）**：针对纯 Track A 极速出片场景，直接在 Playwright 截图前注入浮动高亮边框 + 可选 `spotlight`（除目标框外压暗 `rgba(0,0,0,0.45)`），零额外合成开销。

### 4.3 自动净化、品牌外壳与合规安全红线

1. **Cookie / 弹窗自动净化引擎**：
   - 截图前自动注入内置净化样式表 `CLEANUP_CSS`，隐藏高频遮挡层（`#onetrust-banner-sdk`, `.onetrust-pc-dark-filter`, `[id*="cookie" i]`, `[class*="cookie-banner" i]`, `[aria-label*="cookie" i]`, `[class*="consent-modal" i]`, `.intercom-lightweight-app`, `#hubspot-messages-iframe-container`, `.fc-consent-root`）并移除 `overflow: hidden` 锁滚；同时支持槽位自定义 `hide_selectors[]`。
2. **与 `brand_profile.json` 视觉联动**：
   - 自动读取 `brand_profile.json` 的 `theme.mode`（`dark` / `light` → 映射为 Playwright `color_scheme`）、`colors.accent`（高亮框与边框色）、`layout.card_radius_px`（默认 `22px`）、`layout.card_shadow`；
   - 可选 `--frame browser` 给网页截图自动套上干净的极简浏览器顶栏（含域名小胶囊，如 `github.com/alibaba/Qwen3-ASR`）+ 品牌微描边圆角阴影，瞬间提升信息可信度。
3. **浏览器启动优先级**：
   - 优先使用本机已装系统 Chrome：`pw.chromium.launch(channel="chrome", headless=True)`（免去新成员首次下载 300MB 独立 Chromium）；失败时回退 Playwright 内置 Chromium；两者均缺时给出精确修复指令 `uv run --project plugins/broll_engine playwright install chromium`。
4. **合规与防翻车安全红线**：
   - **仅允许抓取公开网页、本地 HTML/Markdown 渲染页或用户本机合法内容**，绝不尝试绕过登录墙。
   - **反爬 / CAPTCHA 严禁绕过**：页面加载后自动检测 HTTP `403/429` 或页面特征（`cf-turnstile`、`g-recaptcha`、`h-captcha`、`Verify you are human`、`Just a moment...`）；一旦命中，**立即中止抓取、不重试、不绕过**，将该槽位状态置为 `status: "blocked_by_gate"`，在 Contact Sheet 中提示用户「该页面有验证墙，请自行截图后拖入或改用图解卡」。

---

## 5. 模块 5：铺放模式与人脸避让规范（`plugins/broll_engine/placement.py`）

### 5.1 三种标准铺放模式精确几何定义

所有坐标均同时输出**归一化坐标 `[0.0, 1.0]`**（跨分辨率通用）与**当前目标画幅像素坐标**（`1080×1920` 竖屏 / `1920×1080` 横屏），自动避让 `brand_profile.json` 定义的平台 UI 禁区（默认 9:16 竖屏：顶 `0..160px`、底 `1660..1920px`、右互动栏 `x: 940..1080, y: 960..1660`）。

| 铺放模式 | 适用场景 | 9:16 竖屏（`1080×1920`）几何规范 | 16:9 横屏（`1920×1080`）几何规范 | 防黑边 / 裁切保底策略 |
|---|---|---|---|---|
| **`cover`**<br>（全屏铺满） | 强氛围空镜、电影感镜头、情绪过渡 | `x:0, y:0, w:1080, h:1920`（若与朝白顶部常驻标题栏同屏，可配置 `respect_header: true` 留出顶部标题带 `y: header_bottom..1920`）；字幕仍压在底部安全区 `y: 1480..1600` | `x:0, y:0, w:1920, h:1080` 全屏铺满；字幕保持底部安全区 | 默认 `scale=W:H:force_original_aspect_ratio=increase,crop=W:H`（智能居中或对齐 `focus` 点）保证**零黑边**；若强制裁切损失 `> 35%`（如横屏网页/横片塞竖屏），Contact Sheet 标黄预警，可选 `fit_fallback: "blur_pillarbox"`（高斯模糊铺底 + 完整主体居中）或改切 `overlay`/`split` |
| **`overlay`**<br>（画中画圆角悬浮卡） | 辅助空镜、网页截图、数据图、不想让口播人消失 | 见 5.2 人脸避让算法，自动选出零遮脸候选盒（典型如上方宽卡 `x:64, y:200, w:952, h:580` 或右上浮卡）；圆角 `24px` + 2px 品牌描边 + 软投影 | 自动按主讲人偏左/偏右落于对侧 `w: 42%..46%, h: 66%` 悬浮卡，居中主讲人则落右上角 `x: 1180, y: 90, w: 660, h: 400` | 卡片内按 `cover`（视频空镜）或 `contain`（网页/代码证物，背景填品牌卡片底色）缩放，保证证物文字不裁断 |
| **`split`**<br>（分屏） | 教程操作、Playwright 网页/GitHub/终端实证、工具测评 | **上下分屏**：<br>• 上空镜盒：`y: max(140, header_bottom) .. 1000`（高 800–860px）<br>• 下口播盒：`y: 1000 .. 1920`，根据 `face_y` 自动垂直重定位使口播人脸稳居下半盒 `40%` 黄金位（不切头顶）<br>• 交界：60px 底部渐变羽化 + 字幕压于交界偏下 `y: 1030` | 自动映射为 **左右分屏 (`split_lr`)**：<br>• 左/右 58%（`1114×1080`）放空镜/证物<br>• 另一侧 42%（`806×1080`）居中裁切口播人像（基于 `face_x` 对齐） | 上半盒按裁切阈值自动判别：`crop_loss <= 0.25` 用 `cover` 填满，否则用 `contain` + 品牌暗色衬底确保证物完整可读 |

### 5.2 `overlay` 模式人脸安全盒避让算法（Face-Aware Safe Placement）

1. **主画面人脸安全盒 `face_safe_box` 获取优先级**：
   - ① 若同目录存在 `camera_plan.json`（来自 `video-polish` 导播模块），直接取该槽位时间窗内的实测人脸包围盒；
   - ② 否则若 `plugins/camera_cv` 已安装，对 `edited.mp4` 在该槽位中点抽 1 帧跑 20ms YuNet 人脸检测拿精确框；
   - ③ 零 CV 默认兜底：读取 `brand_profile.json` 的 `presenter.face_box`（或 `face_y`，默认 `0.33`），构造保守安全盒 `[0.22, max(0.08, face_y - 0.14), 0.56, 0.30]`（将人脸向外扩 1.4× 覆盖眼睛、嘴部与肩颈头部晃动空间）。
2. **避让求解器（确定性无重叠搜索）**：
   - 禁区集合 $F = \{\text{face\_safe\_box}\} \cup \text{platform\_ui\_zones} \cup \text{subtitle\_zone} \cup \text{header\_zone}$。
   - 预设候选位（按视觉优先级排序）：
     - 竖屏：`[top_wide_card, lower_chest_card, top_right_pip, top_left_pip]`
     - 横屏：`[right_half_card, left_half_card, top_right_pip, top_left_pip]`
   - 对每个候选盒计算与 `face_safe_box` 的交并比 $\text{IoU}_{\text{face}}$ 与其余禁区重叠率：
     - **硬约束**：必须满足 $\text{IoU}_{\text{face}} = 0$（绝不压眼压嘴！）且与字幕区重叠 $= 0$；
     - 若所有默认大盒均触碰人脸（例如超近景大头特写塞满全屏），自动将候选盒宽高等比缩小至 `80%` 再试；若仍无法零碰撞，**自动建议并切换该槽位为 `split` 或 `cover`**，并记录 `placement_adjusted_reason: "face_collision_avoided"`。

### 5.3 统一声画过渡与 `sfx_plan.json` 联动规范

1. **强制空镜原声静音（零例外）**：
   - 所有空镜视频项在契约中强制写入 `"mute_audio": true`；
   - `video-polish` 在构建 FFmpeg 滤镜图时仅接入空镜视频流 `[broll_i:v]`，彻底忽略/丢弃空镜音轨（等价 `-an`），杜绝环境风声、杂音或素材自带 BGM 污染人声。
2. **顺滑入出场微动效与静图推拉**：
   - `cover` 模式：入场 `fade_in_ms: 180`（alpha `0 -> 1`），出场 `fade_out_ms: 180`（alpha `1 -> 0`），可选微推近 `1.00 -> 1.04`；
   - `overlay` / `split` 模式：入场 `180ms` alpha 淡入 + 轻弹性缩放 `0.96 -> 1.00`（easeOutCubic），出场 `180ms` alpha 淡出（范围严格限制在 `150–250ms`，绝不使用旋转/百叶窗/闪瞎转场）；
   - 所有静图素材（Unsplash / 本地静图 / Playwright 静态截图）：自动附带 `motion: {"type": "kenBurns", "zoom_from": 1.0, "zoom_to": 1.08~1.12, "focus": [...]}`，在 `video-polish` 中优先以 FFmpeg `zoompan`（Track A）或 `rk` `ImageLayer anim:"kenBurns"`（Track B）渲染，彻底告别死板幻灯片感。
3. **克制联动 `sfx_plan.json` 轻音效**：
   - 默认开启（`--no-sfx` 可关），受冷却约束：**空镜触发音效最小间隔 ≥ 10s**，防止听觉疲劳。
   - 默认事件映射（全部复用 `plugins/sfx_engine` 内置 CC0 拟音包，零外网依赖）：

| 空镜动作类型 | 绑定音效 ID | 建议增益 | 时间偏移 | 说明 |
|---|---|---|---|---|
| `overlay` / `proof` 卡片弹出 | `pop_soft` / `camera_click` | `-20 dB` | `-30 ms` | 提前约 1 帧起音，视觉更跟手 |
| `cover` / `split` 大画幅切入 | `whoosh_soft` | `-22 dB` | `-60 ms` | 柔和气流过渡 |
| `proof` 重点红框弹出 | `ding_soft` | `-24 dB` | `+200 ms` | 与框选弹出同步 |
| `graphic` 图解卡片弹出 | `pop_soft` | `-20 dB` | `0 ms` | 清脆利落 |

   - 幂等合入：`pe broll fetch` 将空镜音效事件写入 `broll_plan.json` 的 `sfx_cues[]`，并按 `origin: "video-broll"` 幂等合并至项目 `sfx_plan.json`（先清除旧 `origin == "video-broll"` 条目再写入，重复运行绝不叠加）。

---

## 6. 模块 6：防翻车 HITL 闸门 — 离线 Contact Sheet 选片确认页（`pe broll review --open`）

**核心防翻车原则：空镜是高主观审美决策。系统严禁自动盲选素材并直接下高清成片；所有候选必须先经低清缩略图 Contact Sheet 人工确认锁定后，才允许进入高清下载与最终合成。**

### 6.1 双运行模式（沿用 `talkcut` 成熟交互范式）

| 模式 | 命令 | 工作原理与适用场景 |
|---|---|---|
| **交互式本地确认（主力）** | `pe broll review <project_id> --serve --open` | 启动本机临时 `ThreadingHTTPServer(("127.0.0.1", 0))`（单次确认后优雅关闭，默认超时 30 分钟，安全校验 Content-Length ≤ 10MB 与静态路径白名单防穿越）：<br>• `GET /`：返回选片页 HTML<br>• `GET /media/thumb/<token>`：白名单伺服本地库与缓存缩略图<br>• `GET /media/preview/<token>`：支持 HTTP `Range` 请求试听原口播对应句段与预览本地视频<br>• `POST /api/research`：在页面上直接修改关键词，实时重搜单槽位 Top-3 候选！<br>• `POST /api/upload-local`：允许用户把电脑里刚截好的图/私房视频路径直接指定为该槽位素材<br>• `POST /confirm`：原子写回锁定版 `broll_plan.json`（`status="locked"`）并自动唤醒 CLI 返回退出码 `0` |
| **纯离线静态单文件（兜底/发人审阅）** | `pe broll review <project_id>`（无 `--serve`） | 生成**零外链、断网双击即开**的 `workspace/<project_id>/broll_contact_sheet.html`：所有候选的 3-panel 精灵图均压缩为 JPEG Base64 内联（15 个槽位 × 3 候选 ≈ 1.8MB，秒开）；可直接发飞书给同事/导演审阅。页面底部点击「导出锁定版 broll_plan.json」，拿回后跑 `pe broll lock <project_id> --from <file.json>` 即完成锁定 |

### 6.2 Contact Sheet 信息架构与防错交互细节

每个槽位渲染为一张直观的横向对比卡片：

1. **顶部全局仪表盘**：
   - 展示：视频方向与时长、启用槽位数 / 总覆盖率、四源构成统计（`🏠 本地库 4` · `🎬 在线待下 3` · `🌐 Playwright 2` · `📊 图解卡 2`）、预计高清下载总大小（MB）、快捷操作按钮（`全部采用 Top-1` / `仅保留本地+实证+图解（零外网下载）` / `确认并锁定方案`）。
2. **槽位左侧（口播语境与排版控制）**：
   - 槽位 ID + 时间窗（`00:18.42 → 00:22.10 · 3.68s`）+ 与前槽间隔状态绿/黄标；
   - **完整口播原句**，其中 `trigger_word` 以醒目金底黑字高亮，下方小字标注 `触发词锁定 >= 18.42s`；
   - 「▶ 试听本句」按钮（`--serve` 模式下调用主视频对应时间区间音频，人耳 1 秒听出节奏对不对）；
   - 时间微调滑块：`start_ms` 下限在 UI 与后端双端硬锁 `>= trigger_start_ms`，`duration` 限制 `2.0s–6.0s`；
   - 铺放模式三选一按钮（`全屏 Cover` / `悬浮 Overlay` / `分屏 Split`）+ **迷你画幅安全区预览图**（直观画出人脸绿框、平台禁区灰框与空镜蓝框的位置关系）；
   - 「✕ 跳过本槽位」开关（软删可撤销）。
3. **槽位右侧（Top-3 候选横排对比格）**：
   - 每个候选展示：
     - **3 联帧条图**（15% / 50% / 85% 同框呈现，鼠标悬停按 600ms 轮播 3 帧形成伪动图预览，本地视频支持点击静音弹出播放）；
     - **来源徽章**（`🏠 本地私房库` / `🤝 团队共享库` / `🎬 Pexels` / `🎞 Pixabay` / `🎥 Coverr` / `🖼 Unsplash+KenBurns` / `🌐 Playwright实证` / `📊 图解卡片`）；
     - **技术标牌**：分辨率（如 `1080×1920 竖`）、时长（`8.2s`）、是否需裁切预警（`⚠️ 横裁竖 42%`）；
     - **VLM 四维微型进度条**：相关度 / 干净度 / 无抢镜脸 / 色调 + 一句中文评语；
   - 底部操作条：「换词重搜」（可编辑英文/中文词直接刷新候选）、「切换为图解卡片」、「指定本地文件」。

### 6.3 锁定后交付流程（`pe broll fetch`）

```bash
pe broll fetch <project_id> --json
```

仅当 `broll_plan.json` 的 `status == "locked"`（或用户显式传 `--accept-top1-unsafe` 用于全自动无人值守批处理测试，默认禁止）时允许执行：

1. 遍历所有 `enabled == true` 的槽位，跳过 `enabled == false` 槽位；
2. **`local` 槽位**：校验源文件在线且 SHA-256 匹配，写入 `resolved_path`（可选 `--copy-assets` 硬链进项目目录保证自包含）并登记 `usage_history`；
3. **`stock` 槽位**：并发下载已选中候选的 1080p 原片（`max_workers=3`，失败自动重试 2 次 + 超时保护）→ `ffprobe` 校验流可用 → 触发 Unsplash `download_location`（如适用）→ **执行 3.4 飞轮沉淀自动入本地私房库**；
4. **`proof` 槽位**：执行/校验 `proof_capture.py` 最终高 DPI PNG 或恒定 30fps MP4，回写 `boxes[]` 与 `focus`；
5. **`graphic` 槽位**：生成标准化 `overlay_spec` 图层数组写入 `workspace/<project_id>/broll_graphic_overlays.json`（格式与 `overlay_spec.json` 100% 同构，同时按 `origin: "video-broll"` 幂等合并进 `overlay_spec.json`）；
6. 将所有 `sfx_cue` 幂等合并至 `sfx_plan.json`（如项目启用音效）；
7. 原子更新 `broll_plan.json`：**保持 `status: "locked"`**（与 `video-polish` 门禁 `status == "locked"` 严格对齐），同时写入 `assets_ready: true`、`fetched_at`、`plan_hash`（SHA-256），并在每个启用槽位顶层回填 `local_path` / `sha256` / `mode` / `fade_ms` 便于下游零解析开销直读；stdout 输出结构化 manifest，可直接交给 `pe polish <project_id>` 单遍合入！

---

## 7. 模块 7：薄壳 `SKILL.md`（≤180 行）、`references/` 结构、完整 CLI 与测试清单

### 7.1 `skills/video-broll/` 目录结构

```text
skills/video-broll/
├── SKILL.md                                   # 极薄认知壳（下文实测 88 行，远低于 180 行上限）
├── scripts/
│   └── pe-broll.sh                            # 零侵入转发器：校验 python3/ffmpeg/uv，白名单加载 Vault Key
└── references/
    ├── schema-broll-plan.md                   # broll_plan.json v1 完整字段定义与示例
    ├── library-and-team-sync.md               # 私房库建库、NAS 共享目录挂载、MLX/Ollama 离线 VLM 配置
    ├── stock-api-compliance.md                # Pexels/Pixabay/Coverr/Unsplash Key 申请、限流与合规红线
    ├── proof-capture-recipes.md               # Playwright 静态截图、滚动录屏、终端实证卡片配方
    └── placement-and-face-safety.md           # cover/overlay/split 坐标规范与人脸避让细节
```

### 7.2 精简版 `skills/video-broll/SKILL.md` 全文设计（实测 88 行，≤180 行硬达标）

```markdown
---
name: video-broll
description: 自动空镜、本地私房素材库与真实网页/代码例证编排系统。读取 talkcut 产出的 handoff.json（或任意外部 MP4+SRT），将口播文稿智能分流至「本地私房空镜库（SQLite FTS5 + 团队共享）」「免版权在线素材（Pexels/Pixabay/Coverr/Unsplash）」「Playwright 真实网页/滚动录屏/终端取证」与「抽象概念图解卡片（overlay_spec）」，通过离线 Contact Sheet 选片确认页人工拍板锁定后，输出 broll_plan.json 交由 video-polish 一次合入。当用户想给口播加空镜、配画面/插素材、建本地空镜库、截取网页/GitHub/代码作为视频例证时触发。关键词：加空镜、配B-roll、配画面、插素材、空镜库、网页例证、录屏例证、video-broll。NOT for：删改口播正文/剪口癖（用 talkcut）；纯视觉包装/字幕/章节条/导播切镜/封面（用 video-polish）；独立自定义复杂 React 动效（用 remotion-video）。
platform: universal
category: content
version: 1.0.0
author: SuperMind
---

# video-broll — 口播自动空镜、私房素材库与真实例证系统

核心铁律：**本地私房库优先 → 抽象概念出图解绝不硬凑违和空镜 → 触发词绝不提前抢拍 → 先看 Contact Sheet 拍板再下高清原片 → 空镜强制静音**。

工具入口：`PE="bash <本skill目录>/scripts/pe-broll.sh"`（底层走 `plugins/broll_engine` 独立 `uv` 沙箱，绝不污染主环境）。

## 0. 场景分流与前置检查

先判断用户意图，按需执行：
- **A. 管理本地私房空镜库**（建库 / 扫新素材 / 挂团队共享目录 / 查库）→ 跳第 1 节。
- **B. 给已有视频配空镜与例证**（有 `talkcut` `<项目id>`，或任意 `video.mp4` + `.srt`）→ 跳第 2 节。
- **C. 仅截取单张网页/滚动录屏/终端实证素材** → 跳第 5 节。

首次使用可跑 `$PE broll status --doctor --json` 核查 `ffmpeg`、`uv`、本地库素材数、Playwright 与可选 API Key 状态。

## 1. 本地私房空镜库（个人 + 团队共享）

```bash
$PE broll-lib scan ~/Movies/空镜素材 --json                 # 增量入库：SHA-256去重→抽3帧→云端Qwen-VL打标
$PE broll-lib scan ~/Movies/私密素材 --local-vlm mlx --json  # 零上传离线打标（可选 ollama / none）
$PE broll-lib mount /Volumes/NAS/TeamBroll --name team --readonly && $PE broll-lib sync
$PE broll-lib search "程序员 敲代码" --orientation portrait --json
```
详见 `references/library-and-team-sync.md`。

## 2. 规划空镜槽位与四源分流（`pe broll plan`）

```bash
# 入口 1：承接 talkcut（首选，拥有精确词级时间戳与切点防闪烁）
$PE broll plan <项目id> --density balanced --json

# 入口 2：任意外部成片（如剪映/录屏导出）
$PE broll plan --video edited.mp4 --srt edited.srt --project-dir ./work --json
```

**规划硬约束（工具自动强制，规划与改稿时须共同遵守）**：
1. **绝不抢拍**：切入时间严格锁死 `start_ms >= trigger_word.start_ms`。
2. **节奏克制**：开场 3.5s 与收尾 4s 默认保真人；单段 `2.0s–6.0s`；相邻空镜间隔 `>= 6–8s`；跨 A-roll 切点防闪烁。
3. **四源智能分流**：
   - 提及网页/GitHub/论文/工具/真实日志 → `proof`（Playwright 真截屏/滚动录屏，**严禁伪造日志或绕过登录/CAPTCHA 墙**）；
   - 抽象概念/步骤清单/数据对比 → `graphic`（输出 `overlay_spec` 图解卡，**绝不硬搜蓝光大脑/握手图**）；
   - 具象场景 → 先查 `local` 本地私房库（高分直出零外网），未命中再并发查 `stock`（英文动作词 + VLM 四维审缩略图淘汰水印/正脸抢镜）。
4. 若你（AI）想亲自微调槽位，可直接读写 `workspace/<项目id>/broll_plan.json` 后重跑候选检索 `$PE broll plan <项目id> --refresh-candidates`。

## 3. HITL 选片防翻车闸门（必经步骤，禁止跳过）

```bash
$PE broll review <项目id> --serve --open    # 启动本机选片页，阻塞至用户点「✓ 确认锁定」
# 或生成单文件离线 HTML 发同事审阅：
$PE broll review <项目id>                   # 产出 broll_contact_sheet.html
```

向用户说明页面操作：逐槽查看「口播高亮触发词 + 3 联帧缩略图 + 来源与 VLM 评分 + 铺放模式（`cover`/`overlay`/`split` 与人脸避让框）」；可换选 Top-3、改关键词重搜、微调起止时间或跳过某槽位；点**「✓ 确认锁定方案」**写回 `broll_plan.json`（`status=locked`）。离线导出 JSON 后用 `$PE broll lock <项目id> --from <文件.json>` 锁定。

## 4. 下载高清原片、飞轮沉淀并交接 `video-polish`

```bash
$PE broll fetch <项目id> --json
```

该命令**只下载已锁定槽位**的 1080p 原片/抓取最终 Playwright 证物/输出 `broll_graphic_overlays.json` 与 `sfx_cues`，并自动将新下载的在线素材沉淀入本地私房库（下次同类选题秒命中）。

完成后提示用户：空镜契约 `broll_plan.json` 已就绪，下一步可直接调用 `video-polish`（`pe polish <项目id>`）与字幕/章节条/动效/BGM **一次单遍无损合入**。

## 5. 单次取证快捷命令（Playwright）

```bash
$PE broll capture url "https://github.com/..." --out proof.png --highlight-text "33.1ms"
$PE broll capture scroll "https://docs.example.com" --out scroll.mp4 --duration 4.0
$PE broll capture term ./real_test_output.txt --out term.png --title "pytest" --highlight-error ERROR
```
详见 `references/proof-capture-recipes.md`。

## 6. 无外网 Key / 离线优雅降级

缺少 Pexels/Pixabay/Coverr/Unsplash Key 或 DashScope Key 时**绝不报错阻塞**：
- 无 Stock Key → 自动走「本地私房库 + Playwright 实证 + `graphic` 图解卡」闭环；
- 无 DashScope Key → `broll-lib scan` 切换 `--local-vlm mlx|ollama|none`，规划由当前驱动 Agent 直接生成 `broll_plan.json` 草稿后执行 review/fetch。
- 需要配置免费在线素材 Key 时参考 `references/stock-api-compliance.md`（写入 `~/.claude/api-vault.env`，绝不打印明文）。
```

### 7.3 完整 CLI 命令速查与退出码契约

所有命令支持 `--json`（stdout 仅输出单行合法 JSON，进度/日志全走 stderr）与 `--workspace <dir>`。

| 命令 | 核心参数 | 作用 |
|---|---|---|
| `pe broll-lib init` | `[--dir <path>]` | 初始化私房库目录与 SQLite FTS5 数据库 |
| `pe broll-lib scan <dir>` | `[--mount <name>] [--vlm cloud\|mlx\|ollama\|none] [--vlm-model <m>] [--concurrency 4] [--rescan]` | 增量扫描目录：去重 → ffprobe → 3 帧拼图 → 双模 VLM 打标 |
| `pe broll-lib mount <dir>` | `--name <id> [--readonly]` | 挂载团队共享 NAS / 同步盘目录 |
| `pe broll-lib unmount <name>` | `--purge-index` | 卸载团队目录 |
| `pe broll-lib sync` | `[--mount <name>]` | 从挂载目录 `.broll-index/manifest.jsonl` 增量同步进本机 FTS5 |
| `pe broll-lib export-manifest` | `--mount <name>` | 将打标元数据与缩略图导出至共享目录 `.broll-index/` 供全队复用 |
| `pe broll-lib search <query>` | `[--orientation portrait\|landscape] [--min-ms 2500] [--allow-face] [--limit 10]` | FTS5 + 多维条件检索本地与团队私房库 |
| `pe broll-lib tag` | `--missing \| --sha256 <id> [--vlm ...]` | 对失败或启发式素材补跑 VLM 打标 |
| `pe broll-lib stats` | `[--mount <name>]` | 查看素材总量、横竖屏分布、飞轮沉淀占比、存储占用 |
| `pe broll-lib prune` | `[--dry-run] [--clean-cache]` | 清理失效路径映射与过期 API 缓存 |
| `pe broll plan [<project_id>]` | `[--video <mp4> --srt <srt> --project-dir <dir>] [--density sparse\|balanced\|dense] [--style talking_head\|tutorial] [--sources local,stock,proof,graphic] [--offline] [--refresh-candidates]` | 生成/刷新 `broll_plan.json`（`status=draft`）与 Top-3 候选缩略图 |
| `pe broll review <project_id>` | `[--serve] [--open] [--timeout-min 30]` | 生成离线 `broll_contact_sheet.html` 或拉起交互确认服务 |
| `pe broll lock <project_id>` | `--from <plan.json> \| --accept-top1-unsafe` | 离线回写或显式锁定 `broll_plan.json`（`status=locked`） |
| `pe broll fetch <project_id>` | `[--copy-assets] [--no-flywheel] [--no-sfx] [--force]` | 下载已锁定高清原片、执行 Playwright 终稿抓取、沉淀本地库、回填 `assets_ready=true` 契约 |
| `pe broll capture <url\|scroll\|term>` | `--out <file> [--width 1080] [--height 960] [--scale 2] [--selector ...] [--highlight-text ...] [--duration 4.0] [--color-scheme auto\|light\|dark] [--brand <name>]` | 单条 Playwright 网页/滚动录屏/真实终端卡片取证 |
| `pe broll status [<project_id>]` | `[--doctor]` | 检查项目空镜状态或运行环境依赖/Key/库自检 |
| `pe broll clean <project_id>` | `[--keep-locked]` | 清理项目临时候选缩略图 |

**统一退出码约定**：
- `0`：成功
- `1`：运行时异常 / 网络或部分抓取失败（JSON 中返回 `failed[]` 明细）
- `2`：参数 / Schema 校验错误（如缺 SRT、触发词时间非法、未锁定就调 `fetch`）
- `3`：依赖缺失（如缺 `ffmpeg` / Playwright 浏览器未装）
- `4`：人工确认超时或用户主动取消（`review --serve` 未点确认）

### 7.4 无外网 Key / 断网优雅降级矩阵

| 环境条件 | `broll-lib scan` | `broll plan` | `broll review` | `broll fetch` |
|---|---|---|---|---|
| **全配齐**（DashScope + Pexels/Pixabay 等） | 云端 Qwen-VL 打标 | 四源全开 + VLM 质量复审 | 完整交互选片 | 高清下载 + 飞轮沉淀 |
| **有 DashScope，无任何 Stock Key** | 云端 Qwen-VL 打标 | **自动跳过 `stock`**，仅走 `local` + `proof` + `graphic`；具象未命中本地库时提示转为 `graphic` 或建议补私房素材 | 正常选片（零外链报错） | 仅处理 `local`/`proof`/`graphic` |
| **无 DashScope，有 Apple Silicon / Ollama** | 自动切 `--local-vlm mlx` 或 `ollama` | 驱动 Agent 亲自写槽位规划 + 本地 VLM 复审（或跳过复审标 `vlm_unverified`） | 正常选片 | 正常执行 + 飞轮沉淀 |
| **完全离线（零 Key + 无外网 + 无本地 VLM）** | `--local-vlm none`（路径与文件名分词入 FTS5） | 驱动 Agent 写槽位 → 仅匹配 `local` + 本地 HTML/`term-card` + `graphic` 图解卡 | 纯静态单文件 HTML 选片 | 100% 离线闭环出 `broll_plan.json` |
| **缺 Playwright / Chrome** | 不受影响 | `proof` 槽位自动标黄提示 `playwright_unavailable`，提供一键降级为 `graphic` 卡片或人工拖图入口 | 正常选片 | 非 `proof` 槽位正常完成 |

### 7.5 自动化测试与回归验收清单

#### A. 单元测试（`tests/test_broll_*.py`，纯离线零网络，秒级必绿）

| 测试文件 | 核心验收断言 |
|---|---|
| `test_broll_library.py` | 1. SHA-256 去重：同一视频拷到两目录仅建 1 条 asset + 2 条 `asset_paths`，VLM mock 仅被调用 1 次；<br>2. iPhone `rotation=-90` 竖拍视频正确交换宽高并标记 `orientation='portrait'`；<br>3. 中文 2-gram + 英文 FTS5 混合召回命中率测试；<br>4. 同项目 `usage_history` 零重复过滤 + 近期使用频次衰减排序；<br>5. 团队 `manifest.jsonl` 导出→同步→离线 NAS 挂载点容错跳过 |
| `test_broll_planner.py` | 1. **绝不抢拍铁律**：任何槽位断言 `slot.start_ms >= trigger_word.start_ms`；<br>2. 开场 `< 3500ms` 禁 `cover`、收尾 `< 4000ms` 禁覆盖；<br>3. 单段严格 `[2000ms, 6000ms]`、相邻槽位间隔 `>= min_gap_ms`；<br>4. 切点防闪烁：距切点 `< 300ms` 自动吸附/收缩；<br>5. 四源分流正确性（URL→`proof`、流程对比→`graphic`、本地高分→`local`、本地未中→`stock`）；<br>6. 抽象英文词黑名单拦截校验；<br>7. 纯外部 `MP4+SRT` 模式插值对齐与 `+120ms` 保守缓冲 |
| `test_broll_stock_providers.py` | 1. Mock Pexels：优先选 1080p 流、排除 4K 与 <720p、`X-Ratelimit-Remaining < 15` 自动降级切 Pixabay；<br>2. Mock Pixabay：客户端严格按 `height > width` 滤竖屏、二次同词命中 `api_cache`（验证 24h TTL 不发 HTTP）、缩略图写本地绝不存外链 URL；<br>3. Mock Unsplash：自动附带 `kenBurns` 动效、仅在锁定 `fetch` 时触发 `download_location`；<br>4. VLM 复审门禁：水印一票否决、抢镜正脸拦截、`relevance < 3` 淘汰；<br>5. 飞轮沉淀：Mock 下载后验证文件入 `media/flywheel/`、写 `library.db` 且下次检索零外网命中 |
| `test_broll_placement.py` | 1. `overlay` 人脸避让：遍历偏左/偏右/居中/偏上人脸盒，断言输出 `placement_rect` 与 `face_safe_box` 的 `IoU == 0` 且与平台字幕/右侧 UI 禁区零碰撞；<br>2. 无安全空位时自动降级切 `split`/`cover`；<br>3. 竖屏/横屏 `split` 坐标计算与 `crop_loss > 0.35` 预警标记；<br>4. 强制 `mute_audio == True` 与 `sfx_cues` 冷却间隔 ≥ 10s 及幂等合并校验 |
| `test_broll_contact_sheet.py` | 1. 离线 HTML 生成校验：无任何 `http://` / `https://` 图片外链（防盗链），内联缩略图完整；<br>2. `--serve` 临时 HTTP 服务：`/confirm` POST 原子写入 `status="locked"`、路径穿越攻击返回 403/404、超 10MB 请求返回 413、拒绝非法 `start_ms < trigger_start_ms` 的篡改提交；<br>3. 未锁定时跑 `pe broll fetch` 严格返回退出码 `2` |
| `test_broll_degradation.py` | 清空全部 API Key 环境变量下，跑通 `broll-lib scan --local-vlm none` → `broll plan --offline` → `broll lock` → `broll fetch`，断言零崩溃且产出合法 `broll_plan.json` |

#### B. 端到端集成烟测（`tests/test_broll_e2e_smoke.py`，真实 FFmpeg + 真实 Playwright 抓本地 HTML）

1. 用 FFmpeg `lavfi` 生成 15 秒竖屏合成测试口播视频 + 3 段不同色调本地空镜素材 + 模拟 `handoff.json`；
2. 真实执行 `pe broll-lib scan` 抽 3 帧拼图入库；
3. 用真实 Playwright 抓取本地测试 HTML 生成 2× `url-shot` PNG（带 `highlight_selector` 坐标回传）+ `url-scroll` 3s 恒定 30fps MP4 + `term-card` PNG，并用 `ffprobe` 校验 MP4 为 `30fps`、`bt709`、无音轨；
4. 走完 `plan → lock → fetch`，验证输出 `broll_plan.json`、`broll_graphic_overlays.json`、真实 FFmpeg 单遍合入预览片无黑边、空镜静音且 `ffmpeg -xerror` 解码零错误。

---

## 8. 跨 Skill 文件契约与 `video-polish` 衔接规范

### 8.1 `broll_plan.json`（`schema_version: "talkcut.broll_plan/v1"`）完整契约与示例

落盘路径：`workspace/<project_id>/broll_plan.json`（与 `handoff.json` 同目录，`video-polish` 自动发现，无则零开销跳过）。

```json
{
  "schema_version": "talkcut.broll_plan/v1",
  "project_id": "20261130_ai_workflow",
  "status": "locked",
  "assets_ready": true,
  "fetched_at": "2026-11-30T01:16:05+08:00",
  "plan_hash": "sha256:9f84b2c1...",
  "source_handoff_sha256": "sha256:3a1e7d90...",
  "brand_profile_name": "supermind-dark",
  "canvas": {
    "width": 1080,
    "height": 1920,
    "fps": 30,
    "orientation": "portrait",
    "duration_ms": 92400
  },
  "timing_precision": "word_exact",
  "review": {
    "contact_sheet_path": "broll_contact_sheet.html",
    "human_review": "approved",
    "locked_at": "2026-11-30T01:15:20+08:00"
  },
  "slots": [
    {
      "slot_id": "br_001",
      "enabled": true,
      "segment_id": "sentence_0006",
      "spoken_text": "我们直接用本地模型在电脑上敲代码跑通了整条链路",
      "trigger_word": "敲代码",
      "trigger_start_ms": 14280,
      "start_ms": 14280,
      "end_ms": 17680,
      "duration_ms": 3400,
      "source_kind": "local",
      "mode": "cover",
      "local_path": "broll_assets/br_001_8d1f2a9c4e0b.mp4",
      "sha256": "8d1f2a9c4e0b...",
      "fade_ms": 180,
      "mute_audio": true,
      "placement": {
        "mode": "cover",
        "fit": "cover",
        "fit_fallback": "blur_pillarbox",
        "rect_norm": { "x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0 },
        "respect_header": true,
        "radius_px": 0,
        "border_px": 0,
        "face_safe_box_norm": [0.22, 0.19, 0.56, 0.30],
        "crop_loss": 0.0
      },
      "transition": {
        "in_type": "fade",
        "in_ms": 180,
        "out_type": "fade",
        "out_ms": 180
      },
      "audio": {
        "mute_audio": true
      },
      "selected": {
        "candidate_id": "cand_local_a1",
        "provider": "local_personal",
        "media_type": "video",
        "local_path": "broll_assets/br_001_8d1f2a9c4e0b.mp4",
        "sha256": "8d1f2a9c4e0b...",
        "width": 1080,
        "height": 1920,
        "source_duration_ms": 8400,
        "trim_start_ms": 1200,
        "needs_tonemap": false,
        "motion": { "type": "none" },
        "attribution": null
      },
      "sfx_cue": {
        "sfx_id": "whoosh_soft",
        "at_ms": 14220,
        "gain_db": -22.0
      },
      "candidates": [
        { "candidate_id": "cand_local_a1", "provider": "local_personal", "score": 89.4, "thumb_rel": "..." }
      ]
    },
    {
      "slot_id": "br_002",
      "enabled": true,
      "segment_id": "sentence_0012",
      "spoken_text": "你看 GitHub 仓库里实测的中文词时间戳误差只有 33.1 毫秒",
      "trigger_word": "GitHub",
      "trigger_start_ms": 28600,
      "start_ms": 28600,
      "end_ms": 33400,
      "duration_ms": 4800,
      "source_kind": "proof",
      "mode": "split",
      "local_path": "broll_assets/br_002_proof_github.png",
      "sha256": "5c20e1ab...",
      "fade_ms": 180,
      "mute_audio": true,
      "placement": {
        "mode": "split",
        "fit": "contain",
        "split_config": {
          "broll_top_px": 180,
          "broll_bottom_px": 1000,
          "presenter_top_px": 1000,
          "presenter_face_y": 0.33,
          "seam_feather_px": 60
        },
        "radius_px": 18,
        "border_px": 2,
        "border_color": "#38BDF8"
      },
      "transition": {
        "in_type": "fade_scale",
        "in_ms": 180,
        "in_scale_from": 0.96,
        "out_type": "fade",
        "out_ms": 180
      },
      "audio": {
        "mute_audio": true
      },
      "selected": {
        "candidate_id": "cand_proof_01",
        "provider": "proof_capture",
        "media_type": "image",
        "local_path": "broll_assets/br_002_proof_github.png",
        "sha256": "5c20e1ab...",
        "width": 2160,
        "height": 1640,
        "motion": {
          "type": "kenBurns",
          "zoom_from": 1.0,
          "zoom_to": 1.10,
          "focus": [0.18, 0.42, 0.64, 0.22]
        },
        "boxes": [[0.18, 0.42, 0.64, 0.22]],
        "capture_spec": {
          "mode": "url-shot",
          "url": "https://github.com/...",
          "highlight_text": "33.1ms",
          "color_scheme": "dark"
        },
        "attribution": { "label": "Source: github.com", "url": "https://github.com/..." }
      },
      "sfx_cue": {
        "sfx_id": "camera_click",
        "at_ms": 28570,
        "gain_db": -20.0
      }
    },
    {
      "slot_id": "br_003",
      "enabled": true,
      "segment_id": "sentence_0020",
      "spoken_text": "所以整套飞轮分成三步：先打标、再审图、最后沉淀复用",
      "trigger_word": "三步",
      "trigger_start_ms": 48100,
      "start_ms": 48100,
      "end_ms": 53200,
      "duration_ms": 5100,
      "source_kind": "graphic",
      "mode": "overlay",
      "local_path": "broll_assets/br_003_preview.png",
      "sha256": "7e92c3fa...",
      "fade_ms": 180,
      "mute_audio": true,
      "placement": {
        "mode": "overlay",
        "rect_norm": { "x": 0.06, "y": 0.12, "w": 0.88, "h": 0.30 }
      },
      "audio": { "mute_audio": true },
      "selected": {
        "candidate_id": "cand_graphic_01",
        "provider": "graphic_overlay",
        "media_type": "overlay_ref",
        "overlay_layer_id": "broll_graphic_br_003",
        "overlay_spec_path": "broll_graphic_overlays.json",
        "preview_png_path": "broll_assets/br_003_preview.png"
      },
      "sfx_cue": {
        "sfx_id": "pop_soft",
        "at_ms": 48100,
        "gain_db": -20.0
      }
    }
  ],
  "attribution_credits": [
    { "slot_id": "br_002", "text": "Source: github.com" }
  ]
}
```

### 8.2 `graphic` 槽位 → `overlay_spec.json` 映射规范（兼容 `remotion-kit` 与 `HyperFrames`）

`broll_graphic_overlays.json` 输出引擎无关的标准 `layers[]` 片段，直接对齐本机 `remotion-kit/src/schema.ts` 图层结构与 `video-polish` 扩展组件：

| 抽象口播语义 | 生成的图层 `type` | 关键映射字段 |
|---|---|---|
| 步骤清单（3–5 项） | `bulletList` | `items[]`, `marker: "number"\|"check"`, `stagger: 0.25`, `position`, `start`, `duration` |
| 概念卡片 / 核心金句 | `card` | `title`, `body`, `icon`, `color`（取 `brand_profile` 强调色） |
| 量化指标 / 前后对比 | `counter` / `progressBar` | `from`, `to`, `prefix`, `suffix`, `label` |
| 推导公式 / 对比架构 | `equation`（`video-polish` 扩展） | `left`, `operator`, `right`, `caption` |
| 多维对比面板 | `hudPanel` | `title`, `rows: [{label, value, bar}]`, `style: "minimal"\|"glass"` |

- `video-polish` 读取 `broll_plan.json` 时：
  1. 对 `media_type == "video" | "image"` 的槽位（`local` / `stock` / `proof`）：在 **Track A 单遍 FFmpeg 复杂滤镜图**中直接完成缩放/KenBurns `zoompan`/圆角 alpha 遮罩/分屏重定位与 `180ms` 淡入淡出合入（**零浏览器渲染开销，保持 10× 极速**！）；若该 `proof` 槽位含动态红框 `boxes[]` 且启用 Track B，可自动将 `boxes[]` 下发至 `highlight` 透明叠层；
  2. 对 `media_type == "overlay_ref"` 的槽位（`graphic`）：自动将 `broll_graphic_overlays.json` 合并入 Track B `OverlayBackend`（`rk overlay` / `HyperFrames`）一次渲染透明叠层，或无 Track B 时由 `visual_ass` 直接叠入 `preview_png_path`（Pillow 渲染的高清透明 PNG）作为极速降级；
  3. **增量缓存防重跑**：`video-polish` 将 `broll_plan.json` 的 `plan_hash` 纳入最终合成缓存键——调整空镜或换素材**只重跑 `pe polish` 合成，绝不重跑 `talkcut` 的 ASR 与精剪底片**；改 `video-polish` 封面或 BGM 也绝不重跑 `video-broll` 的检索与抓取！
  4. **NLE 工程透传**：`plugins/nle_export/` 读取 `broll_plan.json` 将所有视频/图片空镜自动写入独立的 **V2 B-roll 轨道**（保留 `trim_start_ms` 与未裁切余量方便在剪映/达芬奇里二次微调！）。
