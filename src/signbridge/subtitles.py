"""WCAG / DCMP accessible subtitle export (SRT, WebVTT, JSON, Markdown) and QA auditor."""

from __future__ import annotations

import json
import math
from typing import Iterable

from .models import (
    MeetingSummary,
    SubtitleAuditIssue,
    SubtitleAuditReport,
    TranslationResult,
    TranslationSegment,
)


def _split_timestamp(seconds: float) -> tuple[int, int, int, int]:
    if seconds < 0 or math.isnan(seconds) or math.isinf(seconds):
        raise ValueError(f"Timestamp must be a finite non-negative number, got {seconds}")
    total_ms = int(round(seconds * 1000))
    ms = total_ms % 1000
    total_sec = total_ms // 1000
    sec = total_sec % 60
    total_min = total_sec // 60
    minute = total_min % 60
    hour = total_min // 60
    return hour, minute, sec, ms


def format_srt_timestamp(seconds: float) -> str:
    """Format seconds as SRT timestamp HH:MM:SS,mmm."""
    h, m, s, ms = _split_timestamp(seconds)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_vtt_timestamp(seconds: float) -> str:
    """Format seconds as WebVTT timestamp HH:MM:SS.mmm."""
    h, m, s, ms = _split_timestamp(seconds)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def wrap_caption_lines(text: str, max_chars_per_line: int = 42) -> str:
    """Wrap caption text cleanly into balanced lines (DCMP <= 42 chars/line)."""
    cleaned = " ".join(text.strip().split())
    if len(cleaned) <= max_chars_per_line:
        return cleaned
    words = cleaned.split(" ")
    lines: list[str] = []
    current: list[str] = []
    current_len = 0
    for word in words:
        added = len(word) if not current else len(word) + 1
        if current and current_len + added > max_chars_per_line:
            lines.append(" ".join(current))
            current = [word]
            current_len = len(word)
        else:
            current.append(word)
            current_len += added
    if current:
        lines.append(" ".join(current))
    return "\n".join(lines)


def export_srt(segments: Iterable[TranslationSegment], max_chars_per_line: int = 42) -> str:
    """Export timed segments to valid SubRip (.srt) format."""
    blocks: list[str] = []
    for idx, seg in enumerate(segments, start=1):
        start_ts = format_srt_timestamp(seg.start)
        end_ts = format_srt_timestamp(seg.end)
        body = wrap_caption_lines(seg.text, max_chars_per_line=max_chars_per_line)
        blocks.append(f"{idx}\n{start_ts} --> {end_ts}\n{body}")
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def export_vtt(
    segments: Iterable[TranslationSegment],
    max_chars_per_line: int = 42,
    header_note: str | None = None,
) -> str:
    """Export timed segments to valid WebVTT (.vtt) format."""
    lines: list[str] = ["WEBVTT"]
    if header_note:
        safe_note = header_note.replace("\n", " ").strip()
        lines.append("")
        lines.append(f"NOTE {safe_note}")
    lines.append("")
    for seg in segments:
        start_ts = format_vtt_timestamp(seg.start)
        end_ts = format_vtt_timestamp(seg.end)
        body = wrap_caption_lines(seg.text, max_chars_per_line=max_chars_per_line)
        lines.append(seg.id)
        lines.append(f"{start_ts} --> {end_ts}")
        lines.append(body)
        lines.append("")
    return "\n".join(lines)


def export_json(result: TranslationResult) -> str:
    """Export complete translation result as formatted JSON."""
    return json.dumps(result.to_dict(), indent=2, ensure_ascii=False) + "\n"


