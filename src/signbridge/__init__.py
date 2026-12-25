"""SignBridge Studio — Bidirectional ASL Subtitles & Accessible Meeting Hub."""

from .client import SignSpeakAPIError, SignSpeakClient
from .meeting import build_meeting_summary, merge_meeting_turns
from .models import (
    DEMO_REPLAY_NOTICE,
    IRIS_MODELS,
    AvatarInfo,
    FeedbackResult,
    GenerationResult,
    MeetingSummary,
    MeetingTurn,
    ModelSpec,
    SubtitleAuditIssue,
    SubtitleAuditReport,
    TranslationResult,
    TranslationSegment,
    UsageReport,
)
from .subtitles import (
    apply_segment_correction,
    audit_subtitles,
    export_json,
    export_markdown_transcript,
    export_srt,
    export_vtt,
    format_srt_timestamp,
    format_vtt_timestamp,
)

__version__ = "1.0.0"

__all__ = [
    "__version__",
    "DEMO_REPLAY_NOTICE",
    "IRIS_MODELS",
    "AvatarInfo",
    "FeedbackResult",
    "GenerationResult",
    "MeetingSummary",
    "MeetingTurn",
    "ModelSpec",
    "SignSpeakAPIError",
    "SignSpeakClient",
    "SubtitleAuditIssue",
    "SubtitleAuditReport",
    "TranslationResult",
    "TranslationSegment",
    "UsageReport",
    "apply_segment_correction",
    "audit_subtitles",
    "build_meeting_summary",
    "export_json",
    "export_markdown_transcript",
    "export_srt",
    "export_vtt",
    "format_srt_timestamp",
    "format_vtt_timestamp",
    "merge_meeting_turns",
]
