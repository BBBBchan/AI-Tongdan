import asyncio
import io
import json
import wave

import httpx
import pytest

from clipper.observer.audio import AudioPipeline


def audio():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "NONE"))
        stream.writeframes(b"\x01\x01" * 32000)
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_live_requests_auto_and_only_accepts_acknowledged_policy(tmp_path):
    responses = [
        {"language_policy": "fixed", "requested_language": "Chinese"},
        {"language_policy": "auto", "requested_language": "Chinese"},
        {"language_policy": "auto", "requested_language": "auto"},
    ]
    received, requests = [], []

    async def emit(*args):
        pass

    def handler(request):
        payload = json.loads(request.content)
        assert payload["language"] == "auto"
        requests.append(payload)
        return httpx.Response(200, json={**responses[len(requests) - 1],
            "language": "Japanese", "segments": [{"start": 0, "end": 2,
                "text": "こんにちは", "language": "Japanese"}]})

    pipeline = AudioPipeline("fixture", tmp_path,
        lambda: {"base_url": "https://audio.example", "api_key": "fixture-key"}, emit, received.append)
    await pipeline.client.aclose()
    pipeline.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await pipeline.start()
        for n in range(3):
            await pipeline.offer({"start": n * 2, "wav_bytes": audio()})
            await asyncio.wait_for(pipeline.queue.join(), timeout=2)
            if n < 2:
                assert not received and pipeline.snapshot()["language_policy"] == "unknown"
        assert len(received) == 1 and received[0]["language"] == "Japanese"
        assert received[0]["role"] == "unknown" and received[0]["discontinuity"]
        assert pipeline.snapshot()["language_policy"] == "auto"
        assert pipeline.failed == 2 and pipeline.processed == 1
    finally:
        await pipeline.stop()
        await pipeline.client.aclose()
