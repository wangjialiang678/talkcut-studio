# 04 · `video-polish` 总控编排、三档构图导播、离线看板与 NLE 导出详细设计

> **文档定位**：核心 Skill 2 `video-polish` 的总控编排层、三档横转竖构图与双人/多人自动切特写导播系统、Gate 2/Gate 3 文案锁版与离线 HTML 批次看板、内化自研 NLE 工程导出及薄壳 Skill 拆分的完整工程设计。
> **架构约束**：100% 自研、**零外部 Skill 依赖**；Layer 1（`src/cutpoint_lab/`）严禁引入 `cv2` / `torch` / `PIL` / `opentimelineio` / `pyJianYingDraft`，重依赖全部通过 `plugins/` + `uv run --project` 进程级隔离；版本化文件契约总线单向驱动，改下游视觉/切镜/音效/封面绝不重跑上游 ASR 与精剪。
> **上游与同级对齐**：契约 Schema 基准见 `01-contracts-and-platform.md`；上游 `talkcut` 产出见 `02-skill-talkcut.md`；Track A/B 视觉渲染、自研音效与封面详见 `03-polish-motion-sfx-cover.md`；空镜契约见 `05-skill-video-broll.md`。

---

## 一、`video-polish` 总控编排与单遍合成管线（`pe polish`）

### 1.1 双入口兼容与输入归一化（`PolishInputContext`）

`pe polish` 既服务于 `talkcut` 下游，也能完全独立地包装任意外部成片（剪映导出、录屏、同事发来的 MP4）。入口层通过 `src/cutpoint_lab/polish/context.py` 将两种输入归一化为只读的 `PolishInputContext`：

| 入口模式 | 识别条件 | 读取的真相源 | 缺失能力时的处理策略 |
|---|---|---|---|
| **模式 1：`handoff` 模式**（主路径） | 传入目录含 `handoff.json` 或直接传入 `handoff.json` 路径 | `handoff.json` (v1) + `edited.mp4` + `edited.srt` + 可选词级时间线 / `chapters[]` / `quotes[]` / `speakers[]` / `cuts[]` / `source_spans[]` | 直接使用完整上下文；校验 `edited.mp4` 与 `edited.srt` 的 SHA-256 指纹，若外部篡改则报错阻断或提示 `--rehash` |
| **模式 2：外部 `mp4` 独立模式** | 传入任意 `.mp4/.mov` 文件（无 `handoff.json`） | `ffprobe` 实时探测宽高、帧率、时长、色彩空间、音频流 + 可选 `--srt <path>` | ① **有 `--srt`**：经严格校验（沿用防重叠、防越界、禁裸 `{}\\` ASS 控制符规则）生成内存态 `synthetic handoff`；<br>② **无 `--srt` 且未传 `--visual-only`**：在交互态询问或通过 `--auto-transcribe` 自动调 `pe transcribe --asr-mode auto` 补齐词级字幕（复用本地/云端双模 ASR）；<br>③ **`--visual-only`**：跳过字幕与动态章节条，仅执行构图、底图标题、BGM、封面与导出 |

```python
@dataclass(frozen=True)
class PolishInputContext:
    mode: Literal["handoff", "external_mp4"]
    project_dir: Path
    video_path: Path
    video_sha256: str
    srt_path: Path | None
    srt_sha256: str | None
    width: int
    height: int
    fps: float
    duration_ms: int
    speed: float                                # 来自 handoff.json，外部模式默认 1.0
    source_video_path: Path | None              # 原片路径（供 NLE 导出保留时间码余量）
    source_spans: list[dict[str, Any]]          # [{source_start_ms, source_end_ms, out_start_ms, out_end_ms, speed}]
    cuts_ms: list[int]                          # 成片内硬切接缝毫秒点（供跳切推近与导播边界对齐）
    chapters: list[dict[str, Any]]              # [{id, label, start_ms, end_ms}]
    quotes: list[dict[str, Any]]                # [{text, start_ms, end_ms, keywords[]}]
    speakers: list[dict[str, Any]]              # [{speaker_id, label?, total_ms, ratio, turns[]}]
    upstream_qc: dict[str, Any]                 # 继承自 talkcut 的 machine_qc / semantic_review
    discovered_sidecars: dict[str, Path | None] # 自动发现的旁路文件映射
```

### 1.2 自动发现旁路契约文件与零开销跳过

总控在 `pe polish init` / `pe polish render` 启动时，按「**CLI 显式参数 > 项目目录同级文件 > `~/.talkcut/brands/<name>.json`**」三级优先级自动探测旁路资产，**无文件则零开销跳过，不拉起对应插件、不向 FFmpeg 滤镜图注入多余节点**：

| 旁路文件 | 默认探测路径 | 存在时行为 | 缺失时行为（零开销跳过） |
|---|---|---|---|
| `brand_profile.json` | `--brand <name\|path>` → `<dir>/brand_profile.json` → `~/.talkcut/brands/default.json` | 注入品牌配色、字体、安全区、Logo 水印、默认导播开关 `interview_auto_camera`、默认动效后端 | 使用内置默认深色暗金主题（`visual_ass` + `suggest_palette` 自动取色） |
| `camera_plan.json` | `<dir>/camera_plan.json` | 直接按锁定镜头表构图，跳过 CV/帧差分析 | 按 `--framing` 决策（`center` 直接构图，或触发轻/重导播生成） |
| `broll_plan.json` | `<dir>/broll_plan.json` | 仅合入 `status == "locked"` 且本地素材文件存在且哈希校验通过的槽位 | 跳过 B-roll 输入与叠层节点 |
| `overlay_spec.json` | `<dir>/overlay_spec.json` | 调用 `plugins/overlay_bridge/` 渲染（或复用缓存的）透明 ProRes 4444 `.mov` 后在单遍滤镜中叠入 | 纯走 Track A（Pillow + ASS），零浏览器开销 |
| `sfx_plan.json` | `<dir>/sfx_plan.json` | 读取已就绪 WAV 音效点位与增益，注入音频混音图 | 跳过 SFX 支路 |
| BGM 音频 | `--bgm <path>` → `brand_profile.audio.default_bgm` | 循环裁切 + 首尾淡入淡出 + `sidechaincompress` 人声压低 | 纯人声输出（不触发音频重混压低） |

### 1.3 `pe polish` 子命令族与编排控制流

```bash
pe polish init <handoff_or_mp4> [--aspect 9:16|16:9] [--brand <name>] [--framing auto|center|light-director|heavy-director] [--json]
pe polish camera <project_dir> [--framing light-director|heavy-director|center] [--calibrate-roi Lx,Ly,Lw,Lh:Rx,Ry,Rw,Rh] [--json]
pe polish copy export <project_dir> [--out 画面文字编订.md]
pe polish copy apply <project_dir> <sheet.md> --approval "<用户确认依据>" [--accept-default]
pe polish render <project_dir> [--encoder auto|videotoolbox|libx264] [--skip-cover] [--force] [--json]
pe polish review <project_dir_or_batch_json> --out <review_dir> [--import review_decisions.json] [--open]
pe polish export-nle <project_dir> --format otio|fcpxml|edl|jianying|all [--copy-media] [--jianying-drafts-dir <dir>] [--json]
pe polish run <handoff_or_mp4> [...]   # 串联入口：遇到未锁版 Gate 2 或双人切镜待确认时安全暂停并输出精确下一步指令
```

