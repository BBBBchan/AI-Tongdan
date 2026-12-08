"""Exercise the real pre-render ASR/reconciliation pipeline with HTTP fixtures."""
import base64
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import wave

import httpx
import pytest

from clipper import subtitle_review as review
from clipper.live_publishing import check_subtitle_integrity
from clipper.render import write_subtitles


RATE = 16000
ANCHOR = {"start": 100., "end": 160., "title": "禁止把这个生成标题送给ASR"}
DRAFT = [{"kind": "transcript", "start": 110., "end": 112., "text": "闷声发大财"}]


class Settings:
    ffmpeg = "fixture-extractor"

    def audio_config(self):
        return {"base_url": "https://audio.test", "api_key": "fixture-private-key"}


def word(text, start, end):
    return {"text": text, "start": float(start), "end": float(end)}


def audio_bytes():
    pcm = bytes(i % 251 for i in range(60 * RATE * 2))
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", "not compressed")); w.writeframes(pcm)
    return out.getvalue(), pcm


def response(seconds, words, *, text=None, **metadata):
    return {"duration": float(seconds), "model": review.MODEL, "aligner": review.ALIGNER,
            "timing_basis": "forced_alignment", "words": deepcopy(words),
            "text": text if text is not None else "".join(w["text"] for w in words),
            "language_policy": "auto", "requested_language": "auto", "language": "Chinese",
            **metadata}


class AudioServer:
    """Return ASR responses for the exact whole/primary/confirmation WAV ranges."""
    def __init__(self, *, original="能发大才", first="闷声发大财", second=None):
        self.raw, self.pcm = audio_bytes()
        self.original, self.first, self.second = original, first, second or first
        self.calls = []

    def __call__(self, request):
        payload = json.loads(request.content)
        assert request.url.path == "/transcribe_clip" and payload["language"] == "auto"
        assert payload["context"] == "B站直播。主播名：阿梓。"
        assert "禁止把这个生成标题" not in payload["context"]
        assert all(s not in payload["context"] for s in ("闷声发大财", "能发大才", "悄悄的偷偷的"))
        raw = base64.b64decode(payload["audio_base64"])
        with wave.open(io.BytesIO(raw), "rb") as w:
            assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, RATE)
            duration = w.getnframes() / RATE; pcm = w.readframes(w.getnframes())
        stage = len(self.calls) % 3
        start, end = [(0, 60), (9, 13), (7, 15)][stage]
        assert duration == end - start
        assert pcm == self.pcm[start * RATE * 2:end * RATE * 2]
        self.calls.append({"start": start, "end": end, "hash": hashlib.sha256(raw).hexdigest()})
        if stage == 0:
            values = [word("开场", 1, 1.5), word(self.original, 10, 12), word("结尾", 58, 58.5)]
            value = response(60, values, text=f"开场。{self.original}。结尾！",
                speech_intervals=[[1., 1.5], [10., 12.], [58., 58.5]],
                language_segments=[{"start": 1., "end": 58.5, "language": "Chinese", "text": f"开场。{self.original}。结尾！"}])
        else:
            said = self.first if stage == 1 else self.second
            value = response(duration, [word(said, 10 - start, 12 - start)], text=said + "。",
                language_segments=[{"start": 10. - start, "end": 12. - start, "language": "Chinese", "text": said + "。"}],
                speech_intervals=[[10. - start, 12. - start]])
        return httpx.Response(200, json=value)

    async def extraction(self, args, timeout):
        assert args[args.index("-af") + 1] == "atrim=start=2.500000:duration=60.000000,asetpts=PTS-STARTPTS"
        Path(args[-1]).write_bytes(self.raw)


async def run(folder, client, server, *, draft=None):
    return await review.review_subtitles(Settings(), folder, DRAFT if draft is None else draft,
        ANCHOR, 1920, 1080, offset=2.5, has_audio=True, enabled=True,
        source={"room": {"uname": "阿梓"}, "title": ANCHOR["title"]},
        command=server.extraction, client=client)


