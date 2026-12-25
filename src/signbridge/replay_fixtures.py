"""Deterministic offline DEMO_REPLAY fixtures for SignBridge Studio.

Every fixture explicitly declares mode='DEMO_REPLAY' and carries DEMO_REPLAY_NOTICE
so demo outputs are never confused with live Sign-Speak API responses.
"""

from __future__ import annotations

from typing import Any

from .models import (
    DEMO_REPLAY_NOTICE,
    AvatarInfo,
    TranslationResult,
    TranslationSegment,
    UsageReport,
)

DEMO_AVATARS: list[AvatarInfo] = [
    AvatarInfo(id="avatar_maya_720p", name="Maya (Studio Neutral)", preview_url=None, custom=False),
    AvatarInfo(id="avatar_alex_720p", name="Alex (High-Contrast Dark)", preview_url=None, custom=False),
    AvatarInfo(id="avatar_jordan_720p", name="Jordan (Classroom Clear)", preview_url=None, custom=False),
]

DEMO_SCENARIOS: dict[str, dict[str, Any]] = {
    "product_standup": {
        "id": "product_standup",
        "title": "Accessible Engineering Standup (ASL Product Lead)",
        "description": (
            "A Deaf product lead signs weekly sprint updates, release decisions, and "
            "accessibility QA action items during a hybrid team standup."
        ),
        "hint": "software engineering sprint release WCAG captions API",
        "duration_sec": 34.8,
        "confidence": 0.91,
        "segments": [
            {
                "id": "seg_standup_01",
                "start": 0.4,
                "end": 5.6,
                "text": "Good morning everyone. Today we are finalizing the v2.4 accessibility release.",
            },
            {
                "id": "seg_standup_02",
                "start": 5.9,
                "end": 11.8,
                "text": "We decided to ship live ASL captions for all customer support calls by Friday.",
            },
            {
                "id": "seg_standup_03",
                "start": 12.1,
                "end": 18.0,
                "text": "Action item: Maya will verify WebVTT export timing across mobile browsers by Thursday.",
            },
            {
                "id": "seg_standup_04",
                "start": 18.4,
                "end": 23.7,
                "text": "Action item: Alex will run the IRIS 5 benchmark with long-form support videos tomorrow.",
            },
            {
                "id": "seg_standup_05",
                "start": 24.1,
                "end": 29.2,
                "text": "Should we enable high-contrast subtitles by default for first-time users?",
            },
            {
                "id": "seg_standup_06",
                "start": 29.6,
                "end": 34.8,
                "text": "Let us confirm the keyboard shortcuts before we close the sprint review.",
            },
        ],
        "hearing_replies": [
            {
                "id": "hear_standup_01",
                "start": 35.4,
                "end": 41.2,
                "speaker": "Hearing Teammate (Text -> ASL Avatar)",
                "text": "Agreed! We decided to enable high-contrast mode by default and add a quick toggle.",
            },
        ],
    },
    "medical_intake": {
        "id": "medical_intake",
        "title": "Clinic Appointment Intake (ASL Patient + Care Coordinator)",
        "description": (
            "A Deaf patient signs symptoms and medication questions during clinic check-in, "
            "receiving instant captions and an ASL avatar response from the nurse."
        ),
        "hint": "medical clinic prescription dosage allergy appointment",
        "duration_sec": 28.5,
        "confidence": 0.72,
        "segments": [
            {
                "id": "seg_med_01",
                "start": 0.5,
                "end": 6.2,
                "text": "Hello, I have a follow-up appointment with Dr. Chen at two thirty today.",
            },
            {
                "id": "seg_med_02",
                "start": 6.6,
                "end": 13.4,
                "text": "My shoulder pain improved this week, but the evening medication causes mild dizziness.",
            },
            {
                "id": "seg_med_03",
                "start": 13.8,
                "end": 20.5,
                "text": "Can we check whether a lower dosage is safe before refilling the prescription?",
            },
            {
                "id": "seg_med_04",
                "start": 21.0,
                "end": 28.5,
                "text": "Please send the written care summary to my patient portal after the visit.",
            },
        ],
        "hearing_replies": [
            {
                "id": "hear_med_01",
                "start": 29.0,
                "end": 35.2,
                "speaker": "Clinic Nurse (Text -> ASL Avatar)",
                "text": "Thank you for letting us know. Action item: Dr. Chen will review your dosage before any refill.",
            },
        ],
    },
    "classroom_lecture": {
        "id": "classroom_lecture",
        "title": "University Seminar Q&A (ASL Student Presentation)",
        "description": (
            "A Deaf graduate student presents a research finding in ASL and exports WCAG-checked "
            "SRT/VTT captions for classmates and seminar archives."
        ),
        "hint": "university seminar dataset BLEURT accessibility thesis",
        "duration_sec": 26.0,
        "confidence": 0.94,
        "segments": [
            {
                "id": "seg_edu_01",
                "start": 0.3,
                "end": 6.5,
                "text": "Our study measured how live ASL captioning affects seminar participation rates.",
            },
            {
                "id": "seg_edu_02",
                "start": 6.9,
                "end": 13.8,
                "text": "When Deaf students could correct domain terms inline, transcript accuracy rose sharply.",
            },
            {
                "id": "seg_edu_03",
                "start": 14.2,
                "end": 20.1,
                "text": "We decided to publish the anonymized evaluation rubric under an open MIT license.",
            },
            {
                "id": "seg_edu_04",
                "start": 20.5,
                "end": 26.0,
                "text": "What additional classroom workflows would benefit most from bidirectional ASL tools?",
            },
        ],
        "hearing_replies": [
            {
                "id": "hear_edu_01",
                "start": 26.6,
                "end": 32.0,
                "speaker": "Seminar Professor (Text -> ASL Avatar)",
                "text": "Action item: Sam will upload the SRT captions and slides to the course portal tonight.",
            },
        ],
    },
}


def build_demo_translation(
    scenario_id: str = "product_standup",
    model: str = "iris.5.glance",
    created_at: int = 1766620800,
) -> TranslationResult:
    """Return a deterministic DEMO_REPLAY TranslationResult."""
    scenario = DEMO_SCENARIOS.get(scenario_id, DEMO_SCENARIOS["product_standup"])
    resolved_id = scenario["id"]
    segments = [
        TranslationSegment(
            id=item["id"],
            start=float(item["start"]),
            end=float(item["end"]),
            text=str(item["text"]),
        )
        for item in scenario["segments"]
    ]
    full_text = " ".join(seg.text for seg in segments)
    duration = float(scenario["duration_sec"])
    return TranslationResult(
        id=f"slrtx_demo_{resolved_id}",
        object="sign.translation",
        model=model,
        status="completed",
        sign_language="ase",
        language="en",
        text=full_text,
        confidence=float(scenario["confidence"]),
        segments=segments,
        caption_file=None,
        usage={
            "input_seconds": duration,
            "credits": round(duration * 0.015, 4),
        },
        created_at=created_at,
        completed_at=created_at + 2,
        mode="DEMO_REPLAY",
        notice=DEMO_REPLAY_NOTICE,
        scenario_id=resolved_id,
    )


def build_demo_usage() -> UsageReport:
    return UsageReport(
        object="usage_report",
        input_seconds_used=89.3,
        input_seconds_limit=36000.0,
        credits_used=1.34,
        credits_remaining=98.66,
        requests_count=3,
        mode="DEMO_REPLAY",
        notice=DEMO_REPLAY_NOTICE,
    )
