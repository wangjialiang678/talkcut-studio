"""前置诊断与媒体清洗套件：毫秒探针、HDR→SDR、暗光提亮、死区粗砍、音画同步与快捷运维。"""

from __future__ import annotations

from .deadzone import (
    DeadzoneInterval,
    DeadzoneReport,
    TimeMapSegment,
    detect_deadzones,
    map_original_to_trimmed_ms,
    map_trimmed_to_original_ms,
    strip_deadzones,
)
from .grade import (
    DEFAULT_BRIGHT_BALANCE,
    DEFAULT_BRIGHT_CURVE,
    WARM_STUDIO_BALANCE,
    WARM_STUDIO_CURVE,
    GradePresetName,
    apply_grade,
    build_grade_filter,
    validate_balance,
    validate_curve,
)
from .hdr import (
    FFMPEG_COLORSPACE_FALLBACK_FILTER,
    FFMPEG_ZSCALE_TONEMAP_FILTER,
    HdrConvertResult,
    build_ffmpeg_tonemap_filter,
    convert_hdr_to_sdr,
    estimate_hdr_output_bytes,
)
from .ops import compress_video, extract_audio_file, remux_media
from .probe import (
    DolbyVisionInfo,
    HdrKind,
    LumaDiagnosis,
    MediaProbeReport,
    detect_dolby_vision,
    detect_hdr_kind,
    measure_sample_luma,
    parse_probe_payload,
    probe_media,
    resolve_media_tool,
)
from .sync import AudioOffsetResult, estimate_audio_offset_ms, sync_external_audio

__all__ = [
    "AudioOffsetResult",
    "DEFAULT_BRIGHT_BALANCE",
    "DEFAULT_BRIGHT_CURVE",
    "DeadzoneInterval",
    "DeadzoneReport",
    "DolbyVisionInfo",
    "FFMPEG_COLORSPACE_FALLBACK_FILTER",
    "FFMPEG_ZSCALE_TONEMAP_FILTER",
    "GradePresetName",
    "HdrConvertResult",
    "HdrKind",
    "LumaDiagnosis",
    "MediaProbeReport",
    "TimeMapSegment",
    "WARM_STUDIO_BALANCE",
    "WARM_STUDIO_CURVE",
    "apply_grade",
    "build_ffmpeg_tonemap_filter",
    "build_grade_filter",
    "compress_video",
    "convert_hdr_to_sdr",
    "detect_deadzones",
    "detect_dolby_vision",
    "detect_hdr_kind",
    "estimate_audio_offset_ms",
    "estimate_hdr_output_bytes",
    "extract_audio_file",
    "map_original_to_trimmed_ms",
    "map_trimmed_to_original_ms",
    "measure_sample_luma",
    "parse_probe_payload",
    "probe_media",
    "remux_media",
    "resolve_media_tool",
    "strip_deadzones",
    "sync_external_audio",
    "validate_balance",
    "validate_curve",
]
