# 选段、重读择优、语义反审与导出回检

## 1. 多遍重读择优（`pe retake-align`）与死气压实

- **有提词稿模式**（`--script 提词稿.md`）：纯 stdlib `difflib` 动态规划将多遍试录对齐到脚本句，自动优先保留**完整度最高、置信度最高、最后一遍有效录制**，丢弃口误重录。
- **无提词稿模式**：自动聚类相似重复句段并择优，产出 `cuts/<cut>/retake_report.json` 供审阅。
- **10ms RMS 死气压实**：`pe export` 支持 `--max-gap <ms>`（常用 `280`）与 `--in-sentence-gap <ms>`，基于 10ms 能量包络自动压实过长停顿，同时保护自然换气口不切干瘪。

## 2. 1 小时+ 长视频切多主题与外稿对齐

```bash
$PE content-map <id> --analyze --json              # 提取全片大主题结构
$PE quotes <id> --analyze --json                   # 挖掘高密度金句
$PE cuts <id> --create topic_01 --from topic:t1    # 为单主题建独立 Cut
$PE budget <id> --cut topic_01 --target-min 4      # 核算时长预算
# 或一步到位：
$PE plan <id> --duration 3-5 --intent cut_fillers,hook_first --json
# 已有外部定稿文字直接对齐回视频时间戳：
$PE compose <id> --script 定稿.md --cut final_v1 --json
```

## 3. 字幕纠错与独立语义反审（`pe semantic-review`）

- 纠错闭环：`check`（定位低置信词/参考字幕差异）→ `corrections add`（沉淀团队专名）→ `fix --dict-only | --auto` → 任一改动可按 `undo --change-id <ID>` 精确回滚。
- **独立语义反审员**：专门审计剪后文稿是否存在 8 类语义破坏（逻辑断层、主语漂移、否定反转、因果倒置、代词指代丢失、条件遗漏、时间线错乱、关键限定词被删）。
- **零改字硬护栏**：反审员**严禁改写文字**，只允许产出带证据的「最小捞回原句 ID 建议」，并在 `pe review --serve --open` 页面以告警徽章呈现，支持一键「捞回此句」。

## 4. 广电声学导出与 `handoff.json` (v1)

- 默认开启 `--audio-master broadcast`：
  - 基于原始母片抽取 48kHz stereo PCM 源音轨缓存（`source_48k.wav`），样本级拼接 + `6ms` 切点微淡，彻底消除硬切咔嗒声；
  - 两遍 `ebur128` 静态线性增益校准至 `-16.0 LUFS / -3.0 dBTP`（拒绝动态压缩泵浦感；极低电平录音增益封顶 `+18 dB` 防底噪爆炸）；
  - 可选 `--speed 1.0..1.5` 保音高微加速，同步重定时 `edited.srt`、`cuts[]`、`segments[].tokens[]`、`chapters[]`、`quotes[]`。
- 产出不可变版本化 `handoff-<stamp>.json` 与最新指针 `cuts/<cut>/handoff.json`（`schema_version: "talkcut.handoff/v1"`），携带 `source_spans[]`（供 NLE 保留原片时间码余量）、`cuts[]`（含 `sentence_cut / word_cut / gap_compact / reorder` 分类）与四态 `qc`。

## 5. 导出后自动回检（`pe qa`）

- **快检（`--mode fast`，`pe export` 默认自动执行）**：
  - `ffmpeg -v error -xerror -i edited.mp4 -f null -` 秒级拦截损坏帧；
  - `ffprobe` 校音画时长差 `<= 80ms`、计划时长差 `<= 150ms`、`ebur128` 实测响度与真峰值。
- **精检（`--mode full`，`pe qa` 默认开启）**：
  - 仅围绕 `handoff.cuts[]` 前后 `±1.5s` 短窗抽音回检（本地模式批处理秒级完成；云端模式用 1.2s 静音拼接成 1 次 API 请求省 20× 成本）；
  - 先经中文数字与常见同音字归一再做 `SequenceMatcher` 比对，精准识别 `swallowed_word`（吃字）与 `residual_tail`（残音），自动给出 `suggest_nudge`（如 `{"segment_id": "...", "end_ms": +60}`）并写回 `handoff.json["qc"]["machine_qc"]`。
