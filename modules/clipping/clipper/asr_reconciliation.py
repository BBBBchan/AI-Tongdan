"""Reconcile two machine transcripts by bounded, sample-exact audio re-listening.

The earlier draft is a locator, never the answer supplied to ASR. Two differently
bounded audio requests must agree before any local replacement is returned.
Unresolved regions remain explicit; this module grants no publication approval.
"""
from __future__ import annotations

import asyncio
from bisect import bisect_left, bisect_right
from copy import deepcopy
from difflib import SequenceMatcher
import hashlib
import json
import math
import statistics
import unicodedata

from .subtitle_recovery import RATE, alignment_anomalies, decode_pcm, encode_slice
from .asr_metadata import validated_metadata
from .editorial_numbers import numeric_tokens


VERSION = 1
PLANNER_VERSION = 2
_FILLERS = frozenset("啊呀嗯呃哦噢哎欸诶唉哈嘛吧呢呗")


class ReconciliationError(ValueError):
    def __init__(self, code, receipt=None):
        super().__init__(code)
        self.receipt = receipt or {}


def _letters(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold()
                   if unicodedata.category(c)[0] in "LN")


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _validated(value, duration, template=None):
    if not isinstance(value, dict) or not _number(value.get("duration")):
        raise ReconciliationError("reconciliation_result_invalid")
    if abs(value["duration"] - duration) > .25 or not 0 < duration <= 600:
        raise ReconciliationError("reconciliation_duration_mismatch")
    if template and any(value.get(k) != template.get(k) for k in ("model", "aligner", "timing_basis")):
        raise ReconciliationError("reconciliation_model_mismatch")
    text, words = value.get("text"), value.get("words")
    if not isinstance(text, str) or len(text) > 30000 or not isinstance(words, list) or len(words) > 20000:
        raise ReconciliationError("reconciliation_result_invalid")
    previous = 0.
    for word in words:
        if not isinstance(word, dict) or not isinstance(word.get("text"), str) or not _letters(word["text"]):
            raise ReconciliationError("reconciliation_word_invalid")
        a, b = word.get("start"), word.get("end")
        if not _number(a) or not _number(b) or not previous <= a <= b <= min(duration, value["duration"]):
            raise ReconciliationError("reconciliation_timing_invalid")
        previous = a
    if _letters(text) != _letters("".join(w["text"] for w in words)):
        raise ReconciliationError("reconciliation_text_incomplete")
    try:
        metadata = validated_metadata(value, min(duration, value["duration"]))
    except ValueError:
        raise ReconciliationError("reconciliation_metadata_invalid") from None
    return {**deepcopy(value), **metadata}


def _merged(intervals):
    output = []
    for a, b in sorted(intervals):
        if b <= a:
            continue
        if output and a <= output[-1][1]:
            output[-1][1] = max(output[-1][1], b)
        else:
            output.append([a, b])
    return output


def _subtract(intervals, covered):
    output = []
    for start, end in intervals:
        at = start
        for a, b in covered:
            if b <= at or a >= end:
                continue
            if a > at:
                output.append([at, min(a, end)])
            at = max(at, b)
            if at >= end:
                break
        if at < end:
            output.append([at, end])
    return output


def _draft_rows(earlier_captions, duration):
    if not isinstance(earlier_captions, list) or len(earlier_captions) > 20000:
        raise ReconciliationError("reconciliation_draft_invalid")
    rows, characters = [], 0
    for row in earlier_captions:
        if not isinstance(row, dict) or not isinstance(row.get("text"), str):
            raise ReconciliationError("reconciliation_draft_invalid")
        characters += len(row["text"])
        if characters > 30000:
            raise ReconciliationError("reconciliation_draft_invalid")
        a, b = row.get("start"), row.get("end")
        if not _number(a) or not _number(b) or not 0 <= a <= b <= duration + .25:
            raise ReconciliationError("reconciliation_draft_timing_invalid")
        if _letters(row["text"]) and b > a:
            rows.append({"start": a, "end": min(b, duration), "text": row["text"]})
    return rows


