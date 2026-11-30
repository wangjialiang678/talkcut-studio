"""物理多机位视频播客 / 访谈自动同步、导播、渲染与非破坏 NLE 交接模块（Layer 1 纯 stdlib + FFmpeg）。"""

from __future__ import annotations

from .activity import (
    ActivitySegment,
    analyze_iso_activity,
    analyze_transcript_activity,
    extract_speaker_activity,
)
from .color import (
    ColorMatchConfig,
    build_camera_color_filters,
    measure_camera_signalstats,
)
from .director import (
    MulticamDirectorPolicy,
    apply_shot_override,
    build_multicam_plan,
)
from .privacy import (
    DEFAULT_REDACTION_KEYWORDS,
    PrivacyGateError,
    assert_publish_privacy_safe,
    get_forbidden_reaction_ranges,
    scan_redaction_candidates,
    update_redaction_zone,
)
from .renderer import (
    MulticamPrivacyBlockError,
    MulticamRenderError,
    render_multicam_video,
)
from .review_html import render_multicam_review_html
from .sync import (
    AudioTrackInput,
    CameraAngleInput,
    estimate_window_offset_us,
    read_pcm16_window,
    sync_multicam_sources,
)
from .synth import (
    CONTAMINATION_FREQS_HZ,
    DEFAULT_OFFSETS_MS,
    generate_synthetic_multicam_fixture,
    measure_tone_energy_ratio,
)
from .timebase import (
    SyncAnchor,
    clamp_source_window,
    estimate_drift_ppm_from_anchors,
    fps_fraction,
    frames_to_ms,
    interpolate_offset_us,
    is_interval_overlapping_any,
    max_drift_error_ms,
    max_piece_duration_for_drift_budget,
    ms_to_frames,
    resolve_angle_clip_at_session,
    resolve_rational_fps,
    session_to_source_ms,
)

__all__ = [
    # timebase
    "SyncAnchor",
    "clamp_source_window",
    "estimate_drift_ppm_from_anchors",
    "fps_fraction",
    "frames_to_ms",
    "interpolate_offset_us",
    "is_interval_overlapping_any",
    "max_drift_error_ms",
    "max_piece_duration_for_drift_budget",
    "ms_to_frames",
    "resolve_angle_clip_at_session",
    "resolve_rational_fps",
    "session_to_source_ms",
    # sync
    "AudioTrackInput",
    "CameraAngleInput",
    "estimate_window_offset_us",
    "read_pcm16_window",
    "sync_multicam_sources",
    # activity
    "ActivitySegment",
    "analyze_iso_activity",
    "analyze_transcript_activity",
    "extract_speaker_activity",
    # privacy
    "DEFAULT_REDACTION_KEYWORDS",
    "PrivacyGateError",
    "assert_publish_privacy_safe",
    "get_forbidden_reaction_ranges",
    "scan_redaction_candidates",
    "update_redaction_zone",
    # director
    "MulticamDirectorPolicy",
    "apply_shot_override",
    "build_multicam_plan",
    # color
    "ColorMatchConfig",
    "build_camera_color_filters",
    "measure_camera_signalstats",
    # renderer
    "MulticamPrivacyBlockError",
    "MulticamRenderError",
    "render_multicam_video",
    # review_html
    "render_multicam_review_html",
    # synth
    "CONTAMINATION_FREQS_HZ",
    "DEFAULT_OFFSETS_MS",
    "generate_synthetic_multicam_fixture",
    "measure_tone_energy_ratio",
]
