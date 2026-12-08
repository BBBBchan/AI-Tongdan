"""Bounded audio re-listening for suspicious forced alignment.

The original transcript is never used as a recognition prompt or as replacement
text. Every replacement word comes from a fresh request for an exact PCM slice,
and its timestamp is translated by that slice's real sample offset. A candidate
still requires speech-coverage and editorial review before publication.
"""
from __future__ import annotations

from array import array
import asyncio
from copy import deepcopy
import hashlib
import io
import json
import math
import sys
import unicodedata
import wave

from .asr_metadata import compose_window_metadata, validated_metadata


RATE = 16000
VERSION = 1
MAX_SECONDS = 600


class RecoveryError(ValueError):
    def __init__(self, code, report=None):
        super().__init__(code)
        self.report = report or {}


def _letters(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold()
                   if unicodedata.category(c)[0] in "LN")


def alignment_anomalies(result):
    """Return timing suspicions, not a claim that the spoken words are wrong.

    Isolated zero-duration words cannot be made visible by stretching them over
    silence. A short token held for many seconds also warrants another listen;
    it can be legitimate in singing, so this is not a deletion instruction.
    """
    words = result.get("words", [])
    issues = []
    previous_positive, next_positive = [], [None] * len(words)
    previous = None
    for i, word in enumerate(words):
        previous_positive.append(previous)
        if word["end"] > word["start"]:
            previous = i
    following = None
    for i in range(len(words) - 1, -1, -1):
        next_positive[i] = following
        if words[i]["end"] > words[i]["start"]:
            following = i
    for i, word in enumerate(words):
        start, end = word["start"], word["end"]
        size = len(_letters(word["text"]))
        if size <= 4 and end - start >= 8.0:
            issues.append({"code": "stretched_token", "word_index": i,
                           "start": start, "end": end, "characters": size})
        if end == start:
            neighbors = [words[j] for j in (previous_positive[i], next_positive[i]) if j is not None]
            nearby = any(row["start"] - 2.000001 <= start <= row["end"] + 2.000001
                         and max(row["end"], start) - min(row["start"], start) <= 6.000001
                         for row in neighbors)
            if not nearby:
                issues.append({"code": "isolated_zero_duration_token", "word_index": i,
                               "start": start, "end": end})
    # Caption generation keeps overlapping words in one indivisible interval.
    # Individually short words can therefore form an arbitrarily long cue.
    # Track the accumulated end (not just the preceding word's end), including
    # permitted quantized neighbors, without modifying any original timestamp.
    chain = None
    for i, word in enumerate(words):
        start, end = word["start"], word["end"]
        joins = chain is not None and (start < chain["end"] or
            ((start == end or chain["start"] == chain["end"])
             and start - chain["end"] <= 2.000001
             and max(end, chain["end"]) - chain["start"] <= 6.000001))
        if joins:
            chain["end"] = max(chain["end"], end)
            chain["last_word_index"] = i
        else:
            if chain and chain["last_word_index"] > chain["word_index"] and chain["end"] - chain["start"] > 6.000001:
                issues.append({"code": "overlong_overlap_chain", **chain})
            chain = {"word_index": i, "last_word_index": i, "start": start, "end": end}
    if chain and chain["last_word_index"] > chain["word_index"] and chain["end"] - chain["start"] > 6.000001:
        issues.append({"code": "overlong_overlap_chain", **chain})
    return issues