def _pieces(result):
    """Attach existing punctuation to words, retaining all transcript characters."""
    positions = []
    for i, c in enumerate(result["text"]):
        positions.extend([i] * len(_letters(c)))
    cursor, rows = 0, []
    for i, word in enumerate(result["words"]):
        finish = cursor + len(_letters(word["text"]))
        a = positions[cursor] if i else 0
        b = positions[finish] if finish < len(positions) else len(result["text"])
        rows.append(result["text"][a:b])
        cursor = finish
    return rows


def _safe_bounds(start, end, words, duration):
    # Expand, never truncate an existing aligned word at a replacement boundary.
    for _ in range(len(words) + 1):
        before = start, end
        for word in words:
            if word["start"] < start < word["end"]:
                start = word["start"]
            if word["start"] < end < word["end"]:
                end = word["end"]
        if before == (start, end):
            break
    return max(0., math.floor(start * RATE) / RATE), min(duration, math.ceil(end * RATE) / RATE)


def _possible_omission(draft_text, aligned_text, nearby_text):
    """Locate a substantial loss, without trusting the draft's missing words.

    Ordinary contained phrases can come from different ASR boundaries. Only
    a heavily shortened phrase or lost explicit number warrants re-listening;
    nearby aligned words prevent a small timing shift from looking like loss.
    """
    draft, aligned, nearby = map(_letters, (draft_text, aligned_text, nearby_text))
    if len(draft) < 6 or not aligned or len(aligned) >= len(draft) or draft in nearby:
        return False
    if aligned in draft:
        omitted = draft.replace(aligned, "", 1)
    else:
        edits = SequenceMatcher(None, draft, aligned, autojunk=False).get_opcodes()
        if any(kind not in {"equal", "delete"} for kind, *_ in edits):
            return False
        omitted = "".join(draft[a:b] for kind, a, b, _, _ in edits if kind == "delete")
    if not omitted or set(omitted) <= _FILLERS:
        return False
    if len(omitted) >= 4 and len(aligned) <= len(draft) * .4:
        return True
    # This only schedules audio review. A draft's number is never copied into
    # the candidate; both real audio windows still have to agree on the text.
    draft_numbers = {n for n in numeric_tokens(draft_text, claims=True) if n is not None}
    nearby_numbers = {n for n in numeric_tokens(nearby_text) if n is not None}
    return bool(draft_numbers - nearby_numbers)


