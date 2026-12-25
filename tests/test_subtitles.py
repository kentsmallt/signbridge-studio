"""Unit tests for SRT/WebVTT/JSON/Markdown exports, timestamp edge cases, and WCAG/DCMP auditor."""

from __future__ import annotations

import json

import pytest

from signbridge.models import TranslationSegment
from signbridge.replay_fixtures import build_demo_translation
from signbridge.subtitles import (
    apply_segment_correction,
    audit_subtitles,
    export_json,
    export_markdown_transcript,
    export_srt,
    export_vtt,
    format_srt_timestamp,
    format_vtt_timestamp,
    wrap_caption_lines,
)


@pytest.mark.parametrize(
    ("seconds", "expected_srt", "expected_vtt"),
    [
        (0.0, "00:00:00,000", "00:00:00.000"),
        (5.6, "00:00:05,600", "00:00:05.600"),
        (59.9996, "00:01:00,000", "00:01:00.000"),  # Rounding rollover edge case!
        (3661.25, "01:01:01,250", "01:01:01.250"),
    ],
)
def test_timestamp_formatting_and_rollover(seconds: float, expected_srt: str, expected_vtt: str) -> None:
    assert format_srt_timestamp(seconds) == expected_srt
    assert format_vtt_timestamp(seconds) == expected_vtt


def test_timestamp_rejects_negative_and_nan() -> None:
    with pytest.raises(ValueError):
        format_srt_timestamp(-0.1)
    with pytest.raises(ValueError):
        format_vtt_timestamp(float("nan"))


def test_wrap_caption_lines_respects_dcmp_limit() -> None:
    text = "Good morning everyone. Today we are finalizing the v2.4 accessibility release."
    wrapped = wrap_caption_lines(text, max_chars_per_line=42)
    lines = wrapped.splitlines()
    assert len(lines) == 2
    assert all(len(line) <= 42 for line in lines)


def test_srt_vtt_json_markdown_exports() -> None:
    tr = build_demo_translation("product_standup")
    srt = export_srt(tr.segments)
    assert srt.startswith("1\n00:00:00,400 --> 00:00:05,600\n")
    assert "\n\n6\n00:00:29,600 --> 00:00:34,800\n" in srt

    vtt = export_vtt(tr.segments, header_note="DEMO_REPLAY")
    assert vtt.startswith("WEBVTT\n\nNOTE DEMO_REPLAY\n\nseg_standup_01\n00:00:00.400 --> 00:00:05.600\n")

    js = json.loads(export_json(tr))
    assert js["mode"] == "DEMO_REPLAY"
    assert len(js["segments"]) == 6

    md = export_markdown_transcript(tr)
    assert "# SignBridge Studio — Accessible ASL Transcript" in md
    assert "DEMO_REPLAY" in md


def test_apply_segment_correction_immutability_and_errors() -> None:
    tr = build_demo_translation("medical_intake")
    updated = apply_segment_correction(tr.segments, "seg_med_02", "My shoulder pain improved, evening dose causes dizziness.")
    assert updated[1].corrected is True
    assert updated[1].original_text == tr.segments[1].text
    assert tr.segments[1].corrected is False  # original untouched

    with pytest.raises(KeyError):
        apply_segment_correction(tr.segments, "seg_missing", "New text")
    with pytest.raises(ValueError):
        apply_segment_correction(tr.segments, "seg_med_02", "   ")


def test_audit_subtitles_flags_low_confidence_speed_flash_and_overlap() -> None:
    segs = [
        TranslationSegment(id="s1", start=0.0, end=0.4, text="Too fast flash caption with many words here"),
        TranslationSegment(id="s2", start=0.3, end=2.0, text="Overlapping start"),
    ]
    report = audit_subtitles(segs, confidence=0.68)
    codes = {i.code for i in report.issues}
    assert "low_request_confidence" in codes
    assert "short_flash_caption" in codes
    assert "high_reading_speed" in codes
    assert "overlapping_timestamp" in codes
    assert report.needs_review is True
    assert report.wcag_readability_score < 70


def test_audit_subtitles_clean_standup_scores_100() -> None:
    tr = build_demo_translation("product_standup")
    report = audit_subtitles(tr.segments, confidence=tr.confidence)
    assert report.needs_review is False
    assert report.wcag_readability_score == 100
    assert report.issues == []
