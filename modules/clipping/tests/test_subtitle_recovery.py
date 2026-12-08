import asyncio
from copy import deepcopy
import hashlib
import io
import wave

import pytest

from clipper.subtitle_recovery import (
    RATE, RecoveryError, alignment_anomalies, decode_pcm, encode_slice,
    plan_windows, recover_alignment, retime_matching_span,
)


def wav(seconds=40):
    data = bytes(value % 256 for value in range(int(seconds * RATE * 2)))
    output = io.BytesIO()
    with wave.open(output, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(RATE)
        writer.writeframes(data)
    return output.getvalue()


def result(duration, text="你好", words=None):
    return {"text": text, "words": words if words is not None else [
        {"text": "你", "start": 1.0, "end": 1.2},
        {"text": "好", "start": 1.2, "end": 1.4}],
        "duration": duration, "model": "Qwen3-ASR-1.7B",
        "aligner": "Qwen3-ForcedAligner-0.6B", "timing_basis": "forced_alignment"}


def test_detects_zero_at_silence_and_stretched_word_without_deleting_them():
    value = result(110, "嗯我你好", [
        {"text": "嗯", "start": 0., "end": 0.},
        {"text": "我", "start": 10., "end": 99.},
        {"text": "你", "start": 101., "end": 101.},
        {"text": "好", "start": 101., "end": 101.2}])
    before = deepcopy(value)
    issues = alignment_anomalies(value)
    assert [(x["code"], x["word_index"]) for x in issues] == [
        ("isolated_zero_duration_token", 0), ("stretched_token", 1)]
    assert value == before


def test_chain_of_isolated_zero_words_cannot_validate_one_another():
    value = result(40, "你好你", [
        {"text": "你", "start": 0., "end": 0.},
        {"text": "好", "start": 0., "end": 0.},
        {"text": "你", "start": 30., "end": 30.2}])
    assert len(alignment_anomalies(value)) == 2


@pytest.mark.parametrize("gap", [.16, .32, .45, .8, 1.8, 2.0])
def test_quantized_zero_words_can_join_nearby_real_speech(gap):
    value = result(4, "你好", [
        {"text": "你", "start": 1., "end": 1.2},
        {"text": "好", "start": 1.2 + gap, "end": 1.2 + gap}])
    assert alignment_anomalies(value) == []


def test_zero_token_cannot_bridge_three_seconds_or_make_overlong_merged_unit():
    for first, point in (({"text": "你", "start": 1., "end": 1.2}, 4.2),
                         ({"text": "你", "start": 0., "end": 7.}, 7.1)):
        value = result(10, "你好", [first, {"text": "好", "start": point, "end": point}])
        assert alignment_anomalies(value)[0]["code"] == "isolated_zero_duration_token"


def test_individually_short_overlapping_words_cannot_form_a_42_second_cue():
    text = "我今天真的很开心"
    value = result(60, text, [{"text": char, "start": i * 5., "end": i * 5. + 7.5}
                              for i, char in enumerate(text)])
    before = deepcopy(value)
    assert alignment_anomalies(value) == [{"code": "overlong_overlap_chain",
        "word_index": 0, "last_word_index": 7, "start": 0., "end": 42.5}]
    assert value == before


@pytest.mark.parametrize("words", [
    # A short nested word must not reset the accumulated overlap boundary.
    [{"text": "你", "start": 0., "end": 5.},
     {"text": "真", "start": 1., "end": 2.},
     {"text": "好", "start": 4.9, "end": 7.}],
    # A permitted zero-duration neighbor still belongs to the merged interval.
    [{"text": "你", "start": 0., "end": 0.},
     {"text": "真", "start": 1., "end": 5.9},
     {"text": "好", "start": 5.8, "end": 6.5}],
])
def test_overlap_detection_tracks_the_actual_indivisible_interval(words):
    issues = alignment_anomalies(result(10, "你真好", words))
    assert len(issues) == 1 and issues[0]["code"] == "overlong_overlap_chain"
    assert issues[0]["start"] == 0 and issues[0]["end"] == words[-1]["end"]


@pytest.mark.parametrize("words", [
    [{"text": "你", "start": 1., "end": 1.3},
     {"text": "真", "start": 1.28, "end": 1.5},
     {"text": "好", "start": 1.5, "end": 1.5}],
    [{"text": "你", "start": 0., "end": 3.},
     {"text": "好", "start": 2.98, "end": 6.}],
    # Merely touching words are separable, even over a long utterance.
    [{"text": "好", "start": i * 5., "end": (i + 1) * 5.} for i in range(8)],
    # Separated short overlap groups must not be treated as one long chain.
    [{"text": "你", "start": 0., "end": .4},
     {"text": "好", "start": .38, "end": .7},
     {"text": "你", "start": 10., "end": 10.4},
     {"text": "好", "start": 10.38, "end": 10.7}],
])
def test_small_overlap_quantization_and_separable_words_remain_valid(words):
    value = result(60, "".join(word["text"] for word in words), words)
    assert alignment_anomalies(value) == []


@pytest.mark.asyncio
async def test_overlong_overlap_chain_triggers_recovery_without_force():
    text = "我今天真的很开心"
    old = result(60, text, [{"text": char, "start": i * 5., "end": i * 5. + 7.5}
                            for i, char in enumerate(text)])
    before, calls = deepcopy(old), []

    async def request(audio, context, duration):
        calls.append(duration)
        return result(duration)

    corrected, audit = await recover_alignment(wav(60), old, request)
    assert calls and audit["before_anomalies"][0]["code"] == "overlong_overlap_chain"
    assert audit["after_anomalies"] == []
    assert corrected["text"] == "你好" * len(calls) and old == before


def test_plan_and_slices_cover_each_original_pcm_sample_once():
    pcm, frames = decode_pcm(wav(53.123))
    windows = plan_windows(pcm)
    assert windows[0][0] == 0 and windows[-1][1] == frames
    assert all(a[1] == b[0] for a, b in zip(windows, windows[1:]))
    pieces = []
    for start, end in windows:
        assert .2 <= (end - start) / RATE <= 19
        chunk, count = decode_pcm(encode_slice(pcm, start, end))
        assert count == end - start
        pieces.append(chunk)
    assert b"".join(pieces) == pcm


@pytest.mark.asyncio
async def test_recovery_uses_exact_audio_and_only_newly_recognized_words():
    raw = wav(40)
    old = result(40, "旧字幕", [{"text": "旧字幕", "start": 0., "end": 30.}])
    old_before = deepcopy(old)
    requests, active = [], 0
    async def request(audio, context, duration):
        nonlocal active
        active += 1
        assert active == 1 and context == "B站直播。"
        assert "旧字幕" not in context
        await asyncio.sleep(0)
        requests.append((audio, duration))
        active -= 1
        return result(duration)
    value, audit = await recover_alignment(raw, old, request, context="B站直播。")
    assert old == old_before
    assert len(requests) >= 2 and value["text"] == "你好" * len(requests)
    assert value["duration"] == 40
    assert audit["audio_sha256"] == hashlib.sha256(raw).hexdigest()
    for i, window in enumerate(audit["windows"]):
        assert value["words"][i * 2]["start"] == 1 + window["start_frame"] / RATE
        assert window["audio_sha256"] == hashlib.sha256(requests[i][0]).hexdigest()
    assert audit["status"] == "candidate_requires_integrity_and_editorial_review"


@pytest.mark.asyncio
async def test_normal_alignment_does_not_make_extra_requests():
    async def forbidden(*args):
        raise AssertionError("Unexpected model request")
    value, audit = await recover_alignment(wav(4), result(4), forbidden)
    assert value == result(4) and audit["status"] == "not_needed"


@pytest.mark.asyncio
async def test_remaining_alignment_problem_cannot_claim_success():
    async def bad(audio, context, duration):
        return result(duration, "坏", [{"text": "坏", "start": 0., "end": duration}])
    with pytest.raises(RecoveryError, match="recovery_alignment_still_suspicious") as failure:
        await recover_alignment(wav(40), result(40), bad, force=True)
    assert failure.value.report["status"] == "failed"
    assert failure.value.report["windows"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change,code", [
    ({"model": "small-model"}, "recovery_model_mismatch"),
    ({"text": "未经对齐的新文字"}, "recovery_transcript_incomplete"),
    ({"duration": 99}, "recovery_duration_mismatch"),
    ({"words": [{"text": "你好", "start": 0., "end": 100}]}, "recovery_timing_invalid"),
])
async def test_model_response_contract_is_validated(change, code):
    async def invalid(audio, context, duration):
        return {**result(duration), **change}
    with pytest.raises(RecoveryError, match=code):
        await recover_alignment(wav(4), result(4), invalid, force=True)