def plan_reconciliation(result, earlier_captions, *, max_window_seconds=24):
    """Locate coverage gaps and substantial text differences, without judging truth.

    Coverage uses the same .8 second padding as publication validation. Pure
    punctuation/case/width changes, short filler words and ordinary contained
    partial phrases do not initiate re-listening. Substantial shortening and
    missing explicit numbers are locators even when a short suffix survives.
    """
    duration = result.get("duration") if isinstance(result, dict) else None
    if not _number(duration) or not 8 <= max_window_seconds <= 32:
        raise ReconciliationError("reconciliation_plan_invalid")
    result = _validated(result, duration)
    rows = _draft_rows(earlier_captions, duration)
    words = result["words"]
    original = _merged((r["start"], r["end"]) for r in rows)
    recognized = _merged((max(0., w["start"] - .8), min(duration, w["end"] + .8)) for w in words)
    issues = [{"start": a, "end": b, "reason": "coverage_gap"}
              for a, b in _subtract(original, recognized) if b - a >= 1.5]
    by_midpoint = sorted((.5 * (w["start"] + w["end"]), i) for i, w in enumerate(words))
    midpoints = [row[0] for row in by_midpoint]
    for row in rows:
        live = _letters(row["text"])
        indices = sorted(i for _, i in by_midpoint[bisect_left(midpoints, row["start"]):bisect_right(midpoints, row["end"])])
        aligned_text = "".join(words[i]["text"] for i in indices)
        aligned = _letters(aligned_text)
        nearby_indices = sorted(i for _, i in by_midpoint[
            bisect_left(midpoints, row["start"] - .8):bisect_right(midpoints, row["end"] + .8)])
        nearby_text = "".join(words[i]["text"] for i in nearby_indices)
        if _possible_omission(row["text"], aligned_text, nearby_text):
            issues.append({"start": row["start"], "end": row["end"], "reason": "possible_omission"})
            continue
        if (len(live) < 5 or len(aligned) < 4 or live in aligned or aligned in live
                or set(live) <= _FILLERS
                or SequenceMatcher(None, live, aligned, autojunk=False).ratio() >= .45):
            continue
        issues.append({"start": row["start"], "end": row["end"], "reason": "text_disagreement"})
    # Coverage first; chronologically ordered text conflicts follow. The plan
    # is bounded to avoid adversarial draft size driving quadratic work.
    issues_truncated = len(issues) > 100
    issues = sorted(issues, key=lambda r: (r["reason"] != "coverage_gap", r["start"]))[:100]
    windows, deferred = [], []
    if issues_truncated:
        deferred.append({"start": 0., "end": duration, "reason": "reconciliation_issue_limit_reached"})
    for issue in issues:
        a, b = _safe_bounds(max(0., issue["start"] - 1), min(duration, issue["end"] + 1), words, duration)
        # Leave room for a genuinely different, context-expanded confirmation.
        if b - a > max_window_seconds - 4:
            deferred.append({**issue, "reason": "region_exceeds_relisten_limit", "trigger": issue["reason"]})
            continue
        duplicate = next((w for w in windows if w["start"] <= a and b <= w["end"]), None)
        if duplicate:
            duplicate["issues"].append(issue)
            continue
        # Merge overlapping reasons into one coherent audio review. Never apply
        # partially overlapping patches to the same transcript in one pass.
        overlaps = [i for i, w in enumerate(windows) if a < w["end"] and b > w["start"]]
        if overlaps:
            merged_a = min(a, *(windows[i]["start"] for i in overlaps))
            merged_b = max(b, *(windows[i]["end"] for i in overlaps))
            if merged_b - merged_a > max_window_seconds - 4:
                deferred.append({**issue, "reason": "overlapping_relisten_region", "trigger": issue["reason"]})
                continue
            merged_issues = [entry for i in overlaps for entry in windows[i]["issues"]] + [issue]
            position = min(overlaps)
            windows = [w for i, w in enumerate(windows) if i not in overlaps]
            windows.insert(position, {"start": merged_a, "end": merged_b, "issues": merged_issues})
            continue
        windows.append({"start": a, "end": b, "issues": [issue]})
    return {"version": VERSION, "planner_version": PLANNER_VERSION, "duration": duration, "issues": issues,
            "windows": windows, "deferred": deferred, "issues_truncated": issues_truncated,
            "earlier_draft_role": "unverified_locator_not_ground_truth"}


def _selected(result, start, end, *, offset=0):
    pieces = _pieces(result)
    words, text = [], []
    for word, fragment in zip(result["words"], pieces):
        a, b = word["start"] + offset, word["end"] + offset
        if (a + b) / 2 < start or (a + b) / 2 > end:
            continue
        if a < start - .08 or b > end + .08:
            raise ReconciliationError("confirmation_word_crosses_region_boundary")
        words.append({**word, "start": a, "end": b})
        text.append(fragment)
    return words, "".join(text)


def _time_agrees(first, second):
    def positions(words):
        return [(.5 * (w["start"] + w["end"])) for w in words for _ in _letters(w["text"])]
    a, b = positions(first), positions(second)
    if not a or len(a) != len(b):
        return False
    differences = sorted(abs(x - y) for x, y in zip(a, b))
    return statistics.median(differences) <= .4 and differences[min(len(differences) - 1, int(len(differences) * .9))] <= .8


