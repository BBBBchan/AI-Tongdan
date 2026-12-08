"""Re-listen to the exact rendered audio; keep evidence and live ASR untouched."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
from pathlib import Path
import re
import unicodedata
from urllib.parse import urlsplit
import wave

import httpx

from .asr_metadata import validated_metadata


REVIEW_VERSION = 3
MODEL = "Qwen3-ASR-1.7B"
ALIGNER = "Qwen3-ForcedAligner-0.6B"
MAX_SECONDS = 600
MAX_WAV_BYTES = MAX_SECONDS * 16000 * 2 + 65536
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_TEXT = 30000
MAX_WORDS = 20000
MAX_ERROR_BYTES = 4096
RECOVERABLE_INFERENCE_ERRORS = frozenset({
    "offline_alignment_language_unsupported", "offline_transcription_failed",
})


class ReviewError(ValueError):
    """Only fixed, non-sensitive reason codes may leave this module."""


def identity_context(source):
    """Use platform identity only, never a title, transcript or generated summary."""
    room = source.get("room") if isinstance(source.get("room"), dict) else {}
    name = room.get("uname") or source.get("streamer") or ""
    if not isinstance(name, str):
        name = ""
    name = "".join(c for c in name[:80] if c.isalnum() or c in " _-·").strip()
    return ("B站直播。" + (f"主播名：{name}。" if name else ""))[:2000]


def _normalized(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold()
                   if unicodedata.category(c)[0] in "LN")


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ReviewError("invalid_word_timing")
    return float(value)


def validate_response(value, duration):
    if not isinstance(value, dict):
        raise ReviewError("invalid_response")
    if value.get("model") != MODEL or value.get("aligner") != ALIGNER:
        raise ReviewError("unexpected_model")
    if value.get("timing_basis") != "forced_alignment":
        raise ReviewError("missing_forced_alignment")
    reported_duration = _number(value.get("duration"))
    if not 0 < reported_duration <= MAX_SECONDS or abs(reported_duration - duration) > .25:
        raise ReviewError("audio_duration_mismatch")
    try:
        acoustic = validated_metadata(value, reported_duration)
    except (ValueError, TypeError):
        raise ReviewError("invalid_acoustic_metadata") from None
    text, words = value.get("text"), value.get("words")
    if not isinstance(text, str) or len(text) > MAX_TEXT or not isinstance(words, list) or len(words) > MAX_WORDS:
        raise ReviewError("invalid_transcript")
    if not words:
        if _normalized(text):
            raise ReviewError("missing_word_alignment")
        return {**acoustic, "text": "", "words": [], "duration": reported_duration,
                "model": MODEL, "aligner": ALIGNER, "timing_basis": "forced_alignment"}
    clean, previous = [], 0.
    for word in words:
        if not isinstance(word, dict) or not isinstance(word.get("text"), str):
            raise ReviewError("invalid_word_text")
        token = word["text"].strip()
        if not token or len(token) > 1000 or not _normalized(token):
            raise ReviewError("invalid_word_text")
        start, end = _number(word.get("start")), _number(word.get("end"))
        limit = min(duration, reported_duration)
        # Adding a VAD offset can place an exact endpoint one binary float
        # beyond the PCM duration. Permit only representational noise, far
        # below one sample; never stretch a genuinely out-of-range word.
        tolerance = 4 * math.ulp(limit)
        if limit < start <= limit + tolerance:
            start = limit
        if limit < end <= limit + tolerance:
            end = limit
        if start < previous or not 0 <= start <= end <= limit:
            raise ReviewError("invalid_word_timing")
        clean.append({"start": start, "end": end, "text": token})
        previous = start
    if not any(word["end"] > word["start"] for word in clean):
        raise ReviewError("zero_duration_alignment")
    if _normalized("".join(word["text"] for word in clean)) != _normalized(text):
        raise ReviewError("word_text_mismatch")
    return {**acoustic, "text": text, "words": clean, "duration": reported_duration,
            "model": MODEL, "aligner": ALIGNER, "timing_basis": "forced_alignment"}


def _punctuated_words(result):
    """Restore ASR punctuation around aligned words without inventing timestamps."""
    text = result["text"]
    positions = []
    for index, char in enumerate(text):
        positions.extend([index] * len(_normalized(char)))
    cursor, output = 0, []
    for index, word in enumerate(result["words"]):
        next_cursor = cursor + len(_normalized(word["text"]))
        start = positions[cursor] if index else 0
        end = positions[next_cursor] if next_cursor < len(positions) else len(text)
        output.append({**word, "text": text[start:end]})
        cursor = next_cursor
    return output


def alignment_issues(result, captions=None):
    """Find timing shapes that need re-listening, without declaring words false."""
    from bisect import bisect_left, bisect_right
    from .subtitle_recovery import alignment_anomalies
    issues = alignment_anomalies(result)
    words = result.get("words", [])
    starts = [word["start"] for word in words]
    for index, cue in enumerate(captions or []):
        start, end = cue["start"], cue["end"]
        if len(_normalized(cue.get("text", ""))) <= 4 and end - start >= 8:
            issues.append({"code": "stretched_caption", "caption_index": index,
                           "start": start, "end": end})
        inside = words[bisect_left(starts, start - .001):bisect_right(starts, end + .001)]
        if any(b["start"] - a["end"] >= 3 for a, b in zip(inside, inside[1:])):
            issues.append({"code": "caption_crosses_speech_gap", "caption_index": index,
                           "start": start, "end": end})
        if len(issues) >= 100:
            break
    return issues


def caption_events(result, anchor_start, line_limit):
    """Cue boundaries always come from first/last aligned words, never ratios."""
    # Forced-aligner quantization can produce zero-duration and overlapping
    # tokens. Keep those inseparable neighbors in a single true time interval.
    issues = {issue["code"] for issue in alignment_issues(result)}
    if "isolated_zero_duration_token" in issues:
        raise ReviewError("isolated_zero_duration_alignment")
    if "overlong_overlap_chain" in issues:
        raise ReviewError("caption_alignment_suspect")
    units = []
    for word in _punctuated_words(result):
        if units and (word["start"] < units[-1]["end"] or
                      ((word["start"] == word["end"] or units[-1]["start"] == units[-1]["end"])
                       and word["start"] - units[-1]["end"] <= 2.000001
                       and max(word["end"], units[-1]["end"]) - units[-1]["start"] <= 6)):
            units[-1]["end"] = max(units[-1]["end"], word["end"])
            units[-1]["text"] += word["text"]
        else:
            units.append(dict(word))
    if any(word["end"] <= word["start"] for word in units):
        raise ReviewError("isolated_zero_duration_alignment")
    groups, current = [], []
    for word in units:
        if current and (word["start"] - current[-1]["end"] >= .45
                        or len("".join(w["text"] for w in current)) + len(word["text"]) > line_limit
                        or word["end"] - current[0]["start"] > 6):
            groups.append(current)
            current = []
        current.append(word)
        if re.search(r"[，。！？；：,.!?;:][\s\"'”’）)]*$", word["text"]):
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return [{"id": f"subtitle_review_{index:05}", "kind": "transcript",
             "start": anchor_start + words[0]["start"], "end": anchor_start + words[-1]["end"],
             "text": "".join(word["text"] for word in words).strip(),
             "data": {"timing_basis": "forced_alignment", "speaker": "unknown", "model": MODEL}}
            for index, words in enumerate(groups)]


def _comparison(events, anchor):
    rows, remaining = [], MAX_TEXT
    for event in events:
        if (event.get("kind") not in {"transcript", "audio_segment"}
                or event.get("start", -1) < anchor["start"] - .08
                or event.get("end", math.inf) > anchor["end"] + .08):
            continue
        text = str(event.get("text") or "")
        if len(text) > remaining or len(rows) >= MAX_WORDS:
            return rows, True
        remaining -= len(text)
        rows.append({"start": max(0, event["start"] - anchor["start"]),
                     "end": min(anchor["end"] - anchor["start"], event["end"] - anchor["start"]),
                     "text": text})
    return rows, False


def _read_wav(path, expected_duration):
    if path.stat().st_size > MAX_WAV_BYTES:
        raise ReviewError("audio_too_large")
    try:
        with wave.open(str(path), "rb") as wav:
            if (wav.getnchannels(), wav.getframerate(), wav.getsampwidth(), wav.getcomptype()) != (1, 16000, 2, "NONE"):
                raise ReviewError("invalid_audio_format")
            frames = wav.getnframes()
            duration = frames / 16000
            if not 0 < duration <= MAX_SECONDS or abs(duration - expected_duration) > .25:
                raise ReviewError("audio_duration_mismatch")
            pcm = wav.readframes(frames)
            if len(pcm) != frames * 2:
                raise ReviewError("truncated_audio")
    except (wave.Error, EOFError):
        raise ReviewError("invalid_audio_format") from None
    return duration, not any(pcm)


def reconciliation_summary(receipt):
    """Keep auditable outcomes available to editorial review without raw audio."""
    return {key: receipt.get(key) for key in (
        "version", "method", "status", "audio_sha256", "candidate_result_sha256",
        "earlier_draft_role", "resolved", "unresolved", "budget")}


async def inference_error_code(response):
    """Recognize only the service's fixed inference errors, never echo bodies."""
    code = "http_" + str(response.status_code)
    allowed = {
        (422, "offline_alignment_language_unsupported"): "offline_alignment_language_unsupported",
        (500, "Offline transcription or alignment failed"): "offline_transcription_failed",
    }
    if response.status_code not in (422, 500):
        return code
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > MAX_ERROR_BYTES:
            return code
        body.extend(chunk)
    try:
        value = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return code
    detail = value.get("detail") if isinstance(value, dict) else None
    return allowed.get((response.status_code, detail), code) if isinstance(detail, str) else code


