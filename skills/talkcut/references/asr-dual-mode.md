# 云端 / 本地双模词级 ASR 与缓存隔离

`talkcut` 默认保持云端阿里云百炼高精度转写，同时内置零 PyTorch 的 `plugins/asr_local/` 独立 `uv` 插件，保障无 API Key 或隐私素材 100% 离线跑通。

## 1. 模式与参数路由

| 参数 | 环境变量 | 默认值 | 行为说明 |
|---|---|---|---|
| `--asr-mode` | `ASR_MODE` | `cloud` | `cloud` 强制云端（默认模型 `qwen-audio-3.1-asr-flash-filetrans`）；`local` 强制本地零外网 API；`auto` 检测到 `DASHSCOPE_API_KEY` 走云端，否则自动回落本地 |
| `--local-engine` | `ASR_LOCAL_ENGINE` | `auto` | `auto` 在 macOS arm64 选 `mlx-qwen3`，Intel Mac / Linux 自动选 `sherpa-paraformer` |
| `--local-model` | `ASR_LOCAL_MODEL` | 按引擎自动 | `mlx-qwen3` 默认 `0.6b-8bit`（可选 `0.6b-4bit` / `1.7b-4bit` / `1.7b-8bit` / 本地目录）；`sherpa-paraformer` 默认 `paraformer-zh-2023-09-14-int8` |
| `--diarize` / `--no-diarize` | `ASR_DIARIZATION` | 云端默认开 / 本地按需 | 本地使用 `sherpa-onnx` 3D-Speaker CAM++（ONNX 零 PyTorch），输出统一 `speaker_id`（`"0"`, `"1"`, ...） |
| `--vocab` | `ASR_BASE_VOCABULARY_ID` / `ASR_VOCAB_FILE` | `None` | 云端传百炼 `vocabulary_id`；本地支持 `.txt` / `.json` 热词表并自动合并 `_settings/corrections.json` 中 `is_term=True` 专名 |

## 2. 两大本地零 PyTorch 引擎

1. **Apple Silicon 主力（`mlx-qwen3`）**：
   - `Qwen3-ASR-0.6B/1.7B` + `Qwen3-ForcedAligner-0.6B`（纯 Apple MLX）；
   - 长音频先由 `silero_vad.onnx` 按 ≤240s 在静音谷底分片，保持 ForcedAligner 精度甜区并防 OOM；
   - 可选挂接 `sherpa-onnx` CAM++ 说话人分离。
2. **跨平台通用兜底（`sherpa-paraformer`）**：
   - 全 ONNX INT8（合计 ~260MB）：`silero_vad` + `paraformer-zh-2023-09-14`（CIF 原生字/词级时间戳 + 热词）+ `ct-transformer` 标点恢复 + 可选 CAM++。
   - 适用于 Intel Mac、Linux CPU 或内存紧张机器。

## 3. 统一中间契约与聚句一致性

- 本地 worker 只负责产出扁平词流 `local-asr-raw.json`（`schema_version: "local-asr-raw/v1"`）+ `vad_intervals` + `speaker_turns`；
- **Token 合法化与聚句全部在 Layer 1 主进程完成**：空词过滤、`end_ms <= start_ms` 自动补 `+1ms`、按终结标点 / 说话人切换 / `>= 450ms` 停顿 / 最大字数断句，确保本地与云端产出完全同构的 `transcript.json`（`sentence_0001` 起编）。
- 复用 `analysis_16k.wav`，零二次 FFmpeg 解码。

## 4. 国内镜像与离线预置

- 默认遵循 `TALKCUT_MIRROR=auto|cn|direct`：中文环境自动注入 `UV_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`、`HF_ENDPOINT=https://hf-mirror.com`、`TALKCUT_MODEL_SOURCE=modelscope`（若用户已显式配置则不覆盖）。
- 已下载权重缓存于 `~/.talkcut/cache/models/`；若 `--local-model` 指向已含权重文件的本地目录，离线直载不发任何网络请求。

## 5. 分命名空间内容指纹缓存

- 缓存路径：`~/.talkcut/cache/transcripts/<cache_namespace>/<source_sha256>/`。
- 云端与本地不同引擎/模型/是否分离拥有独立 `cache_namespace`（例如 `qwen-audio-3.1-asr-flash-filetrans` 与 `local-mlx-qwen3-0.6b-8bit`），**本地免费粗转切云端高精复转互不覆盖**。
