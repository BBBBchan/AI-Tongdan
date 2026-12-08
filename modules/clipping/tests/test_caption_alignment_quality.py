from copy import deepcopy

import httpx
import pytest

from clipper import subtitle_review as review
from test_subtitle_review import run, response, ORIGINAL


def test_zero_duration_word_cannot_stretch_a_caption_over_22_seconds():
    result = {"text": "呀。然", "words": [
        {"text": "呀", "start": 10., "end": 10.24},
        {"text": "然", "start": 32.08, "end": 32.08},
    ]}
    with pytest.raises(review.ReviewError, match="isolated_zero_duration_alignment"):
        review.caption_events(result, 0, 24)
    legacy = [{"start": 10., "end": 32.08, "text": "呀。然"}]
    codes = {r["code"] for r in review.alignment_issues(result, legacy)}
    assert {"isolated_zero_duration_token", "stretched_caption", "caption_crosses_speech_gap"} <= codes


def test_88_second_word_requires_real_realigning_not_shorter_display():
    result = {"text": "我", "words": [{"text": "我", "start": 10.88, "end": 99.04}]}
    before = deepcopy(result)
    assert review.alignment_issues(result)[0]["code"] == "stretched_token"
    assert result == before


def test_overlap_chain_is_blocked_by_direct_caption_and_legacy_publication_paths():
    from clipper.live_publishing import check_subtitle_integrity
    text = "我今天真的很开心"
    result = {"text": text, "words": [
        {"text": char, "start": i * 5., "end": i * 5. + 7.5}
        for i, char in enumerate(text)],
        "model": review.MODEL, "aligner": review.ALIGNER, "timing_basis": "forced_alignment", "language_policy": "auto",
        "duration": 60., "status": "complete", "applied": True,
        "reviewed_subtitles": [{"start": 0., "end": 42.5, "text": text}]}
    before = deepcopy(result)
    with pytest.raises(review.ReviewError, match="caption_alignment_suspect"):
        review.caption_events(result, 0, 24)
    with pytest.raises(ValueError, match="caption_alignment_suspect"):
        check_subtitle_integrity(result, 60)
    assert result == before


def test_small_overlap_with_quantized_neighbor_keeps_true_times_and_text():
    result = {"text": "你好呀", "words": [
        {"text": "你", "start": 1., "end": 1.3},
        {"text": "好", "start": 1.28, "end": 1.5},
        {"text": "呀", "start": 1.5, "end": 1.5}]}
    rows = review.caption_events(result, 10, 24)
    assert len(rows) == 1 and rows[0]["text"] == "你好呀"
    assert rows[0]["start"] == 11 and rows[0]["end"] == 11.5


@pytest.mark.parametrize("instant", [1.52, 2.0])
def test_nearby_zero_duration_word_preserves_all_characters(instant):
    result = {"text": "你好！", "words": [
        {"text": "你", "start": 1., "end": 1.2},
        {"text": "好", "start": instant, "end": instant},
    ]}
    rows = review.caption_events(result, 20, 24)
    assert len(rows) == 1 and rows[0]["text"] == "你好！"
    assert rows[0]["start"] == 21 and rows[0]["end"] == 20 + instant


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_review_runs_one_bounded_recovery_and_never_applies_failed_candidate(tmp_path, monkeypatch, fails):
    import json
    from clipper import subtitle_recovery
    bad = response()
    bad["words"][0].update(start=0., end=0.)
    bad["words"][1].update(start=3., end=3.1)
    bad["words"][2].update(start=3.2, end=3.4)
    bad["words"][3].update(start=3.6, end=3.8)
    calls = []

    async def recover(raw, result, request_window, **kwargs):
        calls.append(result)
        assert kwargs["force"] is True
        assert raw.startswith(b"RIFF")
        if fails:
            raise subtitle_recovery.RecoveryError("recovery_alignment_still_suspicious", {"status": "failed"})
        return response(), {"status": "candidate_requires_integrity_and_editorial_review", "windows": [{}]}

    monkeypatch.setattr(subtitle_recovery, "recover_alignment", recover)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=bad))) as client:
        events, report = await run(tmp_path, client)
    assert len(calls) == 1
    assert (tmp_path / "subtitle-review-before-recovery.json").is_file()
    assert (tmp_path / "subtitle-recovery.json").is_file()
    if fails:
        assert report["applied"] is False and report["reason"] == "caption_alignment_suspect"
        assert events is ORIGINAL and not (tmp_path / "subtitle-review-cache.json").exists()
    else:
        assert report["applied"] is True
        assert report["alignment_recovery"]["window_count"] == 1
        cache = json.loads((tmp_path / "subtitle-review-cache.json").read_text())
        assert cache["result"]["words"] == response()["words"]
