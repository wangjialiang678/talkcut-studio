# 本地私房空镜库与团队共享同步（`pe broll-lib`）

默认主库位于 `~/.talkcut/broll-library/`（可通过 `TALKCUT_BROLL_LIB` 覆写），采用纯本地 SQLite3 (WAL) + FTS5，零外置向量数据库。

## 1. 4 阶段增量入库流水线（`pe broll-lib scan <dir>`）

1. **发现与流式 SHA-256 去重**：扫描视频（`.mp4/.mov/.m4v/.mkv/.webm`）与静图（`.jpg/.jpeg/.png/.webp`），跳过隐藏目录与 `._*` 文件；`file_size + mtime_ns` 未变 O(1) 跳过，同 SHA-256 仅增写 `asset_paths` 别名，**绝不重复抽帧与重跑 VLM**。
2. **`ffprobe` 技术元数据提取**：自动检查 `rotate` / `side_data_list[].rotation` 纠正 iPhone 竖拍真实宽高；标记 HLG/PQ 素材 `needs_tonemap=1`；过滤 `< 800ms` 坏片段。
3. **3 帧抽取与 3×1 精灵图**：在 `15% / 50% / 85%` 处快抽 3 帧拼为单张 `_strip.jpg`（含角标），只传 1 张图给 VLM 即可看清动作起承转合，Token 成本省 60%。
4. **双模 VLM 自动打标**：
   - `--vlm cloud`（默认）：阿里云百炼 **`qwen3.7-flash`**（强制 `enable_thinking=False`，只发 Base64 拼图绝不上传原视频），遇 HTTP `403/404` 自动按 **`qwen3.7-flash → qwen3.5-flash → qwen3-vl-plus`** 3 级降级；
   - `--vlm mlx`：Apple Silicon 零上传离线 `mlx-vlm`（`Qwen2.5-VL-7B-Instruct-4bit`，自动注 `HF_ENDPOINT` 国内镜像）；
   - `--vlm ollama`：直连本机 `127.0.0.1:11434`（适合 Intel Mac）；
   - `--vlm none`：仅用路径与文件名分词入库，事后可随时通过 `$PE broll-lib scan <dir> --vlm cloud --rescan --json` 补打标签。

## 2. 中文零依赖 Bigram FTS5 与防重复打分

- 写入 `assets_fts` 时将连续汉字自动切为 2-gram + 完整中英文标签（使用内置 `unicode61`，零 C 扩展），10 万条内检索 `< 15ms`。
- **硬过滤**：排除 `has_text_or_watermark=1`、排除 `has_frontal_face=1`（除非 `--allow-face`）、排除时长 `< slot_duration * 0.85`、**同项目 `usage_history` 零重复**、排除裁切损失过大的画幅。
- **综合重排（0–100）**：结合 BM25 相关度（45）+ 画幅贴合度（15）+ VLM 质量分（12）+ 色调情绪匹配（10）+ 本地信任加分（10）− 近期使用频次衰减惩罚（最多扣 18，避免条条视频重复用同一段空镜）。

## 3. 团队共享零锁死架构（NAS / SMB / 同步盘）

**铁律：严禁多台电脑直接并发读写网络盘上的同一个 `library.db`。**
- 管理员扫描并打标后执行：`$PE broll-lib sync --mount-id <name> --export-manifest --json`，将元数据与缩略图原子导出至 `<shared_dir>/.broll-index/manifest.jsonl`；
- 同事挂载并增量同步：
  ```bash
  $PE broll-lib mount "/Volumes/TeamNAS/Broll" --name team --readonly
  $PE broll-lib sync
  ```
- **离线容错**：检索前自动检测挂载目录是否存在；NAS 掉线时自动跳过该只读挂载点，绝不卡死规划流程。

## 4. 常用维护命令

- `$PE broll-lib stats [--mount-id <name>] --json`：查看素材总数、横竖屏分布、飞轮沉淀占比与空间占用。
- `$PE broll-lib sync [--mount-id <name>] --force --json`：强制全量重新同步挂载源索引与 sidecar。
- `$PE broll-lib unmount <mount_id> --purge --json`：卸载团队挂载源并清理对应索引记录。
