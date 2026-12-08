import asyncio
from copy import deepcopy
import hashlib
import io
import wave

import pytest

from clipper.asr_reconciliation import (
    PLANNER_VERSION, ReconciliationError, plan_reconciliation, reconcile_audio,
)
from clipper.subtitle_recovery import RATE, decode_pcm


def wav(seconds=60):
    # A sample-identifiable signal verifies the exact ranges supplied to ASR.
    pcm = bytes(i % 251 for i in range(int(seconds * RATE * 2)))
    output = io.BytesIO()
    with wave.open(output, "wb") as writer:
        writer.setnchannels(1); writer.setsampwidth(2); writer.setframerate(RATE)
        writer.writeframes(pcm)
    return output.getvalue()


def result(duration=60, rows=None, **extras):
    words = rows if rows is not None else [
        {"text": "开场", "start": 1., "end": 1.5},
        {"text": "结尾", "start": 58., "end": 58.5}]
    return {"duration": duration, "words": words, "text": "".join(w["text"] for w in words),
            "model": "Qwen3-ASR-1.7B", "aligner": "Qwen3-ForcedAligner-0.6B",
            "timing_basis": "forced_alignment", **extras}


def row(text, a, b):
    return {"text": text, "start": float(a), "end": float(b)}


def response_for_audio(duration, request_start, global_words, **extras):
    words = [{**w, "start": w["start"] - request_start, "end": w["end"] - request_start}
             for w in global_words if request_start <= w["start"] and w["end"] <= request_start + duration]
    return result(duration, words, **extras)


def test_plan_ignores_punctuation_short_fillers_and_partial_live_phrases():
    current = result(rows=[row("你好世界", 10, 12), row("真开心", 12.1, 13)])
    assert not plan_reconciliation(current, [row("你好，世界！真开心。", 10, 13)])["windows"]
    assert not plan_reconciliation(current, [row("嗯嗯嗯", 10, 13)])["windows"]
    assert not plan_reconciliation(current, [row("嗯啊嗯啊嗯啊嗯啊", 10, 13)])["windows"]
    assert not plan_reconciliation(current, [row("你好世界", 10, 12)])["windows"]


def test_plan_prioritizes_coverage_and_detects_substantial_conflicts():
    current = result(rows=[row("能发大才", 10, 12), row("结尾", 58, 58.5)])
    plan = plan_reconciliation(current, [row("大家闷声发大财", 10, 12), row("完全遗漏的这句", 30, 33)])
    assert [w["issues"][0]["reason"] for w in plan["windows"]] == ["coverage_gap", "text_disagreement"]
    assert plan["windows"][0]["start"] == 29
    assert plan["earlier_draft_role"] == "unverified_locator_not_ground_truth"
    assert plan_reconciliation(current, [row("闷声发大财",10,12)])["windows"]


def test_short_suffix_cannot_hide_the_real_missing_earnings_phrase():
    # Production f890: .8s coverage padding hides this sub-1.5s omission, and
    # "块钱" used to bypass conflict checks as a contained two-character suffix.
    current = result(176.0196875, [row("块", 171.728, 171.888), row("钱", 171.888, 172.208)])
    plan = plan_reconciliation(current, [row("赚了一百八十五块钱。", 170.544, 172.)])
    assert plan["planner_version"] == PLANNER_VERSION == 2
    assert plan["issues"] == [{"start": 170.544, "end": 172., "reason": "possible_omission"}]
    assert len(plan["windows"]) == 1
    assert plan["windows"][0]["start"] <= 170.544 < 172.208 <= plan["windows"][0]["end"]


@pytest.mark.parametrize("draft,current", [
    ("其实这个节目已经结束了", "结束了"),
    ("这次总共赚了一百八十五块钱", "这次总共赚了块钱"),
    ("我总共赚了185块钱", "我总共赚了块钱"),
])
def test_substantial_shortening_or_lost_explicit_number_locates_audio(draft, current):
    plan = plan_reconciliation(result(rows=[row(current, 10, 11)]), [row(draft, 10, 11)])
    assert [x["reason"] for x in plan["issues"]] == ["possible_omission"]


@pytest.mark.parametrize("draft,current", [
    ("你好世界今天很开心", "世界今天很开心"),
    ("我赚了一百块钱", "赚了一百块钱"),
    ("赚了185块钱", "赚了一百八十五块钱"),
    ("赚了一百八十五块钱", "赚了185块钱"),
    ("啊哈哈哈哈哈哈开心", "开心"),
    ("你好世界今天很开心！", "你好，世界今天很开心。"),
])
def test_ordinary_containment_fillers_and_equivalent_numbers_still_cost_nothing(draft, current):
    assert not plan_reconciliation(result(rows=[row(current, 10, 11)]), [row(draft, 10, 11)])["windows"]