**阶段指纹与防返工规则**：
每个产出目录维护 `<project_dir>/polish/.state.json`，记录各子阶段输入 SHA-256（`camera_sig`、`visual_ass_sig`、`overlay_mov_sig`、`cover_sig`、`render_sig`）。例如：
- 仅修改 BGM 或 `sfx_plan.json` → `camera_plan.json`、`overlay.png`、`captions.ass`、Track B `.mov` 全部命中缓存，仅重跑单遍 FFmpeg 合成。
- 仅修改 `camera_plan.json` 某段镜头 → 绝不重跑上游 ASR、`talkcut`、B-roll 下载或 Track B 动效渲染，仅重跑单遍 FFmpeg 合成。

### 1.4 单遍 FFmpeg 复杂滤镜图编排策略（Single-Pass Compositor）

**核心工程原则**：无论开启多少层（导播切镜 + 跳切推近 + B-roll + Pillow 底图 + ASS 章节条/字幕 + Track B 透明动效 + BGM/SFX），**整个 `pe polish render` 只执行一次视频编码（Single-Pass）**，杜绝多次中间 MP4 转码导致的代际画质衰减、色彩偏移与双倍耗时。

```mermaid
flowchart LR
    I0["0:v 主视频\n(edited.mp4)"] --> CAM["1. 构图/导播切镜\nTier 0 center / Tier 1-2 分段crop+scale"]
    CAM --> JC["2. 跳切微推近\n1.0 ↔ 1.14 (仅非特写段)"]
    JC --> BR["3. B-roll 叠层\ncover / overlay避脸 / split\n150-250ms淡入淡出"]
    BR --> TPAD["4. 尾帧防截断\ntpad=stop_mode=clone"]
    I1["1:v Pillow 底图\n(overlay.png RGBA)"] --> BG["5. 底图叠层\noverlay=0:0:format=auto"]
    TPAD --> BG
    BG --> ASS["6. libass 烧录\n动态金色章节条 + 高亮双行字幕"]
    I2["2:v..k:v 透明动效\n(ProRes 4444 MOV)"] --> OV["7. Track B 透明叠层\nsetpts对齐 + overlay:eof_action=pass"]
    ASS --> OV
    OV --> VOUT["[v_out]\nformat=yuv420p\nbt709 +faststart"]

    A0["0:a 人声主轨\n(-16 LUFS)"] --> SC["sidechaincompress 侧链触发"]
    ABGM["BGM 轨\naloop + afade"] --> SC
    SC --> AMIX["amix (normalize=0)"]
    A0 --> AMIX
    ASFX["SFX 事件轨\nadelay + volume"] --> AMIX
    AMIX --> LIM["alimiter=-3dB\n真峰值硬护栏"]
    LIM --> AOUT["[a_out] AAC 48kHz 192k"]
```

#### 滤镜图构建关键工程细节（`src/cutpoint_lab/polish/compositor.py`）

1. **Z-Order 严格分层（从底到顶）**：
   - **Layer 0**：主画面（构图裁剪 / 导播切镜 / 跳切推近）
   - **Layer 1**：B-roll 画面（`cover` 盖满主画面区；`overlay` 圆角悬浮窗置于安全盒内；`split` 上半屏）
   - **Layer 2**：`tpad=stop_mode=clone:stop_duration=<extra>`（沿用朝白 `render_interview.py` 关键教训：**必须在烧录 ASS 之前补尾帧**，否则尾帧冻结会把字幕也冻死）
   - **Layer 3**：Pillow 静态底图 `overlay.png`（上下渐变蒙版、主副标题、静态章节底轨、Logo 水印）
   - **Layer 4**：`ass=filename=captions.ass:fontsdir=fonts`（动态金色章节进度条 `\p1+\t(\clip)` + 双行关键词高亮口述字幕）
   - **Layer 5**：Track B 透明动效 MOV（`slam` 冲击大字、`qaCard`、`lowerThird`、`wordKaraoke` 等），位于底图与常规字幕之上、保证动效不被渐变蒙版压暗
2. **导播切镜与跳切推近的互斥防冲突**：
   - 当片段处于 `camera_plan.json` 的 `mode == "focus"`（已对单人特写放大）时，**自动禁用跳切 `1.0↔1.14` 推近**，避免二次裁剪把人脸裁出画框；仅在 `Tier 0 center` 或 `mode == "wide"` 且存在 `cuts_ms` 时启用交替 `1.0 ↔ 1.14` 推近。
3. **长滤镜图防 `ARG_MAX` 溢出与分段策略**：
   - 复杂滤镜图一律落盘写入 `<project_dir>/polish/filter_complex.txt`，FFmpeg 通过 `-filter_complex_script filter_complex.txt` 加载，彻底规避 macOS 命令行参数长度上限与 shell 转义问题。
   - 对 `camera_plan.json` 的多段切镜，按合并后的连续镜头段生成 `[0:v]split=N[s0]...[sN-1]` + 每段 `trim=start=...:end=...,setpts=PTS-STARTPTS,crop=...,scale=...` + `concat=n=N:v=1:a=0[v_cam]`。当镜头数 `N > 60`（如 20 分钟以上超长访谈）时，自动改用 **FFmpeg `crop` 逐帧分段条件表达式**（或按 5 分钟分片无损 `concat demuxer` 拼接），防止 `split` 缓冲帧撑爆内存。
4. **音频多轨混音与真峰值硬护栏**：
   - 严禁使用默认 `amix` 的 `normalize=1`（会把人声自动拉低 $1/N$），必须显式指定 `normalize=0`。
   - BGM 侧链压低参数：`sidechaincompress=threshold=0.04:ratio=6:attack=40:release=350:makeup=1`（约 `-28 dBFS` 触发，人声开口 40ms 内压低 BGM，停顿 350ms 平滑回升）。
   - 终混出口串联 `alimiter=limit=0.7079:attack=5:release=50:level=disabled`（`0.7079 ≈ -3.0 dBFS`），确保叠加 BGM + SFX 后成片真峰值绝不突破 `-3.0 dBTP` 广电底线。
5. **编码器与色彩一致性**：
   - 默认参数：`-pix_fmt yuv420p -color_primaries bt709 -color_trc bt709 -colorspace bt709 -color_range tv -r <fps> -c:a aac -b:a 192k -ar 48000 -ac 2 -movflags +faststart`。
   - 编码器选择：`--encoder auto` 在 macOS Apple Silicon 优先 `h264_videotoolbox -b:v 12M -maxrate 18M -bufsize 24M -profile:v high`（速度 5–8× 实时），若检测不可用或用户追求最高压缩比（`--encoder libx264`）则走 `libx264 -crf 18 -preset fast`。
   - `-filter_complex_threads 2` 限制滤镜并行度，防止 4K 源片多流解码 OOM。

---

## 二、三档横转竖构图与双人/多人自动切特写导播系统

统一开关：`--framing auto | center | light-director | heavy-director`（默认 `auto`）。

### 2.1 自动探测与激活策略

系统在 `pe polish init` 时自动执行 `detect_framing_recommendation(ctx, target_aspect, brand_profile)`：

