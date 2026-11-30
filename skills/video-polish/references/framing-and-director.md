# 三档横转竖构图与双人/多人自动切特写导播

统一参数：`--framing auto | center | light-director | heavy-director`（默认 `auto`）。三档全部输出统一契约 `camera_plan.json` (`talkcut.camera_plan/v1`)，下游单遍合成与 NLE 导出完全无感上游所用档位。

## 1. 自动探测与激活矩阵

`pe polish init` 过滤掉占比 `< 8%` 或总时长 `< 3s` 的偶发杂音说话人，判定 `is_landscape_to_portrait = (src_ar >= 1.2) and (target_aspect == "9:16")` 与 `is_multi_speaker = (len(active_speakers) >= 2)`：

- **横转竖 + ≥2 位有效说话人**：
  - `brand_profile.camera.interview_auto_camera == true` → 自动激活默认档（双人 `light-director`，3–4 人提示升级 `heavy-director`）；
  - `interview_auto_camera == false`（默认）→ 返回 `interview_camera_prompt`（附说话人占比）由用户确认选档。
- **单人或源片本为竖屏** → 自动选 `center`（零 CV；单人走动追踪可显式传 `--framing heavy-director`）。

## 2. 三档架构与核心参数

### Tier 0：`center`（Layer 1，零 CV）
- 适用：单人口播、含 PPT/代码演示的横屏课程、需保留双人同框的访谈。
- 9:16 下横屏源片等比完整置入中部安全窗，上下叠加品牌渐变蒙版承接标题、章节条与字幕；16:9 全幅等比适配。

### Tier 1：`light-director`（Layer 1 纯 stdlib + FFmpeg，固定机位双人默认档）
- **零 OpenCV / 零 PyTorch**，3–5 分钟双人访谈 20 秒级出片。
- 4 步流水线：
  1. 10 秒轻量网格运动热力图自动定位左右嘴部 ROI 与单人 9:16 裁剪框（不越中线防另一人肩膀穿帮；支持 `--calibrate-roi Lx,Ly,Lw,Lh:Rx,Ry,Rw,Rh` 手动校准）；
  2. 单遍 FFmpeg 10Hz 抽取双侧 `64×48` 灰度差分并做 0.5s 平滑 + 中位数/MAD 稳健归一化（消除左右灯光差异）；
  3. 融合 `handoff.json` 说话人时段（强相关 `>= 0.35` 时建立 `{spk_A -> left, spk_B -> right}` 先验加分，否则退化为纯视觉帧差）；
  4. **防抽风迟滞状态机**：`min_shot_s = 2.2s`、`switch_confirm_s = 0.5s`、双侧同时活跃 `>= 0.6s` 或双侧沉默 `>= 1.0s` 退回 `WIDE`、开场/切章 `0.8s` 先全景建立空间、连续特写满 `20s` 强制回切 `2.0s` 全景呼吸、状态切换点吸附至 `cuts_ms ±0.25s`。

### Tier 2：`heavy-director`（Layer 2 `plugins/camera_cv/` `uv` 隔离）
- 适用：变机位、单人走动追踪、2–4 人圆桌/分屏/画中画复杂访谈。
- 核心组件：YuNet 人脸追踪（EMA 平滑 + 2.4s 遮挡续接 + 走动死区限速）+ 5Hz 布局与接缝探测（自动识别 `split_2/3/4`、`picture_in_picture`，**绝不跨机位切换插值**）+ Light-ASD 唇音激活多尺度集成推理。
- **保守退全景铁律**：遇到画外音/背影（`no_audible_face`）、重叠说话（`ambiguous_activity`）、短插话 `< 1.4s`、单人裁剪会切到他人人脸（`unsafe_single_person_crop`）或机位过渡，一律保守退回 `WIDE` 并记入 `review_ranges[]` 供离线看板复核。

## 3. 人工微调 `camera_plan.json`

可直接编辑 `camera_plan.json` 中的 `shots[]`（改 `mode` 为 `"wide"` 或微调 `crop_rect` 并设 `manual_override: true`），再跑 `pe polish render`：
- 校验规则：`shots[]` 从 `0` 起首尾无空洞无重叠，`crop_rect = [x, y, w, h]` 为非负偶数且不越界（`w >= 64, h >= 64`）；
- **增量缓存**：改动 `camera_plan.json` 仅失效最终合成节点，绝不重跑上游 ASR、精剪或 CV 分析。
- 当镜头数 `N > 60` 时，滤镜图自动改用条件表达式或分片无损拼接，并通过 `-filter_complex_script filter_complex.txt` 避免命令行长度溢出。

## 4. 物理多机位锁版保护（`picture_locked`）

当底片由 `$PE multicam render --handoff-out handoff.json` 产出时，`handoff.json` 会携带 `x_multicam.picture_locked: true` 标记：

- `detect_framing_recommendation` 与 `$PE polish camera --framing auto` 检测到 `x_multicam.picture_locked == true` 时，自动返回 `recommend: false`、`recommended_tier: "center"` 与原因说明「已由物理多机位导播锁版 (`picture_locked`)，跳过单机位虚拟裁切」，绝不在真实多机位切换成片上叠加单机位虚拟裁切。
- 下游 `video-polish` 仍可正常叠加章节进度条、高亮字幕、Track B 透明动效、BGM/SFX 混音与三画幅封面；仅当用户显式指定 `--framing light-director|heavy-director` 时才覆写。