async def request_review(client, config, wav_bytes, context, duration, *, sleep=asyncio.sleep):
    payload = {"audio_base64": base64.b64encode(wav_bytes).decode("ascii"),
               "context": context, "language": "auto"}
    headers = {"Authorization": "Bearer " + config["api_key"]}
    endpoint = config["base_url"].rstrip("/") + "/transcribe_clip"
    timeout = min(1200, max(180, duration * 2))
    async def request_with_retries():
        for attempt in range(3):
            async with client.stream("POST", endpoint, headers=headers, json=payload,
                                     timeout=httpx.Timeout(timeout, connect=15, write=60, pool=15)) as response:
                if response.status_code == 429 and attempt < 2:
                    try:
                        delay = min(10, max(.25, float(response.headers.get("Retry-After", 2 ** attempt))))
                    except ValueError:
                        delay = 2 ** attempt
                elif response.status_code != 200:
                    raise ReviewError(await inference_error_code(response))
                else:
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                            raise ReviewError("response_too_large")
                        body.extend(chunk)
                    try:
                        value = json.loads(body)
                    except (ValueError, UnicodeDecodeError):
                        raise ReviewError("invalid_json") from None
                    if not isinstance(value, dict) or value.get("language_policy") != "auto":
                        raise ReviewError("audio_language_policy_mismatch")
                    return validate_response(value, duration)
            await sleep(delay)

    try:
        return await asyncio.wait_for(request_with_retries(), timeout=timeout + 45)
    except (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError):
        raise ReviewError("request_timeout") from None
    except httpx.HTTPError:
        raise ReviewError("request_failed") from None


