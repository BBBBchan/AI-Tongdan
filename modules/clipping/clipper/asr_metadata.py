"""Validated acoustic observations shared by live/offline subtitle consumers.

Language and VAD observations never imply a speaker's identity or source.
Historical reports may omit these fields; new automatic requests require the
service to explicitly acknowledge the requested automatic language policy.
"""
from __future__ import annotations

import math


LANGUAGES = frozenset({
    "Chinese", "English", "Cantonese", "Arabic", "German", "French", "Spanish",
    "Portuguese", "Indonesian", "Italian", "Korean", "Russian", "Thai",
    "Vietnamese", "Japanese", "Turkish", "Hindi", "Malay", "Dutch", "Swedish",
    "Danish", "Finnish", "Polish", "Czech", "Filipino", "Persian", "Greek",
    "Hungarian", "Macedonian", "Romanian", "mixed", "unknown",
})


def _span(start, end, duration):
    if (type(start) not in (int, float) or type(end) not in (int, float)
            or not math.isfinite(start + end) or not 0 <= start < end <= duration + 1e-6):
        raise ValueError("invalid_acoustic_metadata")
    return float(start), min(float(end), duration)


def validated_metadata(value, duration):
    """Return only bounded, supported observations; do not infer missing data."""
    output = {}
    if "language_policy" in value:
        if value["language_policy"] not in {"auto", "fixed"}:
            raise ValueError("invalid_language_policy")
        output["language_policy"] = value["language_policy"]
    for key in ("language", "requested_language"):
        if key in value:
            item = value[key]
            if not isinstance(item, str) or (item not in LANGUAGES and not (key == "requested_language" and item == "auto")):
                raise ValueError("invalid_detected_language")
            output[key] = item
    if (output.get("language_policy") == "auto" and output.get("requested_language", "auto") != "auto"
            or output.get("language_policy") == "fixed" and output.get("requested_language") == "auto"):
        raise ValueError("inconsistent_language_policy")
    if "language_segments" in value:
        segments = value["language_segments"]
        if not isinstance(segments, list) or len(segments) > 20000:
            raise ValueError("invalid_acoustic_metadata")
        rows, previous, total = [], 0., 0
        for segment in segments:
            if (not isinstance(segment, dict) or not isinstance(segment.get("language"), str)
                    or segment["language"] not in LANGUAGES):
                raise ValueError("invalid_detected_language")
            start, end = _span(segment.get("start"), segment.get("end"), duration)
            text = segment.get("text", "")
            if not isinstance(text, str) or start < previous:
                raise ValueError("invalid_acoustic_metadata")
            total += len(text)
            if total > 30000:
                raise ValueError("invalid_acoustic_metadata")
            rows.append({"start": start, "end": end, "language": segment["language"], "text": text})
            previous = start
        output["language_segments"] = rows
    if value.get("language_segments_status") == "not_available_after_local_reconciliation":
        if "language_segments" in value:
            raise ValueError("invalid_acoustic_metadata")
        output["language_segments_status"] = value["language_segments_status"]
    if "speech_intervals" in value:
        intervals = value["speech_intervals"]
        if not isinstance(intervals, list) or len(intervals) > 20000:
            raise ValueError("invalid_acoustic_metadata")
        rows, previous = [], 0.
        for row in intervals:
            if not isinstance(row, (list, tuple)) or len(row) != 2:
                raise ValueError("invalid_acoustic_metadata")
            start, end = _span(*row, duration)
            if start < previous:
                raise ValueError("invalid_acoustic_metadata")
            rows.append([start, end])
            previous = start
        output["speech_intervals"] = rows
    return output


def compose_window_metadata(windows, duration):
    """Translate separately recognized windows onto their actual sample clock."""
    output, languages, policies, requested = {}, set(), set(), set()
    unknown_speech = False
    for offset, value in windows:
        metadata = validated_metadata(value, value["duration"])
        if "language_policy" in metadata:
            policies.add(metadata["language_policy"])
        if "requested_language" in metadata:
            requested.add(metadata["requested_language"])
        if metadata.get("language") not in {None, "unknown"}:
            languages.add(metadata["language"])
        elif value.get("text", "").strip():
            unknown_speech = True
        for key in ("language_segments", "speech_intervals"):
            if key not in metadata:
                continue
            rows = output.setdefault(key, [])
            for row in metadata[key]:
                if key == "speech_intervals":
                    rows.append([row[0] + offset, row[1] + offset])
                else:
                    rows.append({**row, "start": row["start"] + offset, "end": row["end"] + offset})
    if len(policies) > 1 or len(requested) > 1:
        raise ValueError("inconsistent_language_policy")
    if policies:
        output["language_policy"] = next(iter(policies))
        output["language"] = ("unknown" if unknown_speech else next(iter(languages))
                              if len(languages) == 1 else "mixed" if languages else "unknown")
    if requested:
        output["requested_language"] = next(iter(requested))
    return validated_metadata(output, duration)
