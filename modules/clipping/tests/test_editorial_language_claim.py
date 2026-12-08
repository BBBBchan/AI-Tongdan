from copy import deepcopy

import pytest

from clipper.editorial_policy import repair_issue_caption_ids, validate_language_claim
from test_editorial_quote_recovery_flow import flow
from test_editorial_focus_recovery import approved, material


def cues():
    return [{"id": 0, "start": 10., "end": 12., "text": "这个比分是香蕉"},
            {"id": 1, "start": 13., "end": 14., "text": "我认真说"},
            {"id": 2, "start": 15., "end": 17., "text": "你说这个比分是香蕉？那我猜苹果"}]


def claim(kind="explicit_contextual_response"):
    return {"title_body": "这个比分是香蕉", "cover_text": "这个比分是香蕉",
            "language_claim": {"depends_on_unusual_wording": True, "claims": [
                {"expression": "这个比分是香蕉", "caption_ids": [0],
                 "confirmation": {"kind": kind, "quote": "你说这个比分是香蕉？那我猜苹果",
                                  "caption_ids": [2], "frame_indices": [0]}}]}}


def test_questioned_phrase_cannot_become_title_just_by_declaring_no_wordplay():
    value = claim()
    value["language_claim"] = {"depends_on_unusual_wording": False, "claims": []}
    with pytest.raises(ValueError, match="editorial_language_claim_unconfirmed"):
        validate_language_claim(value, cues(), [11], cues()[:1])
    value.update(title_body="预测比分的聊天", cover_text="预测比分")
    assert validate_language_claim(value, cues(), [11], cues()[:1])


@pytest.mark.parametrize("kind", ["asr_agreement", "same_asr", "generic_reaction", "audio_I_heard"])
def test_asr_agreement_and_generic_reactions_do_not_establish_intended_wording(kind):
    with pytest.raises(ValueError, match="editorial_language_claim_unconfirmed"):
        validate_language_claim(claim(kind), cues(), [11])


def test_distinct_nearby_explicit_response_can_establish_a_real_language_joke():
    assert validate_language_claim(claim(), cues(), [11], cues()[:1])
    value = claim()
    value["language_claim"]["claims"][0]["confirmation"].update(caption_ids=[1], quote="我认真说")
    with pytest.raises(ValueError, match="editorial_language_claim_unconfirmed"):
        validate_language_claim(value, cues(), [11])


def test_same_cue_or_distant_response_cannot_confirm_itself():
    value = claim()
    value["language_claim"]["claims"][0]["confirmation"].update(caption_ids=[0], quote="这个比分是香蕉")
    with pytest.raises(ValueError, match="editorial_language_claim_unconfirmed"):
        validate_language_claim(value, cues(), [11])
    rows = cues()
    rows[2].update(start=90, end=92)
    with pytest.raises(ValueError, match="editorial_language_claim_unconfirmed"):
        validate_language_claim(claim(), rows, [11])


def test_original_screen_text_must_be_a_real_contemporaneous_frame():
    value = claim("original_screen_text")
    assert validate_language_claim(value, cues(), [11])
    for times in ([], [60]):
        with pytest.raises(ValueError, match="editorial_language_claim_unconfirmed"):
            validate_language_claim(value, cues(), times)


def test_unique_issue_location_repair_preserves_words_severity_and_verdict():
    rows = [{"id": i, "start": i, "end": i + 1, "text": text}
            for i, text in enumerate(["先说", "完整", "四句", "原话", "结束"])]
    decision = {"ready": False, "subtitle_assessment": {"severity": "material", "core_meaning_clear": False,
        "issues": [{"caption_ids": [0, 2, 3], "observed_text": "先说完整四句原话", "kind": "garbled",
                    "impact": "material", "reason": "需要复核"}]}}
    before = deepcopy(decision)
    fixed, receipt = repair_issue_caption_ids(decision, rows)
    assert decision == before and fixed["ready"] is False
    assert fixed["subtitle_assessment"]["issues"][0]["caption_ids"] == [0, 1, 2, 3]
    fixed["subtitle_assessment"]["issues"][0]["caption_ids"] = [0, 2, 3]
    assert fixed == before and len(receipt["repairs"]) == 1


def test_ambiguous_issue_text_never_repoints_to_a_guessed_location():
    rows = cues() + [{"id": 3, "start": 18, "end": 20, "text": "这个比分是香蕉"}]
    value = {"subtitle_assessment": {"issues": [{"caption_ids": [100], "observed_text": "这个比分是香蕉"}]}}
    fixed, receipt = repair_issue_caption_ids(value, rows)
    assert fixed == value and receipt["repairs"] == []


async def test_reconsideration_cannot_promote_questioned_caption_into_a_hook(flow):
    first, second = material(flow), approved(flow)
    second.update(title_body="先把话说完，中间不能跳过", cover_text="先把话说完")
    flow.answers.extend([first, second])
    with pytest.raises(ValueError, match="editorial_language_claim_unconfirmed"):
        await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == 2 and not flow.validated


async def test_missing_language_audit_uses_same_single_retry_budget(flow):
    first, second = approved(flow), approved(flow)
    first.pop("language_claim")
    flow.answers.extend([first, second])
    _, review = await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == 2 and review["attempts"][0]["reason"] == "editorial_language_claim_invalid"
