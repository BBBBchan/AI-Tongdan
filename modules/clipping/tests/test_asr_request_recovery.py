"""Recover known inference failures once without hiding invalid/audio/auth errors."""
import base64
import io
import json
import math
import wave

import httpx
import pytest

from clipper import asr_reconciliation, subtitle_review as review
from test_subtitle_review import CONFIG, ORIGINAL, Settings, response, run


ERRORS = [(422, "offline_alignment_language_unsupported", "offline_alignment_language_unsupported"),
          (500, "Offline transcription or alignment failed", "offline_transcription_failed")]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,detail,code", ERRORS)
async def test_known_inference_error_runs_sample_exact_pass_then_reconciliation(tmp_path, status, detail, code):
    # Distinct samples ensure the recovery covers the original PCM once, in
    # order, rather than repeating a segment or confusing session/clip clocks.
    pcm = bytes(range(256)) * (40 * 16000 * 2 // 256)
    calls = []

    async def extract(args, timeout):
        with wave.open(str(args[-1]), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", "NONE"))
            wav.writeframes(pcm)

    def handler(request):
        payload = json.loads(request.content)
        assert payload["language"] == "auto"
        assert payload["context"] == "B站直播。主播名：阿梓。"
        assert "旧的错误字幕" not in request.content.decode()
        raw = base64.b64decode(payload["audio_base64"])
        with wave.open(io.BytesIO(raw), "rb") as wav:
            duration = wav.getnframes() / 16000
            samples = wav.readframes(wav.getnframes())
        calls.append(samples)
        if len(calls) == 1:
            return httpx.Response(status, json={"detail": detail})
        return httpx.Response(200, json={**response(), "duration": duration})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        events, report = await run(tmp_path, client, command=extract,
                                   anchor={"start": 100., "end": 140.}, events=[])
        assert report["status"] == "complete" and report["applied"]
        assert report["request_failure_recovery"]["initial_error"] == code
        assert report["request_failure_recovery"]["window_count"] == len(calls) - 1
        assert calls[0] == pcm == b"".join(calls[1:])
        assert 2 <= len(calls) - 1 <= 4  # One bounded full pass, no recursion.
        assert report["audio_reconciliation"]["version"] == 1
        assert all(e["start"] >= 100 and e["end"] <= 140 for e in events)
        recovery = json.loads((tmp_path / "subtitle-request-recovery.json").read_text())
        assert recovery["initial_error"] == code
        assert recovery["audio_sha256"] == report["audio_sha256"]
        assert recovery["windows"][0]["start_frame"] == 0
        assert recovery["windows"][-1]["end_frame"] == len(pcm) // 2
        assert report["language_policy"] == "auto"
        for left, right in zip(recovery["windows"], recovery["windows"][1:]):
            assert left["end_frame"] == right["start_frame"]
        before = len(calls)
        _, cached = await run(tmp_path, client, command=extract,
                              anchor={"start": 100., "end": 140.}, events=[])
        assert cached["cache_hit"] and len(calls) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("status,detail", [
    (401, "offline_alignment_language_unsupported"), (413, "Offline transcription or alignment failed"),
    (422, "Expected mono 16-bit PCM WAV at 16000 Hz"),
    (422, [{"msg": "invalid audio"}]), (500, "unrecognized backend failure"),
    (422, "offline_alignment_language_unsupported " + CONFIG["api_key"]),
])
async def test_non_inference_errors_do_not_trigger_recovery(tmp_path, status, detail):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={"detail": detail})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        events, report = await run(tmp_path, client)
    assert len(calls) == 1 and events is ORIGINAL and not report["applied"]
    assert report["reason"] == f"http_{status}"
    assert "request_failure_recovery" not in report
    assert CONFIG["api_key"] not in json.dumps(report)


@pytest.mark.asyncio
async def test_oversized_error_body_cannot_authorize_recovery(tmp_path):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(422, json={"detail": ERRORS[0][1], "extra": "x" * review.MAX_ERROR_BYTES})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        _, report = await run(tmp_path, client)
    assert len(calls) == 1 and report["reason"] == "http_422"


@pytest.mark.asyncio
@pytest.mark.parametrize("window_failure", ["inference", "language"])
async def test_failed_recovery_window_is_not_retried_recursively(tmp_path, window_failure):
    calls = []
    def handler(request):
        calls.append(request)
        if len(calls) == 1 or window_failure == "inference":
            return httpx.Response(422, json={"detail": ERRORS[0][1]})
        return httpx.Response(200, json={**response(), "language_policy": "fixed", "requested_language": "Chinese"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        events, report = await run(tmp_path, client)
    assert len(calls) == 2 and events is ORIGINAL and not report["applied"]
    assert report["reason"] == "audio_recognition_recovery_failed"
    assert report["request_failure_recovery"]["initial_error"] == ERRORS[0][2]
    assert not (tmp_path / "subtitle-review-cache.json").exists()


@pytest.mark.asyncio
async def test_empty_recovery_does_not_erase_original_speech(tmp_path):
    calls = []
    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(500, json={"detail": ERRORS[1][1]})
        return httpx.Response(200, json={**response(), "text": "", "words": []})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        events, report = await run(tmp_path, client)
    assert events is ORIGINAL and not report["applied"]
    assert report["status"] == "empty_result"
    assert report["original_subtitles"] and report["audio_reconciliation"]


def test_only_binary_float_endpoint_noise_is_normalized():
    duration = 3.328
    value = {**response(), "duration": duration, "text": "好", "words": [
        {"text": "好", "start": 3.024, "end": 3.3280000000000003}]}
    validated = review.validate_response(value, duration)
    assert validated["words"][0]["end"] == duration
    assert value["words"][0]["end"] > duration  # Preserve the raw response.
    for excess in (1e-12, 1 / 16000, .01):
        value["words"][0]["end"] = duration + excess
        with pytest.raises(review.ReviewError, match="invalid_word_timing"):
            review.validate_response(value, duration)


@pytest.mark.asyncio
async def test_reconciliation_planner_change_invalidates_cache(tmp_path, monkeypatch):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=response())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await run(tmp_path, client)
        await run(tmp_path, client)
        assert len(calls) == 1
        monkeypatch.setattr(asr_reconciliation, "PLANNER_VERSION", asr_reconciliation.PLANNER_VERSION + 1)
        _, report = await run(tmp_path, client)
    assert len(calls) == 2 and not report["cache_hit"]
