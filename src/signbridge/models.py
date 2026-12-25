"""Typed domain models aligned with Sign-Speak REST API v1 (OpenAPI 3.2.0)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

DEMO_REPLAY_NOTICE = "DEMO_REPLAY — Plug in SIGN_SPEAK_API_KEY for live Sign-Speak API"

RunMode = Literal["live", "DEMO_REPLAY"]
JobStatus = Literal["queued", "in_progress", "completed", "failed", "canceled"]
ResponseFormat = Literal["json", "srt", "vtt"]
BackgroundMode = Literal["original", "solid", "transparent"]


@dataclass(frozen=True)
class ModelSpec:
    """Official Sign-Speak recognition model metadata from docs.sign-speak.com."""

    id: str
    modality: str
    short_bleurt: float
    long_bleurt: float
    realtime_latency_sec: float
    rest_10min_sec: float
    recommended_for: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


IRIS_MODELS: dict[str, ModelSpec] = {
    "iris.5.glimpse": ModelSpec(
        id="iris.5.glimpse",
        modality="slr",
        short_bleurt=75.1,
        long_bleurt=62.33,
        realtime_latency_sec=0.86,
        rest_10min_sec=81.9,
        recommended_for="Fastest real-time interim captions (slr.interim.model)",
    ),
    "iris.5.glance": ModelSpec(
        id="iris.5.glance",
        modality="slr",
        short_bleurt=79.9,
        long_bleurt=67.35,
        realtime_latency_sec=1.91,
        rest_10min_sec=109.2,
        recommended_for="Default real-time & balanced meeting captions",
    ),
    "iris.5.view": ModelSpec(
        id="iris.5.view",
        modality="slr",
        short_bleurt=80.7,
        long_bleurt=67.72,
        realtime_latency_sec=2.09,
        rest_10min_sec=134.0,
        recommended_for="Highest short-utterance accuracy (80.7 BLEURT)",
    ),
    "iris.5.gaze": ModelSpec(
        id="iris.5.gaze",
        modality="slr",
        short_bleurt=80.3,
        long_bleurt=68.36,
        realtime_latency_sec=3.37,
        rest_10min_sec=157.2,
        recommended_for="Highest long-form video accuracy (68.36 BLEURT)",
    ),
    "slr.4.md": ModelSpec(
        id="slr.4.md",
        modality="slr",
        short_bleurt=79.0,
        long_bleurt=60.21,
        realtime_latency_sec=1.73,
        rest_10min_sec=892.5,
        recommended_for="Previous-generation benchmark baseline",
    ),
}

DEFAULT_SLR_MODEL = "iris.5.glance"
DEFAULT_SLG_MODEL = "slg.1.md"
DEFAULT_TTS_MODEL = "tts.1"


@dataclass
class TranslationSegment:
    """Single timed caption segment from Sign-Speak /v1/sign/translations."""

    id: str
    start: float
    end: float
    text: str
    corrected: bool = False
    original_text: str | None = None

    def __post_init__(self) -> None:
        if self.start < 0:
            raise ValueError(f"Segment start must be >= 0, got {self.start}")
        if self.end < self.start:
            raise ValueError(f"Segment end ({self.end}) cannot be before start ({self.start})")

    @property
    def duration_sec(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TranslationResult:
    """Response model for /v1/sign/translations."""

    id: str
    object: str
    model: str
    status: JobStatus
    sign_language: str
    language: str
    text: str | None
    confidence: float | None
    segments: list[TranslationSegment] = field(default_factory=list)
    caption_file: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None
    created_at: int = 0
    completed_at: int | None = None
    mode: RunMode = "DEMO_REPLAY"
    notice: str | None = None
    scenario_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["segments"] = [s.to_dict() for s in self.segments]
        return data


@dataclass
class GenerationResult:
    """Response model for /v1/sign/generations (Text/Segments -> Signing Avatar)."""

    id: str
    object: str
    model: str
    status: JobStatus
    avatar: str
    size: str = "720p"
    background: BackgroundMode = "original"
    background_color: str | None = None
    output: dict[str, Any] | None = None
    segments: list[TranslationSegment] = field(default_factory=list)
    usage: dict[str, Any] | None = None
    created_at: int = 0
    completed_at: int | None = None
    mode: RunMode = "DEMO_REPLAY"
    notice: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["segments"] = [s.to_dict() for s in self.segments]
        return data


@dataclass
class FeedbackResult:
    """Response model for POST /v1/feedback."""

    id: str
    object: str
    segment_id: str
    rating: Literal["good", "bad"]
    correction: str | None
    comment: str | None
    created_at: int
    mode: RunMode = "DEMO_REPLAY"
    notice: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AvatarInfo:
    id: str
    name: str
    object: str = "avatar"
    preview_url: str | None = None
    custom: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UsageReport:
    object: str
    input_seconds_used: float
    input_seconds_limit: float
    credits_used: float
    credits_remaining: float
    requests_count: int
    mode: RunMode = "DEMO_REPLAY"
    notice: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SubtitleAuditIssue:
    severity: Literal["info", "warn", "review"]
    code: str
    segment_id: str | None
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SubtitleAuditReport:
    total_segments: int
    total_duration_sec: float
    avg_cps: float
    max_cps: float
    overall_confidence: float | None
    needs_review: bool
    wcag_readability_score: int
    issues: list[SubtitleAuditIssue] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["issues"] = [i.to_dict() for i in self.issues]
        return data


@dataclass
class MeetingTurn:
    id: str
    start: float
    end: float
    speaker: str
    modality: Literal["asl_to_text", "text_to_asl"]
    text: str
    corrected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MeetingSummary:
    turn_count: int
    asl_turns: int
    hearing_turns: int
    duration_sec: float
    decisions: list[str] = field(default_factory=list)
    action_items: list[dict[str, str]] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    key_highlights: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
