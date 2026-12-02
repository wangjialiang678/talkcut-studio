# TalkCut Studio 现场口播降噪与暖声增强实测

2026-12-02 · Apple M5 arm64，32 GiB，macOS 26.5.1，FFmpeg 9.1

## 选型

默认使用 **DeepFilterNet3 + 90% 湿声 + 暖声 EQ 和温和压缩**。在这条现场领夹麦素材上，DeepFilterNet3 的安静帧 p10/p20 分别下降 **10.07 / 7.60 dB**，20 秒的语音 2–5 kHz 谱形最接近原声。整条 275.75 秒 MP4 实测 **9.52 秒**，输出和输入音轨同为 **13,236,224** 个 48 kHz 样本，满幅样本为 **0**。MossFormer2 也在 2 分钟内完成整片，作为第二档。

这次只用了一条现场素材。对比 WAV 已做成同语音响度的试听串，耳听盲评待确认。频谱和波形指标可筛查过度处理，无法从混音单轨确证塑料电音、轻声词是否受损，或同频的背景说话声是否从目标声中分离。

## 样本和测法

- 在指定项目的 `cuts/default/exports/edited-20261201-235403.mp4`，从成片 00:10.000 到 00:30.000 截取首个音轨。源音轨为双声道 AAC。FFmpeg 下混成单声道、48 kHz、24-bit PCM，得到 [sample_raw.wav](/tmp/voice_enhance_bench/sample_raw.wav)，共 960,000 样本。
- 三条链用同一个 worker，按 FFmpeg → DeepFilterNet3 → MossFormer2 顺序重复三轮。计时含子进程启动、解码、推理、混音、导出和样本数检查。权重已落盘，安装与下载另计。20 秒中位数除以 20 得 RTF，再乘 276 秒为整片估计。整片列为同一个源 MP4 的单次实测。
- 借助原成片 handoff 的词界确定样片内四个主讲人停顿窗口，分别为 2.199–2.519、9.319–9.439、15.359–15.679、19.599–19.839 秒。各窗两端留 25 ms，计算 72 个 20 ms 帧的 RMS，步长 10 ms。「安静帧」仍可能包含环境声、残余尾音和其他人声。872 个语音帧落在词内，且原始功率比停顿帧中位数高至少 6 dB。同一组帧用于每个版本。
- 用安静帧 p20 或 p50 估计噪声功率 `N`，用语音帧均方估计语音加噪声功率 `P`，代理信噪比为 `10 × log10((P − N) / N)`。p20 口径估计较安静时的底噪，p50 口径还反映较响的停顿。这段素材没有干净人声参考，以下数值是估计。叠着主讲人的干扰声无法单独计量。
- 用 Hann 加窗 FFT 计算语音帧的 2–5 kHz 与 0.3–2 kHz 相对能量，取 p95 查看较刺的帧。2–5 kHz 每 200 Hz 分带，取对数带能量二阶差分的绝对值中位数，比较谱形的局部起伏。该数值也包含人声的谐波结构，应与原声一起解读。

## 三条链的结果

