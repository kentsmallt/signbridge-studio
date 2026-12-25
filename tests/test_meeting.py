"""Unit tests for Bidirectional Accessible Meeting Hub merge & summary extraction."""

from __future__ import annotations

from signbridge.meeting import build_meeting_summary, merge_meeting_turns
from signbridge.replay_fixtures import DEMO_SCENARIOS, build_demo_translation


def test_merge_and_summarize_product_standup() -> None:
    tr = build_demo_translation("product_standup")
    replies = DEMO_SCENARIOS["product_standup"]["hearing_replies"]
    turns = merge_meeting_turns(tr.segments, hearing_replies=replies)

    assert len(turns) == 7
    assert turns[0].modality == "asl_to_text"
    assert turns[-1].modality == "text_to_asl"

    summary = build_meeting_summary(turns)
    assert summary.turn_count == 7
    assert summary.asl_turns == 6
    assert summary.hearing_turns == 1
    assert len(summary.action_items) == 2
    assert summary.action_items[0]["owner"] == "Maya"
    assert "Thursday" in summary.action_items[0]["due"]
    assert summary.action_items[1]["owner"] == "Alex"
    assert len(summary.decisions) >= 2
    assert len(summary.open_questions) == 1
    assert summary.open_questions[0].endswith("?")


def test_medical_intake_extracts_nurse_action_item_and_patient_question() -> None:
    tr = build_demo_translation("medical_intake")
    replies = DEMO_SCENARIOS["medical_intake"]["hearing_replies"]
    turns = merge_meeting_turns(tr.segments, hearing_replies=replies)
    summary = build_meeting_summary(turns)
    assert len(summary.action_items) == 1
    assert summary.action_items[0]["owner"] == "Dr. Chen"
    assert len(summary.open_questions) == 1