```python
def detect_framing_recommendation(
    ctx: PolishInputContext,
    target_aspect: str,
    brand: dict[str, Any],
) -> dict[str, Any]:
    src_ar = ctx.width / max(1, ctx.height)
    # 过滤掉占比 < 8% 或总时长 < 3s 的偶发背景杂音说话人
    active_speakers = [
        s for s in ctx.speakers
        if s.get("ratio", 0.0) >= 0.08 and s.get("total_ms", 0) >= 3000
    ]
    is_landscape_to_portrait = (src_ar >= 1.2) and (target_aspect == "9:16")
    is_multi_speaker = len(active_speakers) >= 2
    ...
```

**决策矩阵**：

| 探测条件 | `brand_profile.camera.interview_auto_camera` | `--framing auto` 实际行为 |
|---|---|---|
| 横屏（`src_ar >= 1.2`）→ 9:16 竖屏 **且** `active_speakers >= 2` | **`true`** | **自动激活** `brand_profile.camera.interview_default_tier`（默认 `light-director`；若 `active_speakers >= 3` 自动升级提示 `heavy-director`），立即生成 `camera_plan.json` |
| 横屏 → 9:16 竖屏 **且** `active_speakers >= 2` | **`false`（默认）** | 在 `pe polish init` 的 `--json` 与终端输出中发出 **`interview_camera_prompt`**（列出检出的说话人人数与时长占比，推荐选项：① `light-director` 固定机位双人 20s 极速切特写；② `heavy-director` 变机位/走动/多人精准唇音切镜；③ `center` 保持横片居中），由 Agent 或用户在 Gate 2 前确认选择 |
| 单人（`active_speakers <= 1`）或源片本就是竖屏（`src_ar < 1.0`） | 任意 | 自动选 **`center`**（零 CV，若需单人走动追踪由用户显式指定 `--framing heavy-director`） |
| 任意场景 | 任意 | 用户显式传入 `--framing center\|light-director\|heavy-director` 时无条件服从显式参数 |

### 2.2 Tier 0：`center`（默认，零 CV，保 PPT/代码演示）

- **适用场景**：单人口播、带 PPT 课件/代码演示的横屏录课、不希望裁切画面的双人同框访谈。
- **实现位置**：`src/cutpoint_lab/polish/framing_center.py`（纯 stdlib + FFmpeg，零 CV）。
- **构图规则**：
  - 9:16（1080×1920）画布：横屏源片 `scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2` 等比完整放入中部视觉安全窗（默认 `y=560..1168`，可由 `brand_profile.layout.landscape_picture` 定制），背景垫底 `brand_profile.palette.background`，上下叠加 Pillow 指数渐变蒙版承接主副标题、章节进度条与双行字幕。
  - 16:9（1920×1080）画布：全幅等比适配 `scale=1920:1080`，底部浅渐变承接字幕与细进度条。
  - 产出单段 `camera_plan.json`（`tier: "center"`, `shots: [{mode: "wide", ...}]`），下游滤镜图接口完全一致。

### 2.3 Tier 1：`light-director`（固定机位双人默认档，纯 FFmpeg 零 PyTorch/OpenCV）

**设计目标**：重构内化 `clipify` 的 50 行纯 FFmpeg 嘴部帧差思想，同时解决原版“无说话人先验、易被点头/手势误触发、频繁抽风”三大短板。**100% 运行在 Layer 1（纯 Python stdlib + FFmpeg），零 OpenCV、零 PyTorch，3–5 分钟双人访谈 20 秒级出片。**

#### 算法 4 步流水线（`src/cutpoint_lab/polish/framing_light.py`）

1. **Step 1：双人嘴部 ROI 自动定位与校准**
   - 将 16:9 源画面划分为左半幅 `L = [0, 0, W/2, H]` 与右半幅 `R = [W/2, 0, W/2, H]`。
   - 若用户通过 `--calibrate-roi` 或 `camera_plan.json` 指定了精确 ROI，直接使用；否则执行 **10 秒轻量网格扫描**：
     - 对源视频前 15 秒（或按均匀抽样 3 段 × 5 秒）以 `fps=4,scale=320:180,format=gray` 管道解码，计算相邻帧绝对差 `|I(t) - I(t-1)|` 的时间累积热力图。
     - 在左半幅中区（水平 `10%..45%`、垂直 `20%..70%`）与右半幅中区（水平 `55%..90%`、垂直 `20%..70%`）各自寻找 `4×4` 网格内能量峰值的质心，构造嘴部/面部活跃 ROI 盒（宽高约 `12% W × 18% H`，偶数对齐），并据此确定左右单人 9:16 竖屏特写裁剪框 `crop_left` / `crop_right`（宽 `H * 9/16` 或 `W * 0.50` 取较小值，居中于该侧质心且不越过中线 `W/2` 防止另一人肩膀穿帮）。
2. **Step 2：单遍 FFmpeg 提取 100ms（10Hz）双侧嘴部活动曲线**
   - 用一条 FFmpeg 命令将左右 ROI 缩小为 `64×48` 灰度帧水平拼接（`128×48`）通过 `rawvideo` 管道输出给 Python stdlib：
     ```bash
     ffmpeg -v error -i edited.mp4 -an -sn \
       -filter_complex "[0:v]fps=10,format=gray,split=2[a][b];
         [a]crop=Lw:Lh:Lx:Ly,scale=64:48[la];
         [b]crop=Rw:Rh:Rx:Ry,scale=64:48[ra];
         [la][ra]hstack=inputs=2[out]" \
       -map "[out]" -f rawvideo -pix_fmt gray -
     ```
   - Python stdlib 每读取 `128 * 48 = 6144` 字节即与上一帧做逐像素绝对差均值（用 `array('B')` / `bytes` 差值），得到 `E_L[t]` 与 `E_R[t]`（每 100ms 一个点）。
   - **信号清洗**：对 `E_L`、`E_R` 分别做 5 帧（0.5s）滑动均值平滑，再按全片中位数与 MAD（中位绝对偏差）做稳健归一化 `Z_L[t], Z_R[t]`，彻底消除左右半幅灯光亮度、背景反光或衣着纹理差异。
3. **Step 3：融合 `handoff.json` 说话人时段（可选强助力）**
   - 若 `ctx.speakers` 存在 2 位有效说话人（`spk_A`, `spk_B`）：
     - 在 `spk_A` 独占发言的所有 100ms 采样点上，计算平均差值 `bias_A = mean(Z_L - Z_R)`；同理计算 `bias_B`。
     - 若 `bias_A` 与 `bias_B` 符号相反且 `|bias_A - bias_B| >= 0.35`（强显著映射），建立锁定映射 `{spk_A -> LEFT/RIGHT, spk_B -> RIGHT/LEFT}`。
     - 融合打分：`S_L[t] = 0.65 * Z_L[t] + 0.35 * diar_bonus_L[t]`（说话人归属提供先验加分，但当视觉明确显示另一侧开口或双人同时开口时，视觉仍可触发回退全景，防止声纹串麦误切）。
     - 若无说话人信息或相关性不足 `< 0.35`，自动退化为纯视觉帧差 `S_L[t] = Z_L[t], S_R[t] = Z_R[t]`。
