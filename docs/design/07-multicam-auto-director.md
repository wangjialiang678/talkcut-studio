# 07 · 物理多机位自动导播架构设计 (`pe multicam`)

> **定位**：TalkCut Studio 单仓内的物理 2–4 机位双人访谈/播客自动同步、活跃说话人导播切镜与非破坏性堆叠 NLE 导出架构。  
> **归属**：合入 `talkcut` Skill 与 Layer 1 纯标准库内核（`src/cutpoint_lab/multicam/`），不新增抢词 Skill。  
> **验收基线**：提交 `d09eb6f` 合入 `main`，**715/715** 单元测试与 AST 零重依赖门禁全绿；81 GB 实拍 2 机位多分卷素材端到端实测同步耗时 **33.8s**。

---

## 一、核心架构与 9 模块划分（Layer 1 零重依赖）

`src/cutpoint_lab/multicam/` 严格遵守 Layer 1 零重依赖红线（仅 Python 3.11+ 标准库 + `ffmpeg`/`ffprobe`），共 10 个核心模块：

| 模块 | 职责 |
|---|---|
| `timebase.py` | **三坐标系时基模型**：`session_ms`（录制全会话统一时钟）↔ `edited_ms`（纸面精剪输出时钟）↔ `angle_src_ms`（单机位原片/分卷源时钟），杜绝跨阶段时间戳漂移 |
| `sync.py` | **音频互相关同步 + 线性时钟漂移校准**：支持长录多分卷自动拼接（`camera_only` / `iso_mics` / `mixed_audio`）、晚开机位前向扫描与不可靠段落防误压 |
| `activity.py` | **双拓扑说话人活跃检测**：独立麦（`iso_mics`）直测通道能量门限；混合音/机内音（`mixed_audio` / `camera_only`）结合词级说话人 diarization 与声学包络 |
| `director.py` | **确定性导播状态机**：支持开场定场（`establish`）、主讲切镜（`speaker`）、抢话回全景（`crosstalk_wide`）、呼吸全景/反应镜（`breather_wide/reaction`）、Jump Cut 遮罩（`jumpcut_wide/reaction`）、尾镜收束（`closing_wide`）与人工覆写（`manual_override`） |
| `privacy.py` | **隐私红区与脱敏门禁**：支持 `pending / confirmed / dismissed` 审定与 `review / mute / bleep / mask / omit` 处理；`sanitized` 模式硬拦截未脱敏原片泄露（含首帧打码时钟对齐） |
| `color.py` | **轻色差匹配与 10-bit 兼容**：跨机位亮度/色温统计归一化（修复 10-bit 色彩采样路径）与可选 `.cube` LUT 透传 |
| `renderer.py` | **锁死母带音频 + 并行切镜渲染**：以锁定主音轨为母带，仅切换视频画面流，支持窗口化音频抽取与跨说话人切点自动对齐 |
| `review_html.py` | **离线多机位切镜审核页**：单文件 HTML 查看每个切点机位、覆盖原因与置信度，支持人工覆写回写与校验哈希 |
| `synth.py` | **内置多机位仿真夹具**：零外部素材一键生成 2–3 机位仿真访谈测试集（含可控时钟漂移与跳切） |

---

## 二、2 份扩展版本化契约（向后兼容既有 8 契约）

定义于 `src/cutpoint_lab/contracts.py`（`MULTICAM_SCHEMAS`，并入 `EXTENDED_SCHEMAS`，保持 `ALL_SCHEMAS` 8 份核心契约向后兼容）：

1. **`talkcut.multicam_sync/v1`（`multicam_sync.json`）**：记录拓扑模式（`iso_mics / mixed_audio / camera_only`）、主音频源、各机位角色（`host / guest / wide / aux`）、分卷拼接映射、线性偏移与漂移斜率（ppm）及置信度。
2. **`talkcut.multicam_plan/v1`（`multicam_plan.json`）**：记录 `session_ms ↔ edited_ms ↔ angle_src_ms` 切镜决策列表（含 `cut_type`、`sync_mode`、隐私红区 `redactions` 与包装模式 `trusted-edit / sanitized`）。

---

## 三、下游防冲突守卫（`picture_locked`）与堆叠 NLE 导出

- **`picture_locked` 下游守卫**：多机位导出产物在 `handoff.json` 中显式标记 `picture_locked: true`。下游 `video-polish` 的 `light_director` 与 `orchestrator` 读取该标记后，**自动跳过单机位虚拟裁切与跳切伪推近（`jump_cut_zoom = False`）**，防止对已切好物理多机位的成片做二次缩放破坏构图。
- **非破坏性堆叠 NLE 导出**：`plugins/nle_export/` 已支持将多机位全部机位轨按同步时基堆叠导出至 **OpenTimelineIO / FCPXML（达芬奇 / FCP）与剪映草稿**，并保留蓝/黄/红/紫标记点与本地原速 retime，方便创作者在专业非编中 10 分钟微调冲 95 分。

---

## 四、CLI 调用约定

```bash
pe multicam synth <out_dir> --json                                    # 生成内置多机位仿真测试夹具
pe multicam sync <project_id> --angles ... --topology auto --json     # 多机位分卷拼接与漂移同步
pe multicam plan <project_id> --json                                  # 确定性导播切镜规划
pe multicam review <project_id> --open                                # 离线切镜审核页
pe multicam render <project_id> --export-nle fcpxml,jianying --json   # 锁死母带渲染 + 堆叠 NLE 导出
```
