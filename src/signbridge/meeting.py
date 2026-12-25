"""Deterministic Bidirectional Accessible Meeting Hub — merge & summary extraction."""

from __future__ import annotations

import re
from typing import Any

from .models import MeetingSummary, MeetingTurn, TranslationSegment

_ACTION_PREFIX_RE = re.compile(r"^action item\s*:\s*", re.IGNORECASE)
_OWNER_RE = re.compile(r"^([A-Z][a-zA-Z0-9._-]+(?:\s+[A-Z][a-zA-Z0-9._-]+)?)\s+will\b")
_DUE_RE = re.compile(
    r"\b(by\s+(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|tomorrow|tonight|end of day|EOD)"
    r"|tomorrow|tonight|today)\b",
    re.IGNORECASE,
)
_DECISION_KEYWORDS = ("decided to", "agreed", "finalizing", "confirmed", "approved", "we will ship")


def merge_meeting_turns(
    asl_segments: list[TranslationSegment],
    hearing_replies: list[dict[str, Any]] | None = None,
    asl_speaker: str = "ASL Signer (IRIS 5)",
) -> list[MeetingTurn]:
    """Combine ASL signer captions and hearing participant text->ASL replies in time order."""
    turns: list[MeetingTurn] = [
        MeetingTurn(
            id=seg.id,
            start=seg.start,
            end=seg.end,
            speaker=asl_speaker,
            modality="asl_to_text",
            text=seg.text,
            corrected=seg.corrected,
        )
        for seg in asl_segments
    ]
    for idx, reply in enumerate(hearing_replies or [], start=1):
        start = float(reply.get("start", (turns[-1].end + 0.5) if turns else 0.0))
        end = float(reply.get("end", start + 4.5))
        turns.append(
            MeetingTurn(
                id=str(reply.get("id", f"hear_{idx:02d}")),
                start=start,
                end=max(start, end),
                speaker=str(reply.get("speaker", "Hearing Participant (Text -> ASL Avatar)")),
                modality="text_to_asl",
                text=str(reply.get("text", "")).strip(),
                corrected=False,
            )
        )
    turns.sort(key=lambda t: (t.start, t.end, t.id))
    return turns


def build_meeting_summary(turns: list[MeetingTurn]) -> MeetingSummary:
    """Deterministically extract decisions, action items, open questions, and highlights."""
    decisions: list[str] = []
    action_items: list[dict[str, str]] = []
    open_questions: list[str] = []
    key_highlights: list[str] = []

    for turn in turns:
        text = turn.text.strip()
        if not text:
            continue
        lower = text.lower()

        if "action item:" in lower or re.search(r"\bwill\s+(?:verify|run|review|upload|send|update|fix|ship)\b", lower):
            cleaned = _ACTION_PREFIX_RE.sub("", text).strip()
            # Handle sentences like "Thank you... Action item: Dr. Chen will ..."
            if "action item:" in cleaned.lower():
                cleaned = re.split(r"action item\s*:\s*", cleaned, flags=re.IGNORECASE)[-1].strip()
            owner_match = _OWNER_RE.search(cleaned)
            due_match = _DUE_RE.search(cleaned)
            action_items.append(
                {
                    "owner": owner_match.group(1) if owner_match else turn.speaker,
                    "task": cleaned,
                    "due": due_match.group(1) if due_match else "TBD",
                    "source_turn_id": turn.id,
                }
            )

        if any(kw in lower for kw in _DECISION_KEYWORDS):
            decisions.append(text)

        if text.endswith("?"):
            open_questions.append(text)

    if turns:
        key_highlights.append(turns[0].text)
        if len(turns) > 1 and turns[-1].text not in key_highlights:
            key_highlights.append(turns[-1].text)

    asl_count = sum(1 for t in turns if t.modality == "asl_to_text")
    hearing_count = sum(1 for t in turns if t.modality == "text_to_asl")
    duration = round(max((t.end for t in turns), default=0.0) - min((t.start for t in turns), default=0.0), 2)

    return MeetingSummary(
        turn_count=len(turns),
        asl_turns=asl_count,
        hearing_turns=hearing_count,
        duration_sec=max(0.0, duration),
        decisions=decisions,
        action_items=action_items,
        open_questions=open_questions,
        key_highlights=key_highlights,
    )