4. **Step 4：防抽风迟滞状态机（Hysteresis FSM）**
   - 状态集合：`WIDE`、`LEFT`、`RIGHT`。
   - 核心常量（均可由 `brand_profile.camera.light_policy` 覆盖）：
     - `min_shot_s = 2.2`（最短镜头驻留时长 ≥ 2.2s，绝不闪切）
     - `switch_confirm_s = 0.5`（切换确认窗口：目标侧领先优势 `S_target - S_other >= 0.45` 持续 ≥ 0.5s 才切）
     - `both_active_tau = 0.85`（双侧同时活跃持续 ≥ 0.6s → 退回 `WIDE`）
     - `both_silent_tau = 0.15`（双侧均无嘴部活动持续 ≥ 1.0s → 退回 `WIDE`）
     - `establish_s = 0.8`（开场与章节切换后前 0.8s 保持 `WIDE` 建立空间关系）
     - `context_every_s = 20.0` / `context_duration_s = 2.0`（单人连续特写满 20s 强制插入 2s 全景呼吸）
   - **硬切边界吸附**：若状态切换点落在 `ctx.cuts_ms` 某个接缝 ±0.25s 内，直接吸附到该接缝毫秒点，做到“镜头随剪辑点丝滑切换”。

### 2.4 Tier 2：`heavy-director`（变机位 / 走动 / 2–4 人复杂访谈，`plugins/camera_cv/` `uv` 隔离）

**定位**：彻底吸收并重构玉鹏 `live_clip_studio` 经过实战验证的 **YuNet 人脸追踪 + 多分屏/画中画几何探测 + Light-ASD 唇音激活检测 + 证据驱动导播状态机**，以独立 `uv` 插件 `plugins/camera_cv/` 形式按需运行，零污染 Layer 1 内核。

#### 插件结构与依赖（`plugins/camera_cv/`）

```text
plugins/camera_cv/
├── pyproject.toml           # opencv-python-headless>=4.10, numpy>=1.26, torch>=2.3 (CPU), python-speech-features>=0.6
├── assets/
│   └── face_detection_yunet_2023mar.onnx   # 内置轻量 YuNet (~230KB)，免首次外网下载
└── src/camera_cv_worker/
    ├── __main__.py          # CLI 入口: --video --handoff --target-aspect --out camera_plan.json
    ├── face_tracker.py      # 重构自 face_detection.py + face_analyzer._track_detections (YuNet + EMA)
    ├── layout_probe.py      # 重构自 interview_layout.py (5Hz 布局签名 + 分屏接缝 + PiP 轮廓探测)
    ├── lip_asd.py           # 重构自 active_speaker.py + _light_asd/model.py (Light-ASD TalkSet 推理)
    └── director_fsm.py      # 重构自 editorial_framing.py + interview_layout.camera_shots (导播状态机)
```

#### 核心工程机制（逐项对齐真实算法精髓）

1. **人脸追踪与单人走动居中（`face_tracker.py`）**：
   - 采用 OpenCV `FaceDetectorYN`（`face_detection_yunet_2023mar.onnx`，内置 Haar 级联兜底），保留 `MIN_FACE_AREA_RATIO = 0.00035` 过滤字幕/图标假人脸；针对竖屏小脸与拉伸直播画面保留中带 2× 放大召回与 0.72× 纵向压缩重试。
   - **跨帧平滑追踪**：在局部窗口内以 `ANALYSIS_FPS = 25` 每 12 帧采样检测，保持 2.4s 短暂遮挡续接，并对 `(x, y, w, h)` 施加因果 EMA 平滑（`alpha = 0.35`）。
   - **单人走动防抖**：当仅检测到 1 人且画面为横转竖时，启用带死区（水平位移 `< 4% W` 不动）的平滑跟随裁剪，最大 pan 速度限制 `<= 12% W/s`，彻底杜绝摄像头晃动感。
2. **机位变化与多分屏/画中画布局探测（`layout_probe.py`）**：
   - **5Hz 布局签名分段**：以 5Hz 采样检测黑边 `content_bounds` 与水平/垂直/T 型持久边界接缝 `_seams`（覆盖率 > 70%），把视频切分为 `stable` 与 `transition` 区间；**在 `transition` 过渡区间与不同 `layout_epoch` 之间绝不跨机位插值人脸框**。
   - **自动识别 5 种布局**：`split_2`、`split_3`、`split_4`、`picture_in_picture`（Canny 四边闭合持久边界检测）、`single`、`unresolved`。支持 2–4 人圆桌/连麦复杂访谈。
3. **Light-ASD 唇音激活检测（`lip_asd.py`）**：
   - 按 `handoff.json` 说话人切换点与 `cuts_ms` 切分 ≤4.0s 局部窗口（**绝不跨跳切推断同一身份**）。
   - 提取 25fps 灰度人脸序列（按模型原始几何规范外扩 `1.8×half`、padding=110、resize 224×224 后取中心 112×112）与 16kHz 13 维 MFCC，加载 SHA-256 校验的 `light-asd-talkset.model`（优先从 `~/.cache/talkcut/models/` 读取，首次缺失时自动走国内镜像/直链原子落盘），按 `(25, 50, 100)` 帧多尺度集成推理输出每条人脸轨的活动 logit。
   - **铁律：绝不瞎切画外音 / 背影 / 重叠说话**：
     - 仅当 `best.coverage >= 0.65` 且 `best.score >= 0.8` 且（若有多人）`best.score - second.score >= 1.0` 时才判定为 `audio_visual_match`；
     - 以下任一情况一律判定为保守退回 `WIDE` 全景，并写入 `review_ranges[]` 明确记录原因：`no_face`、`insufficient_face_coverage`、`no_audible_face`（画外音/背影）、`ambiguous_activity`（重叠说话）、`unknown_audio_speaker`、`short_audio_evidence`（`<0.4s`）、`layout_transition`。
4. **防碰撞裁切与导播节奏状态机（`director_fsm.py`）**：
   - **防碰撞单人裁切**：计算包含整颗头（头顶余量 `0.38*fh`）与自然肩部的特写框，并检查其他覆盖率 `>=0.5` 的人脸盒，若有侵入则向内收缩；若收缩后无法完整包住说话人头部，或与确认分屏面板 `panel` 求交后过小，则判 `unsafe_single_person_crop` 退回全景。
   - **导播节奏铁律**（统一自 `CAMERA_POLICY`）：
     - 短插话 `< 1.4s`（`minimum_turn`）：不切特写，保持全景（`brief_interjection_context`）；
     - 新发言/新话题开头 `0.8s`（`establish`）：先全景建立上下文再切特写（`establish_context`）；
     - 连续特写每 `20s`（`context_every`）自动回切 `2.0s`（`context_duration`）全景呼吸（`conversation_context`）；
     - 仅合并几何 `crop_rect`、说话人、`piece_index`、`layout_key` 与 `shot_reason` 完全一致的相邻段。

### 2.5 统一标准契约：`camera_plan.json` (v1) 与人工微调协议

三个档位全部产出同一份 `camera_plan.json`，下游 `compositor.py` 与 `nle_export` 完全无感上游用的是 Tier 0 / Tier 1 / Tier 2：