async def review_subtitles(settings, folder, events, anchor, width, height, *,
                           offset, has_audio, source, enabled, command, client=None, sleep=asyncio.sleep):
    """Return isolated caption events plus an auditable report, or explicit fallback."""
    original, truncated = _comparison(events, anchor)
    report = {"version": REVIEW_VERSION, "status": "disabled", "applied": False,
              "model": MODEL, "aligner": ALIGNER, "timing_basis": "original_chunk_timing",
              "source_clock": "clip_relative_seconds", "original_subtitles": original,
              "original_comparison_truncated": truncated, "reviewed_subtitles": [],
              "cache_hit": False, "speaker_attribution": "unknown", "warning": None}
    report["requested_language"] = "auto"
    output = events
    folder = Path(folder)
    try:
        if not enabled:
            return output, report
        if not has_audio:
            report["status"] = "no_audio"
            return output, report
        from .config import session_model_profile
        if session_model_profile(source) != "default":
            settings = settings.for_session(source)
        config = settings.audio_config()
        report["model_profile"] = getattr(settings, "model_profile", "default")
        parsed = urlsplit(config.get("base_url", ""))
        if (config.get("error") or parsed.scheme not in {"http", "https"} or not parsed.netloc
                or parsed.username or parsed.password or parsed.query or parsed.fragment or not config.get("api_key")):
            report.update(status="not_configured", warning="成片字幕未复听：未配置可用音频服务，已保留原字幕。")
            return output, report
        duration = anchor["end"] - anchor["start"]
        if not 0 < duration <= MAX_SECONDS:
            raise ReviewError("invalid_clip_duration")
        wav = folder / "review.wav"
        await command([settings.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                       "-f", "concat", "-safe", "0", "-i", folder / "input.ffconcat",
                       "-map", "0:a:0", "-vn", "-af",
                       f"atrim=start={offset:.6f}:duration={duration:.6f},asetpts=PTS-STARTPTS",
                       "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
                       "-t", f"{duration:.6f}", "-fs", str(MAX_WAV_BYTES), wav],
                      timeout=min(600, max(90, duration * 2)))
        audio_duration, silent = await asyncio.to_thread(_read_wav, wav, duration)
        wav_bytes = await asyncio.to_thread(wav.read_bytes)
        audio_hash = hashlib.sha256(wav_bytes).hexdigest()
        context = identity_context(source)
        report.update(audio_sha256=audio_hash, duration=audio_duration, context=context)
        if silent:
            report.update(status="silent_audio", applied=True, timing_basis="digital_silence")
            return [], report
        from .asr_reconciliation import PLANNER_VERSION
        key = hashlib.sha256(json.dumps({"audio_sha256": audio_hash, "context": context,
                                       "model_profile": report["model_profile"],
                                       "language_policy": "auto", "earlier_draft": original,
                                       "audio_reconciliation_planner": PLANNER_VERSION,
                                       "model": MODEL, "aligner": ALIGNER, "version": REVIEW_VERSION},
                                      ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        cache = folder / "subtitle-review-cache.json"
        result, reconciliation = None, None
        if cache.is_file() and cache.stat().st_size <= MAX_RESPONSE_BYTES:
            try:
                cached = json.loads(cache.read_text())
                if cached.get("key") == key and isinstance(cached.get("reconciliation"), dict):
                    result = validate_response(cached.get("result"), audio_duration)
                    if result.get("language_policy") != "auto":
                        raise ReviewError("audio_language_policy_mismatch")
                    reconciliation = cached["reconciliation"]
                    if reconciliation.get("audio_sha256") != audio_hash:
                        raise ReviewError("reconciliation_audio_mismatch")
                    fingerprint = hashlib.sha256(json.dumps(result, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                    if reconciliation.get("candidate_result_sha256") != fingerprint:
                        raise ReviewError("reconciliation_result_mismatch")
                    report["cache_hit"] = True
            except (OSError, ValueError, TypeError, AttributeError):
                result, reconciliation = None, None
        async def recognize(owned):
            try:
                return await request_review(owned, config, wav_bytes, context, audio_duration, sleep=sleep)
            except ReviewError as exc:
                code = str(exc)
                if code not in RECOVERABLE_INFERENCE_ERRORS:
                    raise
            # A failed whole-clip request has no transcript to salvage. The
            # empty envelope supplies only the expected model/clock contract;
            # every word still comes from one sample-exact full window pass.
            from .subtitle_recovery import recover_alignment, RecoveryError
            envelope = {"text": "", "words": [], "duration": audio_duration,
                        "model": MODEL, "aligner": ALIGNER, "timing_basis": "forced_alignment",
                        "language_policy": "auto", "requested_language": "auto"}

            async def window(raw, window_context, window_duration):
                # Call the primitive directly: a failed window cannot start
                # another recovery pass or turn auth/format errors into retries.
                return await request_review(owned, config, raw, window_context, window_duration, sleep=sleep)

            try:
                candidate, recovery = await recover_alignment(
                    wav_bytes, envelope, window, context=context, force=True)
            except RecoveryError as exc:
                recovery = {**exc.report, "initial_error": code}
                (folder / "subtitle-request-recovery.json").write_text(json.dumps(recovery, ensure_ascii=False, indent=2))
                report["request_failure_recovery"] = {"status": "failed", "initial_error": code,
                    "reason": str(exc), "window_count": len(recovery.get("windows", []))}
                raise ReviewError("audio_recognition_recovery_failed") from None
            recovery["initial_error"] = code
            (folder / "subtitle-request-recovery.json").write_text(json.dumps(recovery, ensure_ascii=False, indent=2))
            report["request_failure_recovery"] = {"status": recovery["status"], "initial_error": code,
                "window_count": len(recovery["windows"])}
            return candidate

        if result is None:
            if client is None:
                async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                             limits=httpx.Limits(max_connections=1)) as owned:
                    result = await recognize(owned)
            else:
                result = await recognize(client)
        suspicious = alignment_issues(result)
        if suspicious:
            from .subtitle_recovery import recover_alignment, RecoveryError
            report["alignment_issues_before_recovery"] = suspicious
            (folder / "subtitle-review-before-recovery.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))

            async def recover(owned):
                async def window(raw, window_context, window_duration):
                    return await request_review(owned, config, raw, window_context, window_duration, sleep=sleep)
                return await recover_alignment(wav_bytes, result, window, context=context, force=True)

            try:
                if client is None:
                    async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                                 limits=httpx.Limits(max_connections=1)) as owned:
                        result, recovery = await recover(owned)
                else:
                    result, recovery = await recover(client)
            except RecoveryError as exc:
                (folder / "subtitle-recovery.json").write_text(json.dumps(exc.report, ensure_ascii=False, indent=2))
                report["alignment_recovery"] = {"status": "failed", "reason": str(exc)}
                raise ReviewError("caption_alignment_suspect") from None
            (folder / "subtitle-recovery.json").write_text(json.dumps(recovery, ensure_ascii=False, indent=2))
            report["alignment_recovery"] = {"status": recovery["status"], "window_count": len(recovery["windows"])}
            report["cache_hit"] = False
            reconciliation = None
        if reconciliation is None:
            from .asr_reconciliation import reconcile_audio

            async def reconcile(owned):
                async def window(raw, window_context, window_duration):
                    return await request_review(owned, config, raw, window_context, window_duration, sleep=sleep)
                return await reconcile_audio(wav_bytes, result, original, window, context=context)

            if client is None:
                async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                             limits=httpx.Limits(max_connections=1)) as owned:
                    result, reconciliation = await reconcile(owned)
            else:
                result, reconciliation = await reconcile(client)
            # No draft text is copied into the candidate or recognition prompt.
            result = validate_response(result, audio_duration)
        report["audio_reconciliation"] = reconciliation_summary(reconciliation)
        (folder / "subtitle-reconciliation.json").write_text(json.dumps(reconciliation, ensure_ascii=False, indent=2))
        if not report["cache_hit"]:
            # Cache only validated output; the cache contains no credentials or endpoints.
            temporary = cache.with_suffix(".json.tmp")
            temporary.write_text(json.dumps({"key": key, "result": result,
                                             "reconciliation": reconciliation}, ensure_ascii=False))
            temporary.replace(cache)
        if not result["words"]:
            report.update(status="empty_result", warning="成片复听未返回可核验语音，已保留原字幕。")
            return output, report
        output = caption_events(result, anchor["start"], 24 if width > height else 13)
        reviewed, _ = _comparison(output, anchor)
        if alignment_issues(result, reviewed):
            raise ReviewError("caption_alignment_suspect")
        report.update(status="complete", applied=True, timing_basis="forced_alignment",
                      text=result["text"], words=result["words"], reviewed_subtitles=reviewed)
        report.update(validated_metadata(result, result["duration"]))
        return output, report
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        reason = str(exc) if isinstance(exc, ReviewError) else "local_review_failed"
        report.update(status="fallback", reason=reason,
                      warning=f"成片字幕复听未完成（{reason}），已回退原字幕。")
        return events, report
    finally:
        (folder / "subtitle-review.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