def export_markdown_transcript(
    result: TranslationResult,
    summary: MeetingSummary | None = None,
) -> str:
    """Export an accessible Markdown transcript with timestamps and meeting takeaways."""
    lines: list[str] = [
        "# SignBridge Studio — Accessible ASL Transcript",
        "",
        f"- **Translation ID**: `{result.id}`",
        f"- **Model**: `{result.model}` (`{result.sign_language}` -> `{result.language}`)",
        f"- **Mode**: `{result.mode}`",
    ]
    if result.notice:
        lines.append(f"- **Notice**: {result.notice}")
    if result.confidence is not None:
        lines.append(f"- **Request Confidence**: {result.confidence:.0%}")
    lines.append("")
    lines.append("## Timed Captions")
    lines.append("")
    for seg in result.segments:
        badge = " *(reviewed)*" if seg.corrected else ""
        lines.append(
            f"- **[{format_vtt_timestamp(seg.start)} – {format_vtt_timestamp(seg.end)}]** "
            f"{seg.text}{badge}"
        )
    if summary is not None:
        lines.append("")
        lines.append("## Meeting Takeaways")
        lines.append("")
        if summary.decisions:
            lines.append("### Decisions")
            for item in summary.decisions:
                lines.append(f"- {item}")
            lines.append("")
        if summary.action_items:
            lines.append("### Action Items")
            for act in summary.action_items:
                lines.append(f"- **{act['owner']}**: {act['task']} *(due: {act['due']})*")
            lines.append("")
        if summary.open_questions:
            lines.append("### Open Questions")
            for q in summary.open_questions:
                lines.append(f"- {q}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def apply_segment_correction(
    segments: list[TranslationSegment],
    segment_id: str,
    corrected_text: str,
) -> list[TranslationSegment]:
    """Return a new segment list with the target segment corrected cleanly."""
    clean_text = " ".join(corrected_text.strip().split())
    if not clean_text:
        raise ValueError("Corrected caption text cannot be empty")
    found = False
    updated: list[TranslationSegment] = []
    for seg in segments:
        if seg.id == segment_id:
            found = True
            updated.append(
                TranslationSegment(
                    id=seg.id,
                    start=seg.start,
                    end=seg.end,
                    text=clean_text,
                    corrected=True,
                    original_text=seg.original_text or seg.text,
                )
            )
        else:
            updated.append(seg)
    if not found:
        raise KeyError(f"Segment not found: {segment_id}")
    return updated


def audit_subtitles(
    segments: list[TranslationSegment],
    confidence: float | None = None,
    max_cps_threshold: float = 20.0,
    min_duration_sec: float = 0.7,
    confidence_review_threshold: float = 0.75,
) -> SubtitleAuditReport:
    """Audit captions against Deaf-accessible readability benchmarks (WCAG/DCMP)."""
    issues: list[SubtitleAuditIssue] = []
    if not segments:
        return SubtitleAuditReport(
            total_segments=0,
            total_duration_sec=0.0,
            avg_cps=0.0,
            max_cps=0.0,
            overall_confidence=confidence,
            needs_review=True,
            wcag_readability_score=0,
            issues=[
                SubtitleAuditIssue(
                    severity="review",
                    code="empty_transcript",
                    segment_id=None,
                    message="No timed caption segments were returned.",
                )
            ],
        )

    cps_values: list[float] = []
    prev_end = -1.0
    deductions = 0

    if confidence is not None and confidence < confidence_review_threshold:
        deductions += 15
        issues.append(
            SubtitleAuditIssue(
                severity="review",
                code="low_request_confidence",
                segment_id=None,
                message=(
                    f"Request confidence is {confidence:.0%} (< {confidence_review_threshold:.0%}). "
                    "Review domain terms and submit corrections via POST /v1/feedback."
                ),
            )
        )

    for seg in segments:
        dur = seg.duration_sec
        cps = len(seg.text.strip()) / dur if dur > 0 else 999.0
        cps_values.append(cps)

        if dur < min_duration_sec:
            deductions += 8
            issues.append(
                SubtitleAuditIssue(
                    severity="warn",
                    code="short_flash_caption",
                    segment_id=seg.id,
                    message=f"Caption lasts {dur:.2f}s (< {min_duration_sec:.1f}s); risk of flash unreadability.",
                )
            )
        if cps > max_cps_threshold:
            deductions += 10
            issues.append(
                SubtitleAuditIssue(
                    severity="warn",
                    code="high_reading_speed",
                    segment_id=seg.id,
                    message=f"Reading speed is {cps:.1f} chars/sec (> {max_cps_threshold:.0f} CPS guideline).",
                )
            )
        if prev_end >= 0 and seg.start < prev_end:
            deductions += 12
            issues.append(
                SubtitleAuditIssue(
                    severity="review",
                    code="overlapping_timestamp",
                    segment_id=seg.id,
                    message=f"Starts at {seg.start:.2f}s before previous segment ended at {prev_end:.2f}s.",
                )
            )
        prev_end = max(prev_end, seg.end)

    total_duration = max(s.end for s in segments) - min(s.start for s in segments)
    avg_cps = round(sum(cps_values) / len(cps_values), 2)
    max_cps = round(max(cps_values), 2)
    score = max(0, min(100, 100 - deductions))
    needs_review = any(i.severity == "review" for i in issues)

    return SubtitleAuditReport(
        total_segments=len(segments),
        total_duration_sec=round(max(0.0, total_duration), 2),
        avg_cps=avg_cps,
        max_cps=max_cps,
        overall_confidence=confidence,
        needs_review=needs_review,
        wcag_readability_score=score,
        issues=issues,
    )