def test_neighboring_aligned_words_avoid_false_omission_from_timing_boundaries():
    current = result(rows=[row("赚了一百八十五", 9.3, 9.8), row("块钱", 10, 10.6)])
    assert not plan_reconciliation(current, [row("赚了一百八十五块钱", 10, 11)])["windows"]


@pytest.mark.asyncio
@pytest.mark.parametrize("audio_supports_suffix_only", [False, True])
async def test_missing_amount_uses_two_real_windows_never_restores_draft_answer(audio_supports_suffix_only):
    original = result(176.0196875, [row("前文", 10, 10.5), row("块", 171.728, 171.888),
                                  row("钱", 171.888, 172.208), row("后文", 174, 174.5)])
    draft = [row("赚了一百八十五块钱。", 170.544, 172.)]
    plan = plan_reconciliation(original, draft); calls = []
    # The audio recognizer's answer deliberately differs from the draft's 185.
    supported = original["words"][1:3] if audio_supports_suffix_only else [
        row("赚了二百", 170.544, 171.7), *original["words"][1:3]]
    async def request(audio, context, duration):
        assert context == "B站直播。"
        start = plan["windows"][0]["start"] - (2 if calls else 0)
        calls.append((start, duration))
        return response_for_audio(duration, start, supported)
    updated, receipt = await reconcile_audio(wav(176.0196875), original, draft, request, context="B站直播。")
    assert len(calls) == 2 and calls[0] != calls[1]
    assert receipt["planner_version"] == 2
    assert receipt["budget"]["max_requests"] == 4 and receipt["budget"]["max_audio_seconds"] == 64
    assert receipt["budget"]["requests_used"] == 2
    assert "一百八十五" not in updated["text"]
    if audio_supports_suffix_only:
        assert updated == original
        assert receipt["windows"][0]["action"] == "kept_original"
    else:
        assert updated["text"] == "前文赚了二百块钱后文"
        assert receipt["windows"][0]["action"] == "replaced_from_audio"


def test_plan_never_cuts_existing_words_or_expands_without_bound():
    current = result(rows=[row("很长的错误对齐", 0, 40)])
    plan = plan_reconciliation(current, [row("完全不同一整句话", 10, 14)])
    assert not plan["windows"]
    # A missing draft interval cannot be fixed by stretching or cutting the word.
    current = result(rows=[row("开头", 0, 10), row("结尾", 20, 30)])
    plan = plan_reconciliation(current, [row("中间漏掉了几句话", 10, 20)])
    assert not plan["windows"] and plan["deferred"][0]["reason"] == "region_exceeds_relisten_limit"


def test_overlapping_gap_and_word_disagreement_share_one_audio_review():
    current=result(rows=[row("完全错误的旧字幕",10,11),row("结尾",58,58.5)])
    plan=plan_reconciliation(current,[row("真实内容根本不同",10,15)])
    assert len(plan["windows"])==1 and not plan["deferred"]
    assert {x["reason"] for x in plan["windows"][0]["issues"]}=={"coverage_gap","text_disagreement"}


@pytest.mark.asyncio
async def test_two_exact_audio_windows_fill_gap_and_keep_other_words_and_punctuation():
    raw = wav(); pcm, _ = decode_pcm(raw)
    original = result(text="开场。结尾！", language="Chinese", language_policy="auto",
                      language_segments=[{"start": 0., "end": 60., "language": "Chinese", "text": "开场。结尾！"}],
                      speech_intervals=[[1., 1.5], [10., 12.], [58., 58.5]])
    before = deepcopy(original); calls = []
    draft = [row("实时这里说错了啊", 10, 12)]
    fresh_words = [row("新", 10, 10.3), row("台词", 10.4, 11)]
    async def request(audio, context, duration):
        start = 9. if not calls else 7.
        piece, frames = decode_pcm(audio)
        assert piece == pcm[round(start * RATE) * 2:round((start + duration) * RATE) * 2]
        assert context == "B站直播。" and "实时" not in context
        calls.append(duration)
        return response_for_audio(duration, start, fresh_words, language="Japanese", language_policy="auto",
                                  language_segments=[{"start": 1., "end": 2., "language": "Japanese", "text": "新台词"}],
                                  speech_intervals=[[1., 2.]])
    updated, receipt = await reconcile_audio(raw, original, draft, request, context="B站直播。")
    assert original == before
    assert updated["text"] == "开场。新台词结尾！"
    assert updated["words"][0] == original["words"][0] and updated["words"][-1] == original["words"][-1]
    assert updated["words"][1:3] == fresh_words
    assert updated["speech_intervals"] == original["speech_intervals"]
    assert "language_segments" not in updated and updated["language_segments_status"].startswith("not_available")
    assert updated["language"] == "unknown"
    assert receipt["budget"]["requests_used"] == 2
    assert receipt["budget"]["audio_seconds_used"] == sum(calls) == 12
    assert receipt["resolved"][0]["reason"] == "two_audio_windows_agree"
    assert receipt["publication_approval"] is False
    assert receipt["audio_sha256"] == hashlib.sha256(raw).hexdigest()
    assert all(a["result_clock"] == "window_relative_seconds" for a in receipt["attempts"])