全部产物使用相同的 `--mix 0.90 --polish-eq`。FFmpeg 基线在湿路加入 80 Hz 高通和跟踪噪声的 `afftdn=nr=15:nf=-30:tn=1`。三条链在混合后都做 180 Hz +1.5 dB、3.2 kHz −2 dB（Q 均为 0.9）、约 −18 dBFS 阈值的 2:1 压缩（15 ms attack，120 ms release，knee 4），最后用约 −1 dBFS 的限幅留出峰值余量。 [FFmpeg 滤镜文档](https://ffmpeg.org/ffmpeg-filters.html#afftdn)

| 方案 | 20 秒耗时中位数 | RTF | 4:36 推算 | 4:36 实测 | 安静帧 p10 / p20（dBFS） | p10 / p20 降幅 |
|---|---:|---:|---:|---:|---:|---:|
| 原声 | — | — | — | — | −41.27 / −38.90 | — |
| FFmpeg | 0.15 s | 0.0077 | 2.13 s | 1.00 s | −44.73 / −41.62 | 3.46 / 2.72 dB |
| DeepFilterNet3 | 1.88 s | 0.0941 | 25.98 s | 9.52 s | −51.34 / −46.50 | **10.07 / 7.60 dB** |
| MossFormer2 SE 48K | 6.77 s | 0.3383 | 93.37 s | 29.85 s | −48.41 / −45.62 | 7.14 / 6.72 dB |

以短片线性外推会同时放大模型加载和进程启动成本。权重已缓存时，两套 AI 第一轮分别用 10.88 和 31.37 秒。后两轮 DeepFilterNet3 为 1.88 / 1.79 秒，MossFormer2 为 6.39 / 6.77 秒。不同机器和冷启动状态仍要用实际长片核对。

| 方案 | 安静帧 p50（dBFS） | 语音 SNR 代理变化 p20 / p50 口径 | 2–5 kHz 相对能量 p95 | 2–5 kHz 谱起伏 | 样本峰值（dBFS） | 削波样本 |
|---|---:|---:|---:|---:|---:|---:|
| 原声 | −31.67 | 23.21 / 15.89 dB（基准值） | −13.61 dB | 7.67 dB | −3.96 | 0 |
| FFmpeg | −33.18 | −0.43 / −1.70 dB | −16.47 dB | 9.09 dB | −7.21 | 0 |
| DeepFilterNet3 | −34.36 | **+3.89 / −1.16 dB** | −14.37 dB | 7.70 dB | −6.97 | 0 |
| MossFormer2 SE 48K | −33.07 | +3.43 / −2.08 dB | −15.13 dB | 7.74 dB | −6.72 | 0 |

DeepFilterNet3 的低底噪收益最明显，较响停顿的 p50 只下降 2.69 dB。语音帧平均电平同时下降 3.72 dB，所以 p50 口径下代理 SNR 下降 1.16 dB。MossFormer2 对高频尖峰收得更多，FFmpeg 收得最重，且 2–5 kHz 带内谱起伏增加最多。三条链的短片输出各为 960,000 样本。按 1 秒窗和原声做互相关，峰值偏移落在 ±1 样本内，DeepFilterNet3 和 MossFormer2 的归一化相关系数中位数分别为 0.9843、0.9848。整片三条链均为 13,236,224 样本、满幅样本 0。该削波检查按 PCM 满幅码计数。

试听串每段 20 秒、间隔 0.5 秒，按固定语音帧 RMS 做等响度增益。顺序为原声 → FFmpeg → DeepFilterNet3 → MossFormer2。2.20 秒、9.32 秒附近可比较停顿残留，15.36 秒附近可听句尾和接续。 [等响度试听 WAV](/tmp/voice_enhance_bench/ab_level_matched.wav)

独立 WAV 为 [原声](/tmp/voice_enhance_bench/sample_raw.wav)、[FFmpeg](/tmp/voice_enhance_bench/sample_ffmpeg.wav)、[DeepFilterNet3](/tmp/voice_enhance_bench/sample_deepfilter.wav)、[MossFormer2](/tmp/voice_enhance_bench/sample_clearervoice.wav)。[逐轮计时](/tmp/voice_enhance_bench/timings.jsonl)、[整片计时](/tmp/voice_enhance_bench/full-timings.jsonl)、[逐项指标](/tmp/voice_enhance_bench/metrics.json) 和 [计算脚本](/tmp/voice_enhance_bench/measure.py) 均在实测目录。

## 安装与其他候选

| 方案 | 部署与适用性 | 本次验证 |
|---|---|---|
| DeepFilterNet3 | `deepfilternet==0.5.6`，48 kHz，Python 3.11 有 arm64 原生 DeepFilterLib wheel。PyTorch 和 torchaudio 同锁 2.5.1，在本机由 CPU 推理。 [项目与预训练权重](https://github.com/Rikorose/DeepFilterNet/releases/tag/v0.5.6) | Python 3.12 落入 Rust 源码构建，转到 3.11 wheel 后安装成功。官方自动下载在本机重定向到 raw 域名时遇 TLS EOF，从官方 Git blob 获取相同文件并本地展开后实跑。 |
| ClearerVoice-Studio | `clearvoice==0.1.2` 加 PyTorch 2.5.1，官方 `MossFormer2_SE_48K` 权重约 222 MB，Apache-2.0，实测使用 MPS。采用 4 秒窗、3 秒步长，保留末窗上下文再按输入样本数裁回。 [官方代码](https://github.com/modelscope/ClearerVoice-Studio) · [模型卡](https://huggingface.co/alibabasglab/MossFormer2_SE_48K) | 依赖和权重均验证可装。直连 Hugging Face 不通，镜像权重 SHA-256 与官方一致。PyPI 包与 DeepFilterNet3 两个 extra 可同装。 |
| MossFormer2 MLX | 同系模型的 MLX 移植，可作为 Apple Silicon 的进一步性能选项。 [MLX 模型卡](https://huggingface.co/starkdmi/MossFormer2_SE_48K_MLX) | 本次计时采用官方 PyTorch 版。 |
| Resemble Enhance | 44.1 kHz 模型，提供降噪与增强两阶段。插件适配降噪入口，输出再转为 48 kHz。上游 PyPI 0.0.1 固定旧版 PyTorch / DeepSpeed，适合另装在独立解释器。 [官方仓库](https://github.com/resemble-ai/resemble-enhance) · [官方 Hugging Face Space](https://huggingface.co/spaces/ResembleAI/resemble-enhance) | 本次验证缺包时能继续降级。推理速度与听感无实测值。 |
| ElevenLabs Audio Isolation | 可用 API 上传音频提取语音，适合做自动化交叉对照。 [官方 API](https://elevenlabs.io/docs/api-reference/audio-isolation/convert) | 资料对比。 |
| Adobe Podcast Enhance Speech | 浏览器上传后增强，Premium 可调增强强度并处理视频。公开资料核验的是网页工具。 [官方功能与套餐](https://podcast.adobe.com/en/features) | 资料对比。 |
| Dolby.io Enhance | Dolby 曾提供基于作业的 Media Enhance API。官方 Postman 仍列 Enhance，官方 Python SDK 仓库已归档。新账号开通和现有租户可用性需独立确认。 [官方 Postman 集合](https://www.postman.com/dolbyio/dolby-io-media-apis/overview) · [官方 SDK](https://github.com/dolbyio/dolbyio-rest-apis-client-python) | 资料对比。 |

云端候选没有上传本次素材，也没有实测其速度、隐私配置和声学指标。开源模型的复制权、商用条件和额外素材条款以对应发布页为准。

## 插件复现

在仓库根目录启动独立环境。FFmpeg 基线可直接用 Python 3.11+ 运行。

```bash
export UV_PROJECT_ENVIRONMENT=/tmp/voice_enhance_bench/plugin-venv
uv sync --project plugins/audio_enhance --python 3.11 \
  --extra deepfilter --extra clearervoice
```

本次权重都已缓存在实测目录。新的环境可去掉下面两条本地权重变量，以使用 DeepFilterNet 的默认缓存和 Hugging Face 下载。Hugging Face 访问慢时可设置 `HF_ENDPOINT=https://hf-mirror.com`。DeepFilterNet3 的本地目录需含 `config.ini` 和 `checkpoints/`，MossFormer2 的本地目录需含 `last_best_checkpoint.pt`。

DeepFilterNet 自动下载遇到 TLS EOF 时，可从 v0.5.6 的 Git blob 下载 JSON，Base64 解码其中的 `content` 字段并解压。将 `TALKCUT_DEEPFILTER_MODEL_DIR` 指向解出的 `DeepFilterNet3/`。 [官方 Git blob](https://api.github.com/repos/Rikorose/DeepFilterNet/git/blobs/ea53bac00d064378451d0201d573f44f05f1d746)

```bash
B=/tmp/voice_enhance_bench
TALKCUT_DEEPFILTER_MODEL_DIR="$B/df-model/DeepFilterNet3" \
TALKCUT_CLEARVOICE_MODEL_DIR="$B/cv-model/checkpoints/MossFormer2_SE_48K" \
"$UV_PROJECT_ENVIRONMENT/bin/python" plugins/audio_enhance/worker.py \
  --in "$B/sample_raw.wav" --out "$B/sample_auto.wav" \
  --mode auto --mix 0.90 --polish-eq --json
```

- `auto` 依次尝试 DeepFilterNet3、MossFormer2、Resemble、FFmpeg。指定模式先试该档，之后试剩余 AI，最终落到 FFmpeg。缺包、模型出错、超时或输出形状异常均记入 `fallbacks`，调用方通过 `mode` 识别实际生效的后端。Resemble 可用 `TALKCUT_RESEMBLE_PYTHON` 指向已有的独立环境。
- 以 FFmpeg 解码后的首轨时间轴为准，48 kHz 单声道 PCM16 输出。DeepFilterNet3 补偿内部 STFT 延迟。FFmpeg 在湿路尾部补 1,200 样本，丢弃开头由 `afftdn` 引入的 25 ms 延迟。最终校验样本数再原子替换输出。输入文件损坏、缺少 FFmpeg 或目标不可写时以非零退出码和错误清单返回。
- `--mix 0.90` 为 90% 湿声、10% 原声。希望保留更多现场气息时可用 `--mix 0.75` 做等响度对照。用 `--mix 0` 可走干声路径。暖声 EQ 和压缩由 `--polish-eq` 启用。
- 本次用 `auto` 重跑样片，实际后端为 `deepfilter`，输出逐字节等于显式模式的实测 WAV。

## 验证

独立执行通过新增用例 4/4 和 Skill 校验 3/3。新增用例覆盖 Layer 1 导入隔离、CLI JSON 与降噪效果、FFmpeg 脉冲对齐、三个模型缺失时回退。 [新增用例日志](/tmp/voice_enhance_bench/verification/focused-tests-revised.log)

隔离副本的全量套件运行 1,008 项，退出码 1，记录 12 个断言失败、5 个错误和 1 个跳过。移出本次新增插件和测试后，定向重跑复现了字幕、视觉包装、音效和测试收集的对应失败。另有一个并行开发中的字幕测试文件在两个副本中都因缩进错误无法导入。 [全量日志](/tmp/voice_enhance_bench/verification/full-tests.log)