@pytest.mark.asyncio
async def test_whole_audio_difference_is_repaired_before_subtitles_are_written(tmp_path):
    server=AudioServer(); before=deepcopy(DRAFT)
    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
        events,report=await run(tmp_path,client,server)
    assert len(server.calls)==3 and report["status"]=="complete" and report["applied"]
    assert report["text"]=="开场。闷声发大财。结尾！" and DRAFT==before
    assert [(x["text"],x["start"],x["end"]) for x in events]==[
        ("开场。",101.,101.5),("闷声发大财。",110.,112.),("结尾！",158.,158.5)]
    assert all(x["data"]["speaker"]=="unknown" for x in events)
    assert report["language_policy"]=="auto" and report["requested_language"]=="auto"
    assert report["language"]=="unknown" and "language_segments" not in report
    assert report["speech_intervals"]==[[1.,1.5],[10.,12.],[58.,58.5]]
    receipt=json.loads((tmp_path/'subtitle-reconciliation.json').read_text())
    assert receipt["audio_sha256"]==hashlib.sha256(server.raw).hexdigest()
    assert [r["audio_sha256"] for r in receipt["attempts"]]==[r["hash"] for r in server.calls[1:]]
    assert receipt["budget"]["requests_used"]==2 and receipt["budget"]["audio_seconds_used"]==12
    assert receipt["resolved"] and not receipt["unresolved"]
    assert check_subtitle_integrity(report,60)["missing_speech_seconds"]==0
    write_subtitles(tmp_path,events,ANCHOR,1920,1080)
    srt=(tmp_path/'subtitles.srt').read_text()
    assert "00:00:10,000 --> 00:00:12,000\n闷声发大财。" in srt
    assert "能发大才" not in srt
    assert "fixture-private-key" not in (tmp_path/'subtitle-review.json').read_text()


@pytest.mark.asyncio
async def test_two_audio_passes_can_confirm_offline_result_against_incorrect_live_draft(tmp_path):
    server=AudioServer(original="今天真的非常开心",first="今天真的非常开心")
    draft=[{**DRAFT[0],"text":"另外一个错误草稿"}]
    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
        events,report=await run(tmp_path,client,server,draft=draft)
    assert len(server.calls)==3 and report["status"]=="complete"
    assert report["text"]=="开场。今天真的非常开心。结尾！"
    receipt=json.loads((tmp_path/'subtitle-reconciliation.json').read_text())
    assert receipt["windows"][0]["action"]=="kept_original"
    assert report["audio_reconciliation"]["resolved"][0]["reason"]=="original_supported_by_two_audio_windows"
    assert "另外一个错误草稿" not in "".join(e["text"] for e in events)


@pytest.mark.asyncio
async def test_disagreeing_relistens_preserve_current_subtitle_and_local_uncertainty(tmp_path):
    server=AudioServer(second="大家一起发财")
    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
        events,report=await run(tmp_path,client,server)
    assert len(server.calls)==3 and report["status"]=="complete" and report["applied"]
    assert report["text"]=="开场。能发大才。结尾！"
    assert report["audio_reconciliation"]["unresolved"]==[
        {"start":9.,"end":13.,"reason":"relisten_text_disagreement"}]
    # Mere machine disagreement is neither a transcription rewrite nor a
    # deterministic whole-video rejection. Editorial still receives uncertainty.
    assert check_subtitle_integrity(report,60)["missing_speech_seconds"]==0
    assert "闷声发大财" not in "".join(e["text"] for e in events)


@pytest.mark.asyncio
async def test_reconciled_cache_binds_both_audio_and_earlier_draft(tmp_path):
    server=AudioServer()
    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
        first,report=await run(tmp_path,client,server)
        cached,cached_report=await run(tmp_path,client,server)
        assert len(server.calls)==3 and cached_report["cache_hit"] and cached==first
        assert cached_report["audio_reconciliation"]==report["audio_reconciliation"]
        await run(tmp_path,client,server,draft=[{**DRAFT[0],"text":"悄悄的偷偷的"}])
        assert len(server.calls)==6


@pytest.mark.asyncio
async def test_cached_result_must_match_its_reconciliation_receipt(tmp_path):
    server=AudioServer()
    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
        await run(tmp_path,client,server)
        path=tmp_path/'subtitle-review-cache.json';cache=json.loads(path.read_text())
        cache["result"]["words"][1]["text"]="篡改后的错误字幕"
        cache["result"]["text"]="开场。篡改后的错误字幕。结尾！"
        path.write_text(json.dumps(cache,ensure_ascii=False))
        _,report=await run(tmp_path,client,server)
    assert len(server.calls)==6 and not report["cache_hit"]
    assert report["text"]=="开场。闷声发大财。结尾！"


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata",[
    {"language_policy":"fixed","requested_language":"Chinese"},
    {"language_policy":"auto","requested_language":"Chinese"},
])
async def test_requested_auto_cannot_be_silently_accepted_as_fixed_chinese(tmp_path,metadata):
    server=AudioServer();calls=[]
    def handler(request):
        calls.append(request)
        assert json.loads(request.content)["language"]=="auto"
        return httpx.Response(200,json=response(60,[word("测试完整一句话",10,12)],**metadata))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        events,report=await run(tmp_path,client,server)
    assert len(calls)==1 and events is DRAFT
    assert report["status"]=="fallback" and not report["applied"]
    assert report["reason"] in {"audio_language_policy_mismatch","invalid_acoustic_metadata"}
    assert not (tmp_path/'subtitle-review-cache.json').exists()
