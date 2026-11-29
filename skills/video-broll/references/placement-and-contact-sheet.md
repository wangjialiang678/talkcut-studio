# 铺放模式、人脸避让、Contact Sheet 选片闸门与契约衔接

## 1. 三种标准铺放模式几何规范

所有坐标同时输出归一化 `[0.0, 1.0]` 与目标像素坐标，自动避让 `brand_profile.json` 定义的平台 UI 禁区（默认 9:16 顶 `0..160px`、底 `1660..1920px`、右互动栏 `x: 940..1080`）。

- **`cover`（全屏铺满）**：强氛围空镜与情绪过渡。默认 `cover` 缩放零黑边；若强制裁切损失 `> 35%`（如横屏网页塞竖屏），Contact Sheet 标黄预警，可选 `blur_pillarbox` 或改切 `overlay / split`。
- **`overlay`（圆角悬浮卡）**：辅助空镜、网页截图、数据图，保持口播人出镜。圆角 `24px` + 2px 品牌描边 + 软投影；证物类默认 `contain` 保证文字不裁断。
- **`split`（分屏）**：教程实测、Playwright 网页/GitHub/终端证物。
  - 9:16 竖屏：上下分屏（上空镜盒 `y: 140..1000`，下口播盒 `y: 1000..1920` 按 `face_y` 垂直居中防切头顶，交界 60px 羽化）；
  - 16:9 横屏：左右分屏（58% 证物 + 42% 口播人像按 `face_x` 对齐）。

## 2. `overlay` 人脸安全盒避让算法

1. 获取 `face_safe_box` 优先级：① 同目录 `camera_plan.json` 实测人脸盒 → ② 已装 `plugins/camera_cv` 单帧 YuNet 检测 → ③ 零 CV 兜底 `brand_profile.presenter.face_box`（默认外扩 1.4× 覆盖眼嘴肩颈晃动区）。
2. 遍历预设候选位（竖屏：`top_wide_card / lower_chest_card / top_right_pip / top_left_pip`；横屏：`right_half_card / left_half_card / top_right_pip / top_left_pip`），硬约束 **`IoU_face == 0` 且字幕区重叠 `== 0`**。
3. 若所有大盒均触碰人脸，等比缩至 `80%` 重试；仍无法零碰撞则自动建议并切换为 `split` 或 `cover`（记录 `face_collision_avoided`）。

## 3. 声画过渡、静图动效与克制音效联动

- **强制静音**：契约写入 `"mute_audio": true`，下游合成彻底丢弃空镜音轨，绝不污染人声。
- **克制淡入淡出**：范围锁定 `150–250ms`（默认 `180ms` alpha 淡入淡出；`overlay/split` 加 `0.96 → 1.00` 轻缩放），静图（Unsplash / 本地静图 / 静态网页截图）自动附加 `kenBurns (1.0 → 1.08..1.12)` 避免幻灯片僵硬感。
- **轻音效联动（`--no-sfx` 可关）**：最小间隔 `>= 10s`，复用内置 CC0 拟音包（`overlay/proof` 用 `pop_soft`/`camera_click`；`cover/split` 用 `whoosh_soft`；`graphic` 用 `pop_soft`），按 `origin: "video-broll"` 幂等合入 `sfx_plan.json`。

## 4. Contact Sheet 选片确认页（Gate B）

- **交互模式（`pe broll review <id> --serve --open`）**：起本机临时 HTTP 服务（`127.0.0.1:0`，超时 30min，防路径穿越与 10MB 请求上限），支持：
  - 逐槽查看高亮触发词原句、点击试听本句原声、微调起止时间（双端硬锁 `start_ms >= trigger_start_ms`、`2.0s–6.0s`）、切换 `cover/overlay/split` 及安全区迷你预览；
  - 横排对比 Top-3 候选 3 联帧条图、来源徽章、技术标牌与 VLM 四维评语；
  - 页面内直接改关键词重搜、指定本地文件或软删跳过槽位；点「确认并锁定方案」原子写回 `broll_plan.json`（`status="locked"`）。
- **离线单文件模式（`pe broll review <id>`）**：生成零外链、Base64 内联缩略图的 `broll_contact_sheet.html`，可发飞书给同事评审后导出 JSON，再执行 `pe broll lock <id> --from <file.json>`。

## 5. 下游 `broll_plan.json` (`talkcut.broll_plan/v1`) 交接

- `pe broll fetch` 完成后保持 `status: "locked"` 并写入 `assets_ready: true`、`plan_hash`、`local_path`、`sha256`、`mode`、`fade_ms`、`mute_audio: true`。
- `local / stock / proof` 槽位由 `video-polish` 在 Track A 单遍 FFmpeg 滤镜中直接合入（零浏览器开销）；`graphic` 槽位输出标准 `broll_graphic_overlays.json`（`bulletList / card / counter / progressBar / equation / hudPanel`）供 Track B 渲染或 Pillow 透明 PNG 极速降级；`plugins/nle_export/` 自动将视频/图片空镜写入独立 `V2 B-Roll` 轨。