def _splice(original, fresh, start, end):
    original_pieces = _pieces(original)
    prefix, suffix, prefix_text, suffix_text = [], [], [], []
    for word, fragment in zip(original["words"], original_pieces):
        if word["end"] <= start and word["start"] < start:
            prefix.append(word); prefix_text.append(fragment)
        elif word["start"] >= end:
            suffix.append(word); suffix_text.append(fragment)
        elif word["start"] < start or word["end"] > end:
            raise ReconciliationError("replacement_crosses_preserved_word")
    replacements = [{**word, "start": word["start"] + start, "end": word["end"] + start}
                    for word in fresh["words"]]
    inserted = _letters(fresh["text"])
    # A misaligned copy just outside this window needs a larger audio review;
    # inserting its freshly heard duplicate here would falsely inflate coverage.
    if len(inserted) >= 4:
        nearby = _letters("".join(w["text"] for w in prefix if w["end"] >= start - 4))
        following = _letters("".join(w["text"] for w in suffix if w["start"] <= end + 4))
        if inserted in nearby or inserted in following:
            raise ReconciliationError("replacement_would_duplicate_neighbor")
    candidate = {**deepcopy(original), "text": "".join(prefix_text) + fresh["text"] + "".join(suffix_text),
                 "words": deepcopy(prefix) + replacements + deepcopy(suffix)}
    # Old language-segment text cannot safely be sliced proportionally. Keep
    # exact per-window metadata in the receipt and explicitly invalidate this
    # derived full-clip annotation instead of leaving a stale relative clock.
    if "language_segments" in candidate:
        candidate.pop("language_segments")
        candidate["language_segments_status"] = "not_available_after_local_reconciliation"
    if "language" in candidate or "language" in fresh:
        candidate["language"] = "unknown"
    # VAD intervals are acoustic observations independent of the textual edit;
    # preserve the original full-clip intervals. Do not substitute window times.
    if fresh.get("language_policy") == "auto" and original.get("language_policy") == "auto":
        candidate["language_policy"] = "auto"
    return _validated(candidate, original["duration"], original)