```json
{
  "schema_version": "talkcut.camera_plan/v1",
  "tier": "light-director",
  "input_video_sha256": "a1b2c3...",
  "source_size": [1920, 1080],
  "target_size": [1080, 1920],
  "fps": 30.0,
  "duration_ms": 182400,
  "manual_override": false,
  "policy": {
    "min_shot_s": 2.2,
    "establish_s": 0.8,
    "context_every_s": 20.0,
    "context_duration_s": 2.0
  },
  "roi_calibration": {
    "method": "auto_grid_motion",
    "left_mouth_roi": [310, 380, 220, 190],
    "right_mouth_roi": [1380, 390, 220, 190],
    "speaker_side_map": {"spk_0": "left", "spk_1": "right"}
  },
  "shots": [
    {
      "id": "shot_0001",
      "start_ms": 0,
      "end_ms": 800,
      "mode": "wide",
      "speaker_id": "spk_0",
      "crop_rect": [0, 0, 1920, 1080],
      "render_style": "letterbox_center",
      "shot_reason": "establish_context",
      "confidence": 0.92
    },
    {
      "id": "shot_0002",
      "start_ms": 800,
      "end_ms": 14600,
      "mode": "focus",
      "speaker_id": "spk_0",
      "crop_rect": [120, 0, 608, 1080],
      "render_style": "fill_portrait",
      "shot_reason": "audio_visual_match",
      "confidence": 0.88
    },
    {
      "id": "shot_0003",
      "start_ms": 14600,
      "end_ms": 182400,
      "mode": "wide",
      "speaker_id": "spk_1",
      "crop_rect": [0, 0, 1920, 1080],
      "render_style": "letterbox_center",
      "shot_reason": "conversation_context",
      "confidence": 0.86
    }
  ],
  "review_ranges": [
    {
      "start_ms": 42100,
      "end_ms": 44800,
      "speaker_id": "spk_1",
      "reason": "ambiguous_activity",
      "fallback_mode": "wide"
    }
  ]
}
```

**人工微调校验规则（`validate_camera_plan`）**：
用户或 Agent 可直接编辑 `camera_plan.json`（如将某段 `mode` 改为 `"wide"` 或微调 `crop_rect` 并设 `manual_override: true`），`pe polish render` 渲染前强制校验：
1. `shots[]` 非空且从 `0` 开始、首尾严密衔接无重叠无空洞，末段 `end_ms == duration_ms`（允许 ±1 帧误差并自动吸附）。
2. 所有 `crop_rect = [x, y, w, h]` 必须为非负偶数整数且 `x + w <= source_width`、`y + h <= source_height`、`w >= 64, h >= 64`。
3. 改动后仅失效 `render_sig`，直接重跑 `pe polish render` 即可生效，**绝不重跑上游 ASR、精剪或 CV 分析**。

---

## 三、渲染前文案锁版与零服务离线 HTML 批次看板

### 3.1 Gate 2：渲染前文案锁版表 `画面文字编订.md`

重构升级朝白 `copy_sheet.py`（实现位置：`src/cutpoint_lab/polish/copy_sheet.py`，纯 Python stdlib），在执行正式渲染前**一站式汇总画面上所有可见文字**，杜绝渲染完毕才发现错别字、错人名或章节错位的返工。

#### 覆盖范围与表格 Schema

支持单条视频或批量多切片（每个切片一个 `## <clip_id>` 二级标题区块），包含 5 大类字段：

| 字段键名模式 | 中文用途标签 | 来源与生效位置 | 校验规则 |
|---|---|---|---|
| `title` / `subtitle` / `descriptor` / `footer` | 主标题 / 副标题 / 中间说明 / 底部角标 | `polish_spec.json` → Pillow 底图 `overlay.png` | `title` 必填；`footer` 允许 `[留空]` 显式省略（写 `footer_policy: "explicitly_omitted"`） |
| `chapter.<N>.label` / `chapter.<N>.time` | 章节 N 标题 / 章节 N 起止时间（`MM:SS-MM:SS`） | `handoff.json` `chapters[]` → ASS 动态进度条 | 标题非空；时间单调递增且覆盖全片 |
| `highlights.keywords` | 金句高亮词（逗号分隔） | `handoff.json` `quotes[]` → ASS 金字/荧光笔高亮 | 允许为空；自动去除首尾空白 |
| `overlay.<id>.<field>` | 动效卡片文案（如 `lowerThird` 人名/职务、`qaCard` 提问、`slam` 冲击大字） | `overlay_spec.json` → Track B 透明动效 | 非空，且自动检查单行字数上限（如 `slam <= 8字`） |
| `cover.headline` / `cover.subhead` / `cover.badge` | 封面主标题 / 副标题 / 角标 | `cover_spec` → 3:4 & 16:9 封面生成 | `cover.headline` 必填 |
| `palette.accent_color` / `palette.reason` / `font_sizes.*` | 强调色 `#RRGGBB` / 选色依据 / 各层字号 | `brand_profile` + `suggest_palette` | 颜色严格匹配 `^#[0-9A-Fa-f]{6}$`；字号整数 `12..120` |

#### 防篡改与确认门禁协议

```markdown
# 画面文字编订

这是正式渲染前的文案锁版单。请直接修改最后一列；逐字口述字幕请点击下方 SRT 链接校对。
确认无误后，将下方 `copy-status` 改为 `user-confirmed`，再执行 `pe polish copy apply`。
**沉默不是同意**：未确认前 `pe polish render` 默认拒绝正式出片。

<!-- base-sha256: 9f84c2... -->
<!-- copy-status: needs-user-review -->
```

- **转义安全**：单元格内换行用 `<br>`、竖线用 `&#124;`、HTML 特殊字符自动转义与反转义；严禁删除行（可选文本留空即可），防止字段静默丢失。
- **回写与哈希锁定（`pe polish copy apply`）**：
  1. 校验 `base-sha256` 与当前 `polish_spec.json` 一致（防止上游时间线已变但仍套用旧文案表）。
  2. 强制要求 `--approval "<用户确认原话或消息引用>"`；除非同时传入 `--accept-default`，否则必须检测到 `<!-- copy-status: user-confirmed -->`。
  3. 严禁覆盖原始草稿 `polish_spec.json`，输出编译后的 `polish_spec.compiled.json`，同时自动同步更新 `overlay_spec.json` 对应文案，并写入 `copy_sheet_sha256`、`srt_sha256`、`copy_confirmation: "confirmed"` 与 `copy_approval: {mode, evidence}`。

### 3.2 Gate 3：零服务离线 HTML 批次看板 `index.html`

重构升级朝白 `export_review.py`（实现位置：`src/cutpoint_lab/polish/review_dashboard.py`，纯 Python stdlib），生成**纯静态单文件 HTML + 相对路径资产目录**，双击 `index.html` 即可在任意浏览器离线打开，无需启动 HTTP 服务、零外部 CDN 依赖、支持发给同事或客户打包评审。

#### 产物目录结构

```text
<review_out_dir>/
├── index.html                    # 纯静态单文件看板（内联全部 CSS/JS，自适应亮/暗色模式）
├── manifest.json                 # 批次结构化元数据与全部校验哈希
└── clips/
    └── <01_theme_slug>/<01_clip_id>/
        ├── polished.mp4          # 原画成片（可选 --link-mode hardlink|copy，默认 hardlink 省空间）
        ├── preview.mp4           # 自动生成的 540p 低码率预览版（加速多切片同页加载）
        ├── captions.srt          # 同步字幕
        ├── cover-3x4.png         # 3:4 封面图
        ├── cover-16x9.png        # 16:9 封面图（如有）
        ├── frames/               # opening.jpg / middle.jpg / tail.jpg / review_01.jpg（真实渲染帧）
        └── qc.json               # 机器质检报告
```

