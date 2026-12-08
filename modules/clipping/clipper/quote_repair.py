"""Diagnose evidence citations and repair only provable missing cue numbers.

This module does not approve a clip, alter an utterance or perform model calls.
Every repaired candidate still needs the complete editorial/media validators.
The existing strict quote checker is supplied by the caller and remains the
authority: no punctuation normalization, word correction or gap relaxation is
used to make a quote pass.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from copy import deepcopy
import math


MAX_CAPTIONS = 10000
MAX_QUOTE = 16000
MAX_TEXT = 1_000_000


def _valid_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _valid_rows(captions):
    if not isinstance(captions, list) or not 0 < len(captions) <= MAX_CAPTIONS:
        return None
    result, previous, total = [], -1, 0
    for row in captions:
        if not isinstance(row, dict):
            return None
        cue_id, text = row.get("id"), row.get("text")
        if type(cue_id) is not int or cue_id <= previous or not isinstance(text, str) or not text:
            return None
        total += len(text)
        if total > MAX_TEXT:
            return None
        result.append(row)
        previous = cue_id
    return result


def _adjacent(previous, row):
    times = previous.get("start"), previous.get("end"), row.get("start"), row.get("end")
    if row["id"] != previous["id"] + 1 or not all(_valid_number(value) for value in times):
        return False
    a, b, c, d = times
    return 0 <= a <= b <= c <= d and c - b <= 2.0


def _runs(rows, *, keep_timing=True):
    run = []
    for row in rows:
        adjacent = not run or (_adjacent(run[-1], row) if keep_timing else row["id"] == run[-1]["id"] + 1)
        if not adjacent:
            yield run
            run = []
        run.append(row)
    if run:
        yield run


def _matching_spans(quote, runs):
    """Return distinct cue spans; stop after two to bound ambiguous matches."""
    spans = set()
    for run in runs:
        for separator in ("", " ", "\n"):
            starts, ends, position = [], [], 0
            for row in run:
                starts.append(position)
                position += len(row["text"])
                ends.append(position)
                position += len(separator)
            text = separator.join(row["text"] for row in run)
            found = text.find(quote)
            while found >= 0:
                first = bisect_right(ends, found)
                last = bisect_left(starts, found + len(quote)) - 1
                if first <= last:
                    spans.add(tuple(row["id"] for row in run[first:last + 1]))
                    if len(spans) > 1:
                        return sorted(spans)
                found = text.find(quote, found + 1)
    return sorted(spans)


def _passes(checker, ids, quote, captions):
    try:
        return checker(ids, quote, captions) is not False
    except (ValueError, TypeError, KeyError, IndexError):
        return False


def diagnose_quote(ids, quote, captions, quote_checker):
    """Explain a citation failure without changing its quoted text or policy.

    ``added_caption_ids`` is present only when the unchanged exact quote has one
    continuous match that overlaps the original cited cues, and adding the
    missing numbers satisfies the caller's strict checker. The output
    is metadata, never editorial approval.
    """
    receipt = {"version": 1, "status": "unrepairable", "reason": "invalid_quote_metadata"}
    rows = _valid_rows(captions)
    if (rows is None or not isinstance(ids, list) or not ids or len(ids) > MAX_CAPTIONS
            or any(type(value) is not int for value in ids) or len(ids) != len(set(ids))
            or not isinstance(quote, str) or len(quote.strip()) < 2 or len(quote) > MAX_QUOTE):
        return receipt
    lookup = {row["id"]: row for row in rows}
    if any(cue_id not in lookup for cue_id in ids):
        return receipt
    if _passes(quote_checker, ids, quote, rows):
        return {"version": 1, "status": "valid", "reason": "strict_quote_check_passed"}
    if ids != sorted(ids):
        return {**receipt, "reason": "reordered_caption_ids"}
    spans = _matching_spans(quote, _runs(rows))
    if len(spans) > 1:
        return {**receipt, "reason": "ambiguous_exact_quote"}
    if len(spans) == 1:
        span = spans[0]
        if not set(span).intersection(ids):
            return {**receipt, "reason": "quote_does_not_overlap_cited_captions"}
        added = sorted(set(span) - set(ids))
        candidate_ids = sorted(set(ids) | set(span))
        if added and _passes(quote_checker, candidate_ids, quote, rows):
            reason = ("missing_interior_caption_ids" if span[0] in ids and span[-1] in ids
                      else "missing_boundary_caption_ids")
            return {"version": 1, "status": "repairable", "reason": reason,
                    "added_caption_ids": added, "caption_ids": candidate_ids,
                    "matched_caption_ids": list(span)}
        return {**receipt, "reason": "strict_checker_rejected_exact_match"}
    if _matching_spans(quote, _runs(rows, keep_timing=False)):
        return {**receipt, "reason": "quote_crosses_timeline_gap"}
    cited = [lookup[cue_id] for cue_id in ids]
    if _matching_spans(quote, [cited]):
        return {**receipt, "reason": "quote_skips_intervening_captions"}
    return {**receipt, "reason": "quote_not_verbatim"}


def repair_missing_caption_ids(result, captions, quote_checker):
    """Copy a model result and fill only proven omitted caption IDs.

    Never promotes ``ready:false`` or fabricates a missing decision. The caller
    must persist the receipt and run its ordinary complete validation afterward.
    """
    candidate = deepcopy(result)
    if not isinstance(result, dict) or result.get("ready") is not True:
        return candidate, {"version": 1, "status": "unchanged", "reason": "editorial_not_ready"}
    receipt = diagnose_quote(result.get("caption_ids"), result.get("evidence_quote"), captions, quote_checker)
    if receipt["status"] == "repairable":
        candidate["caption_ids"] = list(receipt["caption_ids"])
        receipt = {**receipt, "status": "repaired"}
    return candidate, receipt


def quote_repair_feedback(result, captions, quote_checker):
    """A small feedback object for one bounded model correction attempt.

    Quotes with omitted speech/long gaps require a newly selected truthful quote
    and a fresh full validation; this helper never chooses a substitute for the
    model and does not authorize retries by itself.
    """
    result = result if isinstance(result, dict) else {}
    diagnosis = diagnose_quote(result.get("caption_ids"), result.get("evidence_quote"), captions, quote_checker)
    return {
        "error": "editorial_evidence_invalid", "diagnosis": diagnosis["reason"],
        "instruction": (
            "重新检查完整字幕与画面，返回完整审稿JSON。evidence_quote只选一段逐字原话，"
            "并填写覆盖它的全部caption_ids；不得省略中间说过的话、拼接跨长停顿的句子或改字。"
            "短引语可以只覆盖标题其中一个事实，caption_ids可同时列支持其他事实的非相邻真实字幕id。"
            "不要求标题所有事实都出现在同一段连续引语里，也不要把它们拼成一句引语。"
            "引语格式失误不等于内容没有事实依据，应把引用格式与标题/内容的事实核验分开判断。"
            "无法找到真实证据或内容仍不合格时，ready必须为false。"
        ),
        "requires_complete_validation": True,
    }