@pytest.mark.asyncio
async def test_old_draft_can_be_wrong_and_two_audio_passes_keep_current_transcript():
    original = result(rows=[row("现在的字幕是正确的", 10, 12)])
    calls = []
    async def request(audio, context, duration):
        start = 9 if not calls else 7; calls.append(start)
        return response_for_audio(duration, start, original["words"])
    updated, receipt = await reconcile_audio(wav(), original, [row("完全另一个句子啊", 10, 12)], request)
    assert updated == original
    assert len(calls) == 2 and receipt["windows"][0]["action"] == "kept_original"


@pytest.mark.asyncio
async def test_retimes_same_text_only_when_both_audio_windows_agree():
    original = result(rows=[row("开场", 1, 1.5), row("真实台词", 13, 14), row("结尾", 58, 58.5)])
    actual = [row("真实台词", 10, 11)]
    draft = [row("真实台词", 10, 14)]
    plan = plan_reconciliation(original, draft)
    assert plan["windows"]
    calls = []
    async def request(audio, context, duration):
        w=plan["windows"][0]; start=w["start"] if not calls else max(0,w["start"]-2); calls.append(start)
        return response_for_audio(duration, start, actual)
    updated, receipt = await reconcile_audio(wav(), original, draft, request)
    assert updated["words"][1] == actual[0]
    assert len(updated["words"]) == 3 and receipt["windows"][0]["action"] == "replaced_from_audio"


@pytest.mark.asyncio
async def test_patch_cannot_duplicate_misaligned_phrase_just_outside_its_range():
    original = result(rows=[row("开场", 1, 1.5), row("真实台词", 13, 14), row("结尾", 58, 58.5)])
    draft = [row("真实台词", 10, 12)]
    plan = plan_reconciliation(original, draft); calls=[]
    async def request(audio, context, duration):
        w=plan["windows"][0]; start=w["start"] if not calls else max(0,w["start"]-2); calls.append(start)
        return response_for_audio(duration, start, [row("真实台词", 10, 11)])
    updated, receipt = await reconcile_audio(wav(), original, draft, request)
    assert updated == original
    assert receipt["unresolved"][0]["reason"] == "replacement_would_duplicate_neighbor"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,reason", [("different_text", "relisten_text_disagreement"),
                                         ("shifted_time", "relisten_timing_disagreement"),
                                         ("empty", "empty_relisten_does_not_disprove_speech")])
async def test_no_replacement_from_disagreement_empty_or_unstable_timing(mode, reason):
    original = result(); calls=[]
    async def request(audio, context, duration):
        start=9 if not calls else 7; calls.append(start)
        words=[row("原音新句",10,11)]
        if mode=="empty": words=[]
        elif len(calls)==2 and mode=="different_text":words=[row("另一句话",10,11)]
        elif len(calls)==2 and mode=="shifted_time":words=[row("原音新句",11.3,12.3)]
        return response_for_audio(duration,start,words)
    updated,receipt=await reconcile_audio(wav(),original,[row("原来在线稿",10,12)],request)
    assert updated==original and receipt["unresolved"][0]["reason"]==reason
    assert len(calls)==2 and not receipt["resolved"]