#### 核心功能模块与交互设计

1. **顶部批次概览与筛选栏**：
   - 4 张核心统计卡：`总切片数`、`主题分组数`、`Machine QC 通过率`、`待人工验收数`。
   - 一键筛选器：全部 / 仅看未通过 QC / 仅看含切镜预警 / 仅看未人工确认。
2. **多切片横向对比表**：
   - 按主题分组展示：序号、标题、源片时间窗、时长、构图模式（`center` / `light-director` / `heavy-director`）、**四态独立徽章**、快速跳转锚点。
3. **单切片深度验收卡片**：
   - **播放器**：默认挂载轻量 `preview.mp4`（点击可切 `polished.mp4` 原画），支持倍速（1×/1.25×/1.5×/2×）与快捷键空格播停。
   - **可点击章节时间轴**：渲染全部 `chapters[]` 胶囊按钮，点击直接 `video.currentTime = start_s` 定位抽查。
   - **封面与真实画面帧条带**：横向展示封面图 + `opening/middle/tail` 实拍抽样帧 + 导播 `review_ranges` 预警帧，点击弹出全屏灯箱目检（一眼查清标题/字幕/水印有无遮挡或溢屏）。
   - **高亮字幕核对面板**：可折叠展示全部字幕句与高亮关键词，点击任意字幕行跳转播放对应时刻。
   - **B-roll 与导播切镜清单**：列出每条 B-roll 槽位（时段、来源、铺放模式）与导播特写/全景时长占比，标红显示 `review_ranges[]` 退回全景原因。
4. **四态分离验收徽章（硬隔离，绝不混为一谈）**：

   | 状态维度 | 取值枚举 | 唯一写入者 | 铁律 |
   |---|---|---|---|
   | **`machine_qc`** | `passed` / `failed` | `pe polish render` 自动质检 | 验证 `ffmpeg -xerror` 全片空解码、分辨率/帧率/时长、`ebur128` 响度（`-16 LUFS ±1 / <= -3 dBTP`）、视频与 SRT 的 SHA-256 防篡改 |
   | **`semantic_review`** | `passed` / `flagged` / `skipped` | 上游 `talkcut` 语义反审员 | 只读透传自 `handoff.json`，不篡改 |
   | **`copy_confirmation`** | `confirmed` / `pending` | Gate 2 `pe polish copy apply` | 核验 `copy_sheet_sha256` 与 `copy_approval.evidence` |
   | **`human_review`** | `pending` / `approved` / `changes_requested` | **仅人类在看板勾选或显式命令确认** | **AI 与脚本严禁自动将其置为 `approved`**；内含 4 项细目复选框（视觉无遮挡、听感无吃字、切镜自然、文案无错字）+ 自由批注框 |

5. **零后端审查记录导出与回写闭环**：
   - 前端 JS 自动将勾选状态与批注持久化至 `localStorage`（key 绑定批次 `manifest_sha256`，刷新页面不丢）。
   - 看板右上角提供「**导出审查记录 (`review_decisions.json`)**」按钮（纯前端 `Blob` 下载），用户或 Agent 可执行：
     `pe polish review <project_dir> --import review_decisions.json`
     将人类验收结论写回 `polish_manifest.json`，形成完整可审计交付闭环。

---

## 四、内化自研可编辑 NLE 工程导出（`plugins/nle_export/`）

**设计目标**：彻底内化 OpenTimelineIO 与剪映草稿导出能力（**零外部 Skill 依赖**），并在 `plugins/nle_export/` 中通过 `uv` 环境隔离，确保剪辑师拿到的不是“死成片”，而是**可继续微调入出点、换空镜、改字幕字号、调 BGM 音量**的专业工程文件。

### 4.1 核心设计亮点：保留原片时间码与余量（Source Handles）

普通工具把压平的 `edited.mp4` 塞进剪映/FCP，剪辑师无法往左右拉长半秒救场。我们的 `CanonicalTimeline` 优先读取 `handoff.json` 的 `source_video` 与 `source_spans[]`：
- 每个 A-Roll 片段引用**原始素材文件**，设置精确的 `source_range = [source_start_ms, source_duration_ms]` 与 `available_range = [0, raw_total_ms]`；
- 剪辑师在 Final Cut Pro / DaVinci Resolve / Premiere / 剪映中，随时可用修剪工具向左右拉出原片前后余量（Handles），同时所有精剪切点、微加速倍率（`speed`）、导播裁切坐标与章节 Marker 均已精准对齐。
- 若输入为无 `source_spans` 的模式 2 外部 MP4，则优雅降级为以该外部 MP4 作为 V1 主轨单段素材。

### 4.2 插件结构与 7 轨标准映射（`CanonicalTimeline`）

```text
plugins/nle_export/
├── pyproject.toml              # opentimelineio>=0.17.0, pyJianYingDraft>=0.2.5
└── src/nle_export_worker/
    ├── __main__.py             # --handoff --polish-manifest --format otio|fcpxml|edl|jianying|all --out-dir
    ├── canonical.py            # 从 handoff + camera_plan + broll_plan + overlay_spec + sfx_plan 构建统一 7 轨 IR
    ├── otio_exporter.py        # 导出 .otio / .fcpxml (v1.10) / .edl (CMX 3600)
    └── jianying_exporter.py    # 封装 pyJianYingDraft，导出兼容剪映 6.0+ 的草稿目录
```

| 轨道编号 | 轨道名称 | 内容来源 | 导出属性 |
|---|---|---|---|
| **V1** | `A-Roll (Dialogue)` | `source_video` 按 `source_spans[]` 切片 | 原片时间码 + `speed` 变速 + `camera_plan.json` 裁剪/缩放变换（Transform） |
| **V2** | `B-Roll` | `broll_plan.json` 锁定素材 | 静音、铺放模式对应的位置/缩放/圆角/150ms 淡入淡出 |
| **V3** | `Motion & Graphic` | Track B 透明 ProRes 4444 `.mov` + Track A `overlay.png` | 精确入出点、保持 Alpha 透明通道 |
| **T1** | `Subtitles` | `edited.srt` + 高亮词标记 | **原生可编辑文本字幕片段**（非烧死像素），保留字号/颜色/安全区坐标 |
| **A1** | `Voice` | 对应 V1 音轨（或独立精修 WAV） | 保留目标响度增益（dB） |
| **A2** | `SFX` | `sfx_plan.json` 音效 WAV | 精确毫秒入点 + 单事件增益（dB） |
| **A3** | `BGM` | BGM 音频文件 | 起始偏移 + 整体衰减（如 `-20dB`）+ 关键对话区间压低关键帧 |
| **Markers** | `Timeline Markers` | `chapters[]` / `quotes[]` / `review_ranges[]` | 蓝色=章节起点、金色=金句锚点、红色=导播待复核区间 |

### 4.3 OpenTimelineIO 导出器（`.otio` / `.fcpxml` / `.edl`）