@pytest.mark.asyncio
async def test_failure_is_redacted_and_does_not_return_a_partial_candidate():
    async def failed(*args):
        raise RuntimeError("private-url-and-key")
    with pytest.raises(RecoveryError, match="recovery_request_failed") as failure:
        await recover_alignment(wav(4), result(4), failed, force=True)
    assert "private-url-and-key" not in repr(failure.value.report)


@pytest.mark.asyncio
async def test_cancellation_stops_further_requests():
    calls = []
    async def cancelled(*args):
        calls.append(True)
        raise asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await recover_alignment(wav(40), result(40), cancelled, force=True)
    assert calls == [True]


@pytest.mark.asyncio
async def test_wholly_empty_relisten_is_not_substituted_for_existing_speech():
    async def empty(audio, context, duration):
        return result(duration, "", [])
    with pytest.raises(RecoveryError, match="recovery_empty_transcript"):
        await recover_alignment(wav(4), result(4), empty, force=True)


def test_unique_matching_span_is_retimed_without_changing_any_full_text():
    original = result(110, "前面，我是真不爱吃。后面", [
        {"text": "前面", "start": 5., "end": 6.},
        {"text": "我", "start": 10., "end": 99.},
        {"text": "是真不爱吃", "start": 99., "end": 100.},
        {"text": "后面", "start": 101., "end": 102.}])
    window = result(10, "我是真不爱吃", [
        {"text": "我是真", "start": 2., "end": 2.4},
        {"text": "不爱吃", "start": 2.4, "end": 3.}])
    before = deepcopy(original)
    candidate, receipt = retime_matching_span(original, window, text="我是真不爱吃",
        source_start=96., source_end=106., audio_sha256="a" * 64)
    assert candidate["text"] == original["text"] == before["text"]
    assert candidate["words"][1:3] == [
        {"text": "我是真", "start": 98., "end": 98.4},
        {"text": "不爱吃", "start": 98.4, "end": 99.}]
    assert original == before and receipt["full_text_unchanged"] is True
    assert candidate["words"][0] == original["words"][0]
    assert candidate["words"][-1] == original["words"][-1]


@pytest.mark.parametrize("mutation,code", [
    ("changed_words", "recovery_span_not_unique"),
    ("duplicate_words", "recovery_span_not_unique"),
    ("overlap", "recovery_span_crosses_preserved_neighbor"),
])
def test_local_retiming_cannot_guess_words_choose_duplicates_or_overlap(mutation, code):
    original = result(20, "前你好后", [
        {"text": "前", "start": 0., "end": 2.},
        {"text": "你", "start": 3., "end": 4.},
        {"text": "好", "start": 4., "end": 4.2},
        {"text": "后", "start": 15., "end": 15.2}])
    window = result(10)
    if mutation == "changed_words":
        window.update(text="你坏", words=[{"text": "你坏", "start": 1., "end": 1.4}])
    if mutation == "duplicate_words":
        window.update(text="你好你好", words=window["words"] + [
            {"text": "你好", "start": 5., "end": 6.}])
    source_start = 0. if mutation == "overlap" else 5.
    with pytest.raises(RecoveryError, match=code):
        retime_matching_span(original, window, text="你好", source_start=source_start,
                             source_end=source_start + 10, audio_sha256="a" * 64)