@pytest.mark.asyncio
async def test_total_budget_counts_confirmation_audio_and_stops_before_unfunded_pair():
    original=result();calls=[]
    draft=[row("第一句实时草稿",10,12),row("第二句实时草稿",30,32),row("第三句实时草稿",40,42)]
    starts=[9,7,29,27]
    words=[row("原音新句",10,11),row("原音第二句",30,31)]
    async def request(audio,context,duration):
        start=starts[len(calls)];calls.append(duration)
        return response_for_audio(duration,start,words)
    updated,receipt=await reconcile_audio(wav(),original,draft,request,max_requests=4,max_audio_seconds=24)
    assert len(calls)==4 and sum(calls)==24
    assert len(receipt["resolved"])==2
    assert receipt["unresolved"][-1]["reason"]=="relisten_budget_exhausted"
    assert receipt["status"]=="partial"


@pytest.mark.asyncio
async def test_later_unresolved_region_does_not_discard_a_verified_local_repair():
    original=result();calls=[];starts=[9,7,29,27]
    async def request(audio,context,duration):
        start=starts[len(calls)];calls.append(start)
        text="第一句修复" if len(calls)<=2 else "第二句甲" if len(calls)==3 else "第二句乙"
        at=10 if len(calls)<=2 else 30
        return response_for_audio(duration,start,[row(text,at,at+1)])
    updated,receipt=await reconcile_audio(wav(),original,[row("第一句草稿",10,12),row("第二句草稿",30,32)],request)
    assert updated["text"]=="开场第一句修复结尾"
    assert receipt["status"]=="partial" and len(receipt["resolved"])==len(receipt["unresolved"])==1
    assert receipt["unresolved"][0]["start"]==29


@pytest.mark.asyncio
async def test_request_failure_keeps_original_and_records_fixed_nonsecret_reason():
    original=result()
    async def request(*args):raise RuntimeError("https://private.example/token=secret")
    updated,receipt=await reconcile_audio(wav(),original,[row("这里在线有一句话",10,12)],request)
    assert updated==original and receipt["budget"]["requests_used"]==1
    assert receipt["unresolved"][0]["reason"]=="relisten_request_failed"
    assert "secret" not in str(receipt)


@pytest.mark.asyncio
async def test_invalid_window_language_clock_cannot_enter_full_clip_candidate():
    async def request(audio,context,duration):
        return result(duration,[row("这里的新句",1,2)], language_policy="auto", language="Japanese",
                      language_segments=[{"start":30,"end":33,"language":"Japanese","text":"越界"}])
    original=result()
    updated,receipt=await reconcile_audio(wav(),original,[row("实时这里还有一句",10,12)],request)
    assert updated==original and receipt["unresolved"][0]["reason"]=="reconciliation_metadata_invalid"


@pytest.mark.asyncio
async def test_auto_language_cannot_silently_regress_to_chinese_only_service():
    original=result(language_policy="auto",requested_language="auto",language="Chinese")
    async def request(audio,context,duration):
        return result(duration,[row("新一句",1,2)],language_policy="fixed",requested_language="Chinese",language="Chinese")
    updated,receipt=await reconcile_audio(wav(),original,[row("这里原有一句话",10,12)],request)
    assert updated==original and receipt["unresolved"][0]["reason"]=="relisten_language_policy_mismatch"


@pytest.mark.asyncio
async def test_rounded_asr_duration_never_requests_samples_beyond_actual_audio():
    original=result(60.1,rows=[row("开场",1,1.5)])
    starts=[]
    async def request(audio,context,duration):
        _,frames=decode_pcm(audio);assert frames/RATE==duration
        start=56 if not starts else 54;starts.append(start)
        return response_for_audio(duration,start,[row("结尾新句",58,59)])
    updated,receipt=await reconcile_audio(wav(60),original,[row("尾巴的一句草稿",57,60.1)],request)
    assert starts and updated["duration"]==60
    assert all(a["end"]<=60 for a in receipt["attempts"])


@pytest.mark.asyncio
async def test_cancellation_is_propagated_without_an_invented_resolution():
    async def request(*args):raise asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await reconcile_audio(wav(),result(),[row("实时这里还有一句",10,12)],request)


@pytest.mark.asyncio
async def test_no_significant_difference_costs_zero_requests():
    original=result(rows=[row("完整的一句话",10,12)])
    async def request(*args):raise AssertionError("unexpected ASR call")
    updated,receipt=await reconcile_audio(wav(),original,[row("完整的，一句话！",10,12)],request)
    assert updated==original and receipt["status"]=="not_needed" and not receipt["attempts"]


@pytest.mark.parametrize("draft", [[row("bad",0,1000)], [{"text":"a","start":True,"end":1}], [row("x"*30001,0,1)]])
def test_invalid_draft_never_drives_audio_requests(draft):
    with pytest.raises(ReconciliationError):plan_reconciliation(result(),draft)