1. **精确有理数时间（`RationalTime`）**：
   - 所有毫秒时间戳统一按目标帧率 `fps` 换算为整数帧 `RationalTime(round(ms * fps / 1000.0), fps)`，支持整数帧率（24/25/30/50/60）与 NTSC 帧率（`30000/1001`、`60000/1001`），并对连续片段实施**累计误差补偿**（保证第 $k$ 段的 `end` 严格等于第 $k+1$ 段的 `start`，零 1 帧缝隙）。
2. **路径与打包策略**：
   - 默认在 `ExternalReference.target_url` 写入标准 `file:///...` URL（RFC 8089 编码中文路径），本机双击导入即秒连素材。
   - 支持 `--copy-media`：将原片/空镜/动效/SFX/BGM 统一拷贝（或硬链接）至 `<out_dir>/media/` 并重写相对引用，方便打包发给异地剪辑师。
3. **多格式适配与降级说明**：
   - **`.otio`**：无损保留全部 7 轨 + 自定义 `metadata["talkcut"]`（含 `camera_plan`、高亮词、四态 QC）。
   - **`.fcpxml`（v1.10）**：优先通过原生干净的 XML 生成器（配合 OTIO 校验）输出 Final Cut Pro 10.6+ 与 DaVinci Resolve 18+ 原生兼容的 `spine` + `asset-clip` + `lane`（V2=`lane="1"`, V3=`lane="2"`, T1=`title`, A2=`lane="-1"`, A3=`lane="-2"`）+ `adjust-transform` + `marker`，规避社区 adapter 偶尔丢失中文字幕与音频 lane 的坑。
   - **`.edl`（CMX 3600）**：面向仅需粗剪切换表的传统流程，明确降级为 V1 + A1 + Markers，并在 `nle_export_report.json` 中显式列出降级项。

### 4.4 剪映草稿导出器（`pyJianYingDraft` 封装，兼容剪映 6.0+）

1. **时间与画布精确映射**：
   - 剪映内部时间单位为**微秒（`us = ms * 1000`）**；创建 `ScriptFile(width=target_w, height=target_h, fps=int(round(fps)))`（默认 1080×1920 @ 30fps）。
   - 针对 `camera_plan.json` 的每个特写镜头 `crop_rect = [x, y, cw, ch]`，精确换算为剪映 `ClipSettings` 的放大倍率 `scale_x = scale_y = max(target_w / cw, target_h / ch) / base_fit_scale` 与归一化中心偏移 `transform_x, transform_y`（剪映坐标系原点在画布中心，范围 `[-1, 1]`）。
2. **剪映 6.0+ 兼容性硬防护**：
   - 剪映 6.0+ 对云端付费特效/加密模板有签名校验，因此 **严禁** 写入未验证的内置花字/特效 ID；复杂动效统一走 **V3 轨透明 ProRes 4444 / WebM 叠层**（本地无加密，100% 稳定加载），常规字幕走原生 `TextSegment`（指定系统可加载中文字体如 PingFang SC / 思源黑体、字号、描边与安全区 `transform_y`）。
   - 自动写入 `draft_content.json`、`draft_meta_info.json` 与素材清单；当用户指定 `--jianying-drafts-dir`（macOS 默认 `~/Movies/JianyingPro/User Data/Projects/com.lveditor.draft/`）时，直接生成带时间戳命名的草稿目录，**打开剪映即可直接看到项目**。
3. **导出审计报告（`nle_export_report.json`）**：
   - 记录导出格式、轨道数、片段数、丢失/降级属性清单（如 EDL 省略 B-roll 叠层、剪映 BGM 侧链压低转为静态音量关键帧）及各软件一键导入指引。

---

## 五、薄壳 `video-polish/SKILL.md`（≤180 行）、`references/` 拆分与验证清单

### 5.1 薄壳 `skills/video-polish/SKILL.md` 完整设计骨架（目标 ~145 行，严格 ≤180 行）

```markdown
---
name: video-polish
description: >
  视频视觉包装、横转竖三档构图导播切特写、动态章节进度条与高亮字幕、透明动效叠层、
  BGM/音效终混、封面制作、离线 HTML 批次验收看板与可编辑 NLE（FCPXML/OTIO/剪映）工程导出。
  支持衔接 talkcut 的 handoff.json，也支持直接包装任意外部 MP4+SRT。
  触发词：包装视频、加字幕、章节进度条、横转竖、双人切特写、跳切推近、铺BGM、加提问卡、
  做封面、出验收看板、导出剪映、导出FCPXML、video-polish。
  NOT for：删改口播正文/去口癖/转写精剪（用 talkcut）；自动搜外部空镜/截产品网页（用 video-broll）；
  纯手搓定制 React 动效片头（用 remotion-video）。
---

# video-polish — 视觉导演、导播切镜与交付验收台

> 核心定位：接管已定稿底片（`handoff.json` 或外部 `MP4+SRT`），在不删改一字口播的前提下完成视觉包装、智能构图导播、离线验收与 NLE 工程交付。

## 四条铁律（不可违反）
1. **绝不改底片正文**：只做视觉/构图/声学包装；发现口播漏剪或吃字，退回 `talkcut`，绝不在此硬裁。
2. **Gate 2 先锁文案再渲染**：任何正式出片前必须先产出 `画面文字编订.md` 供用户确认；沉默不是同意，未确认禁止正式渲染。
3. **透明动效先看图**：凡启用 Track B 透明叠层或新封面，渲染全片前必须先出静帧并用 Read 目检防遮挡/溢屏。
4. **Gate 3 交付必出离线看板，绝不替人勾选**：`machine_qc` 通过绝不等于 `human_review` 通过，严禁自动将人工状态置为 `approved`。

## 标准 5 步工作流

### Step 1 · 初始化与自动探测
- 运行 `pe polish init <handoff.json 或 video.mp4> --aspect 9:16 --json`
- 自动发现同目录 `brand_profile.json` / `broll_plan.json` / `overlay_spec.json` / `sfx_plan.json`（无则跳过）。
- **双人访谈自动激活提示**：若检出 ≥2 位说话人且目标为 9:16 竖屏，向用户呈现三档构图选项（或按 `brand_profile` 自动激活 `light-director`）：
  - `center`：横片居中 + 上下渐变（保 PPT/代码，零 CV）
  - `light-director`：固定机位双人纯 FFmpeg 嘴部帧差切特写（默认推荐，20s 级）
  - `heavy-director`：变机位/走动/2–4 人 YuNet+Light-ASD 唇音导播（`uv` 隔离）
- 详见 `references/framing-and-camera.md`。

### Step 2 · 导播切镜与动效规划（按需）
- 如启用导播：`pe polish camera <dir> --framing <tier>` 生成可审可改的 `camera_plan.json`。
- 日常 80% 走 **Track A**（Pillow 底图 + ASS 动态金色章节条 + 关键词高亮双行字幕，10× 极速）。
- 高光 20% 走 **Track B**（`overlay_spec.json` 透明动效：`slam` / `qaCard` / `lowerThird` / `wordKaraoke` 等），详见 `references/visual-and-motion.md`。

### Step 3 · Gate 2 文案锁版（强制停顿）
- 运行 `pe polish copy export <dir>` 生成 `画面文字编订.md`（汇总主副标题、章节、高亮词、动效卡片与封面文案）。
- 提示用户审阅修改并将 `copy-status` 改为 `user-confirmed`（或明确口头授权），再执行：
  `pe polish copy apply <dir> 画面文字编订.md --approval "<用户确认依据>"`

### Step 4 · 单遍合成与机器质检
- 运行 `pe polish render <dir> --json`（单遍 FFmpeg 复杂滤镜直出 `bt709` + `+faststart` 成片 + 封面 + 实拍抽样帧 + 全片 `-xerror` 空解码 & `-16 LUFS / -3 dBTP` 响度校验）。
- 若涉及新动效或封面，用 Read 查看抽样帧 `opening.jpg / middle.jpg / cover-3x4.png` 确认无遮挡。

### Step 5 · Gate 3 离线看板与 NLE 导出
- 产出零服务离线看板：`pe polish review <dir> --out <review_dir> --open`，告知用户双击 `index.html` 验收并导出审查记录。
- 按需导出可编辑工程：`pe polish export-nle <dir> --format fcpxml|otio|jianying|all`（保留原片时间码余量）。
- 详见 `references/copy-and-review-gates.md` 与 `references/nle-export.md`。

## 按需参考文档
- 三档构图与双人导播调参：`references/framing-and-camera.md`
- Track A/B 视觉样式与动效 DSL：`references/visual-and-motion.md`
- Gate 2 文案锁版与 Gate 3 离线看板：`references/copy-and-review-gates.md`
- FCPXML / OTIO / 剪映 6.0+ 导出指南：`references/nle-export.md`
```