def decode_pcm(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_SECONDS * RATE * 2 + 65536:
        raise RecoveryError("recovery_audio_invalid")
    try:
        with wave.open(io.BytesIO(raw), "rb") as reader:
            if (reader.getnchannels(), reader.getframerate(), reader.getsampwidth(), reader.getcomptype()) != (1, RATE, 2, "NONE"):
                raise RecoveryError("recovery_audio_invalid")
            frames = reader.getnframes()
            if not RATE / 5 <= frames <= MAX_SECONDS * RATE:
                raise RecoveryError("recovery_audio_invalid")
            pcm = reader.readframes(frames)
            if len(pcm) != frames * 2:
                raise RecoveryError("recovery_audio_invalid")
    except (wave.Error, EOFError):
        raise RecoveryError("recovery_audio_invalid") from None
    return pcm, frames


def encode_slice(pcm, start_frame, end_frame):
    output = io.BytesIO()
    with wave.open(output, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(RATE)
        writer.writeframes(pcm[start_frame * 2:end_frame * 2])
    return output.getvalue()


def plan_windows(pcm, *, window_seconds=16):
    """Cover every sample once, preferring a quiet cut near each bounded target.

    Quietness only selects a cut; it does not authorize deleting quiet audio or
    certify a speech boundary. The final candidate must pass coverage checks.
    """
    if not 8 <= window_seconds <= 24:
        raise RecoveryError("recovery_window_invalid")
    frames = len(pcm) // 2
    samples = array("h", pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    step, half_width = round(.08 * RATE), round(.12 * RATE)
    target_size, search = round(window_seconds * RATE), round(3 * RATE)
    windows, start = [], 0
    while frames - start > target_size + search:
        target = start + target_size
        candidates = range(target - search, target + search + 1, step)
        def score(at):
            chunk = samples[max(0, at - half_width):min(frames, at + half_width)]
            energy = sum(value * value for value in chunk) / max(1, len(chunk))
            return energy, abs(at - target)
        end = min(candidates, key=score)
        windows.append((start, end))
        start = end
    windows.append((start, frames))
    return windows


def _validated(value, duration, template):
    if not isinstance(value, dict) or any(value.get(key) != template.get(key)
            for key in ("model", "aligner", "timing_basis")):
        raise RecoveryError("recovery_model_mismatch")
    reported = value.get("duration")
    if type(reported) not in (float, int) or not math.isfinite(reported) or abs(reported - duration) > .25:
        raise RecoveryError("recovery_duration_mismatch")
    words, text = value.get("words"), value.get("text")
    if not isinstance(words, list) or len(words) > 20000 or not isinstance(text, str) or len(text) > 30000:
        raise RecoveryError("recovery_response_invalid")
    previous = 0.0
    for word in words:
        if not isinstance(word, dict) or not isinstance(word.get("text"), str) or not _letters(word["text"]):
            raise RecoveryError("recovery_response_invalid")
        start, end = word.get("start"), word.get("end")
        if (type(start) not in (int, float) or type(end) not in (int, float)
                or not math.isfinite(start + end) or not previous <= start <= end <= duration):
            raise RecoveryError("recovery_timing_invalid")
        previous = start
    if _letters(text) != _letters("".join(w["text"] for w in words)):
        raise RecoveryError("recovery_transcript_incomplete")
    try:
        metadata = validated_metadata(value, duration)
    except (ValueError, TypeError):
        raise RecoveryError("recovery_metadata_invalid") from None
    return {**metadata, **{key: deepcopy(value[key]) for key in ("text", "words", "model", "aligner", "timing_basis", "duration")}}


def _unique_word_span(words, text):
    needle = _letters(text)
    if len(needle) < 2:
        raise RecoveryError("recovery_span_too_short")
    joined, boundaries = "", [0]
    for word in words:
        joined += _letters(word["text"])
        boundaries.append(len(joined))
    matches, at = [], joined.find(needle)
    while at >= 0:
        finish = at + len(needle)
        if at in boundaries and finish in boundaries:
            matches.append((boundaries.index(at), boundaries.index(finish)))
        at = joined.find(needle, at + 1)
    if len(matches) != 1:
        raise RecoveryError("recovery_span_not_unique")
    return matches[0]


def retime_matching_span(original_result, window_result, *, text, source_start,
                         source_end, audio_sha256):
    """Retime a uniquely matching whole-word span from newly recognized audio.

    Both recordings must contain exactly the same normalized text, and the new
    timing must fit between the preserved neighboring words. Recognition input
    is supplied separately; the original text must not be used to prompt it.
    The full transcript string is preserved byte-for-byte. The returned receipt
    records old/new words, the exact audio window and its hash for later review.
    """
    duration = original_result["duration"]
    original = _validated(original_result, duration, original_result)
    if (type(source_start) not in (int, float) or type(source_end) not in (int, float)
            or not math.isfinite(source_start + source_end)
            or not 0 <= source_start < source_end <= duration
            or any(abs(t * RATE - round(t * RATE)) > 1e-5 for t in (source_start, source_end))):
        raise RecoveryError("recovery_window_invalid")
    if not isinstance(audio_sha256, str) or len(audio_sha256) != 64 or any(c not in "0123456789abcdef" for c in audio_sha256):
        raise RecoveryError("recovery_audio_hash_required")
    window = _validated(window_result, source_end - source_start, original)
    a, b = _unique_word_span(original["words"], text)
    x, y = _unique_word_span(window["words"], text)
    replacement = [{**word, "start": word["start"] + source_start,
                    "end": word["end"] + source_start} for word in window["words"][x:y]]
    if ((a and replacement[0]["start"] < original["words"][a - 1]["end"] - 1e-7)
            or (b < len(original["words"]) and replacement[-1]["end"] > original["words"][b]["start"] + 1e-7)):
        raise RecoveryError("recovery_span_crosses_preserved_neighbor")
    candidate = {**original, "words": original["words"][:a] + replacement + original["words"][b:]}
    candidate = _validated(candidate, duration, original)
    if candidate["text"] != original["text"]:
        raise RecoveryError("recovery_transcript_changed")
    digest = lambda value: hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    receipt = {"version": VERSION, "method": "unique_same_text_audio_retiming",
               "text": text, "source_start": source_start, "source_end": source_end,
               "audio_sha256": audio_sha256, "before_words": original["words"][a:b],
               "after_words": replacement, "original_result_sha256": digest(original),
               "candidate_result_sha256": digest(candidate),
               "full_text_unchanged": True, "status": "candidate_requires_integrity_and_editorial_review"}
    return candidate, receipt


async def recover_alignment(wav_bytes, original_result, request_window, *,
                            context="", window_seconds=16, force=False):
    """Return a new candidate and auditable window results, without writing files.

    request_window(raw_wav, identity_context, duration) is called sequentially.
    It owns authentication/timeouts and must return the strong ASR response.
    At most one full short-window pass is attempted; no recursive retry occurs.
    The caller must archive the old result and run its usual integrity/review
    gates. RecoveryError.report preserves completed windows on failure.
    """
    pcm, frames = decode_pcm(wav_bytes)
    duration = frames / RATE
    original = _validated(original_result, duration, original_result)
    before = alignment_anomalies(original)
    report = {"version": VERSION, "method": "sample_exact_short_window_relisten",
              "audio_sha256": hashlib.sha256(wav_bytes).hexdigest(),
              "source_clock": "clip_relative_seconds", "window_seconds": window_seconds,
              "before_anomalies": before, "windows": [], "status": "not_needed"}
    if not force and not before:
        return original, report
    plan = await asyncio.to_thread(plan_windows, pcm, window_seconds=window_seconds)
    combined = {key: original[key] for key in ("model", "aligner", "timing_basis")}
    combined.update(text="", words=[], duration=duration)
    try:
        for start, end in plan:
            raw = encode_slice(pcm, start, end)
            span = (end - start) / RATE
            value = _validated(await request_window(raw, context, span), span, original)
            row = {"start_frame": start, "end_frame": end, "start": start / RATE,
                   "end": end / RATE, "audio_sha256": hashlib.sha256(raw).hexdigest(),
                   "result": value}
            report["windows"].append(row)
            combined["text"] += value["text"]
            combined["words"].extend({**word, "start": min(duration, word["start"] + start / RATE),
                                      "end": min(duration, word["end"] + start / RATE)} for word in value["words"])
        combined.update(compose_window_metadata([(row["start"], row["result"]) for row in report["windows"]], duration))
        combined = _validated(combined, duration, original)
        report["after_anomalies"] = alignment_anomalies(combined)
        if report["after_anomalies"]:
            raise RecoveryError("recovery_alignment_still_suspicious")
        if original["words"] and not combined["words"]:
            raise RecoveryError("recovery_empty_transcript")
        report["status"] = "candidate_requires_integrity_and_editorial_review"
        return combined, report
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        code = str(exc) if isinstance(exc, RecoveryError) else "recovery_request_failed"
        report.update(status="failed", reason=code)
        raise RecoveryError(code, report) from None