async def reconcile_audio(wav_bytes, result, earlier_captions, request_window, *,
                          context="", max_requests=4, max_audio_seconds=64,
                          max_window_seconds=24):
    """Return (candidate, receipt); unresolved regions do not erase valid edits.

    Each region costs two requests, including the expanded confirmation. Every
    request consumes the shared count/audio budget, even on failure. ASR gets
    identity context only; neither transcript is inserted into its prompt.
    Empty ASR responses cannot prove that the older draft contained no speech.
    """
    if type(max_requests) is not int or not 0 <= max_requests <= 8 or not _number(max_audio_seconds) or not 0 <= max_audio_seconds <= 128:
        raise ReconciliationError("reconciliation_budget_invalid")
    pcm, frames = decode_pcm(wav_bytes)
    audio_duration = frames / RATE
    candidate = _validated(result, audio_duration)
    # The PCM sample clock is authoritative for request boundaries. ASR may
    # report a rounded duration within its accepted .25 second tolerance.
    candidate["duration"] = audio_duration
    plan = plan_reconciliation(candidate, earlier_captions, max_window_seconds=max_window_seconds)
    digest = lambda obj: hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    receipt = {"version": VERSION, "planner_version": PLANNER_VERSION, "method": "two_window_audio_reconciliation",
               "audio_sha256": hashlib.sha256(wav_bytes).hexdigest(), "source_clock": "clip_relative_seconds",
               "original_result_sha256": digest(result), "earlier_draft_role": plan["earlier_draft_role"],
               "plan": plan, "attempts": [], "windows": [], "resolved": [],
               "unresolved": deepcopy(plan["deferred"]), "budget": {"max_requests": max_requests,
                    "max_audio_seconds": max_audio_seconds, "requests_used": 0, "audio_seconds_used": 0.},
               "publication_approval": False, "status": "not_needed"}
    for window in plan["windows"]:
        a, b = window["start"], window["end"]
        confirm_a, confirm_b = max(0., a - 2), min(audio_duration, b + 2)
        confirm_a, confirm_b = math.floor(confirm_a * RATE) / RATE, math.floor(confirm_b * RATE) / RATE
        row = {"start": a, "end": b, "issues": deepcopy(window["issues"]), "status": "unresolved"}
        receipt["windows"].append(row)
        needed = b - a + confirm_b - confirm_a
        if receipt["budget"]["requests_used"] + 2 > max_requests or receipt["budget"]["audio_seconds_used"] + needed > max_audio_seconds + 1e-6:
            row["reason"] = "relisten_budget_exhausted"
        elif (confirm_a, confirm_b) == (a, b):
            row["reason"] = "confirmation_window_not_distinct"
        elif confirm_b - confirm_a > max_window_seconds + 1e-6:
            row["reason"] = "confirmation_window_too_long"
        else:
            outputs = []
            try:
                for x, y, label in ((a, b, "primary"), (confirm_a, confirm_b, "confirmation")):
                    first, last = round(x * RATE), round(y * RATE)
                    raw = encode_slice(pcm, first, last); span = (last - first) / RATE
                    attempt = {"start": first / RATE, "end": last / RATE, "kind": label,
                               "audio_sha256": hashlib.sha256(raw).hexdigest(), "result_clock": "window_relative_seconds"}
                    receipt["attempts"].append(attempt)
                    receipt["budget"]["requests_used"] += 1
                    receipt["budget"]["audio_seconds_used"] += span
                    try:
                        fresh = _validated(await request_window(raw, context, span), span, result)
                        if result.get("language_policy") == "auto" and fresh.get("language_policy") != "auto":
                            raise ReconciliationError("relisten_language_policy_mismatch")
                        if alignment_anomalies(fresh):
                            raise ReconciliationError("relisten_alignment_suspect")
                        attempt.update(status="complete", result=deepcopy(fresh))
                        outputs.append(fresh)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        reason = str(exc) if isinstance(exc, ReconciliationError) else "relisten_request_failed"
                        attempt.update(status="failed", reason=reason)
                        raise ReconciliationError(reason) from None
                primary, confirmation = outputs
                first_words, first_text = _selected(primary, a, b, offset=a)
                second_words, second_text = _selected(confirmation, a, b, offset=confirm_a)
                if not first_words or not second_words:
                    raise ReconciliationError("empty_relisten_does_not_disprove_speech")
                if _letters(first_text) != _letters(second_text):
                    raise ReconciliationError("relisten_text_disagreement")
                if not _time_agrees(first_words, second_words):
                    raise ReconciliationError("relisten_timing_disagreement")
                before_words, before_text = _selected(candidate, a, b)
                if _letters(before_text) == _letters(first_text) and _time_agrees(before_words, first_words):
                    row.update(status="resolved", reason="original_supported_by_two_audio_windows", action="kept_original")
                else:
                    changed = _splice(candidate, primary, a, b)
                    if alignment_anomalies(changed):
                        raise ReconciliationError("candidate_alignment_suspect")
                    row.update(status="resolved", reason="two_audio_windows_agree", action="replaced_from_audio",
                               before_text=before_text, after_text=first_text,
                               before_words=before_words, after_words=first_words)
                    candidate = changed
            except asyncio.CancelledError:
                raise
            except ReconciliationError as exc:
                row["reason"] = str(exc)
        target = receipt["resolved"] if row["status"] == "resolved" else receipt["unresolved"]
        target.append({"start": a, "end": b, "reason": row["reason"]})
    receipt["budget"]["audio_seconds_used"] = round(receipt["budget"]["audio_seconds_used"], 6)
    receipt["candidate_result_sha256"] = digest(candidate)
    if receipt["unresolved"]:
        receipt["status"] = "partial" if receipt["resolved"] else "unresolved"
    elif receipt["resolved"]:
        receipt["status"] = "candidate_requires_integrity_and_editorial_review"
    return candidate, receipt