### 5.2 `references/` 拆分方案

| 文件路径 | 定位与内容 | 何时按需读取 |
|---|---|---|
| `skills/video-polish/references/framing-and-camera.md` | 三档构图几何安全区、Tier 1 ROI 手动校准示例、Tier 2 Light-ASD 阈值与退回原因对照、`camera_plan.json` 人工微调方法 | 遇到双人/多人访谈、切镜不准或用户要求微调某段镜头时 |
| `skills/video-polish/references/visual-and-motion.md` | Track A 朝白风样式参数、`brand_profile.json` 配色与水印配置、Track B 14 种字幕/卡片特效参数表与安全区 | 需要定制品牌风格或编写 `overlay_spec.json` 动效时 |
| `skills/video-polish/references/copy-and-review-gates.md` | `画面文字编订.md` 单元格转义规则、`--accept-default` 使用前提、离线 `index.html` 四态验收与 `review_decisions.json` 回写 | 批量出片审阅或 Gate 2/3 报错排查时 |
| `skills/video-polish/references/nle-export.md` | 7 轨映射表、FCP / DaVinci Resolve / Premiere / 剪映 6.0+ 导入步骤与常见路径/字体问题排查 | 用户要求导出剪映或 FCPXML/OTIO 工程时 |

### 5.3 完整验证与回归测试清单

#### A. Layer 1 纯 stdlib 单元测试（挂入 `scripts/run_tests.py`，零重依赖，秒级全绿）
1. **双入口解析与旁路发现**：
   - 模式 1 `handoff.json` 校验（正常加载 / 篡改 `edited.mp4` 哈希拦截）。
   - 模式 2 外部 MP4 + SRT 归一化（正常 / 重叠时间戳拦截 / ASS 控制符 `{}\\` 拦截 / `--visual-only` 无 SRT 放行）。
   - 旁路自动发现优先级（CLI 参数 > 同目录 > 全局品牌）及缺失时零节点跳过断言。
2. **单遍 FFmpeg 滤镜图生成器（Golden Snapshot 测试）**：
   - 验证纯 Track A、Track A + B-roll（cover/overlay/split）、Track A + Track B MOV、Track A + BGM 侧链 + SFX 混音四类场景生成的 `filter_complex.txt` 严格满足：Z-order 正确、`tpad` 在 `ass` 之前、`amix` 显式 `normalize=0`、出口含 `alimiter`、特写段自动禁用跳切推近。
   - 验证 `shots > 60` 时自动切换表达式/分片模式不触发 `ARG_MAX`。
3. **自动探测与 Tier 1 轻导播状态机**：
   - 验证 `speakers >= 2` + 横转竖触发提示 / `interview_auto_camera: true` 自动激活；单人或竖屏源保持 `center`。
   - 合成 10Hz 嘴部差分曲线测试：验证 `min_shot_s = 2.2s` 阻断闪切、双侧同时活跃退回 `WIDE`、双侧沉默退回 `WIDE`、连续 20s 触发 2s 全景呼吸、切点吸附到 `cuts_ms` ±0.25s、`camera_plan.json` 校验拦截越界/奇数坐标/时间空洞。
4. **Gate 2 文案锁版与 Gate 3 离线看板**：
   - `copy_sheet` 导出/修改/回写全链路：含 `<br>` 与 `&#124;` 转义、`[留空]` 底部角标、空标题拦截、`base-sha256` 漂移拦截、缺少 `user-confirmed` 拦截、`--accept-default` 无 `--approval` 拦截。
   - `review_dashboard`：生成纯静态 `index.html` 校验零外部 `http(s)://` 资源引用、四态独立渲染、绝不自动升级 `human_review`、`review_decisions.json` 回写 `polish_manifest.json` 幂等性。

#### B. Layer 2 插件契约测试（各 `plugins/` 独立 `uv run pytest`）
5. **`plugins/camera_cv/`**：
   - 用合成双人分屏测试视频验证 YuNet 人脸追踪 EMA 平滑、5Hz 布局切换 `transition` 不跨机位插值、Light-ASD 模拟低置信度/画外音/双人重叠说话全部退回 `WIDE` 并写入 `review_ranges[]`、防碰撞 `speaking_face_crop` 不切入第二张脸。
6. **`plugins/nle_export/`**：
   - **OTIO 往返测试**：生成 `.otio` 后用 `opentimelineio.adapters.read_from_file` 回读，断言 7 轨完整、A-Roll `source_range` 与 `available_range` 保留原片时间码余量、帧边界零缝隙、Markers 数量与时间戳准确。
   - **FCPXML / EDL 校验**：XML 良构校验 + 关键标签（`asset-clip` / `lane` / `marker`）断言；EDL 生成并记录降级报告。
   - **剪映 6.0+ 草稿校验**：验证 `draft_content.json` / `draft_meta_info.json` 存在、全部时间字段为整数微秒、画布尺寸与帧率准确、无非法加密特效 ID、`transform` 坐标在合理范围。

#### C. 端到端冒烟与发布验收门禁（真实 FFmpeg 执行）
7. **4 条端到端冒烟用例**：
   - E2E-1：单人口播 `handoff.json` → Track A 9:16 竖屏 → `ffmpeg -xerror` 全片零报错解码 + `ebur128` 实测 `-16±1 LUFS` 且 `<= -3.0 dBTP` + `bt709` + `+faststart` 原子头检测。
   - E2E-2：双人固定机位横屏访谈 → `light-director` 自动激活 → 3 分钟样本实测 ≤ 25s 完成分析+单遍渲染。
   - E2E-3：外部任意 MP4 + SRT（无 `handoff.json`）→ 完整跑通 Gate 2 锁版 + 单遍渲染 + Gate 3 离线 `index.html` 双击渲染正常。
   - E2E-4：含 B-roll + SFX + BGM + Track B 透明 MOV 的全功能切片 → 单遍合成成功 + 导出 `.fcpxml` 与剪映草稿目录无报错。
