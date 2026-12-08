"""Bounded full reconsideration without publishing or relabelling defects."""
from copy import deepcopy
import json

import pytest

from clipper.editorial_policy import EDITORIAL_POLICY_VERSION, review_outcome
from clipper.live_publishing import editorial_frame_times, editorial_frame_context, validate_editorial, validate_content_focus
from clipper.review_repair import editorial_policy_retry
from test_editorial_quote_recovery_flow import flow
from test_editorial_policy_retry import candidate
from test_editorial_subtitle_policy import assessment, captions


def focus():
    return {"format": "reaction", "watchpoint": "看完整句话后，前后意思才连上",
            "essential_facts": [{"fact": "前后两句之间还有一句不能跳过",
                                  "caption_ids": [0, 1, 2], "frame_indices": []}]}


def approved(flow):
    return {**flow.result, "content_focus": focus(),
            "subtitle_assessment": {"severity": "none", "core_meaning_clear": True, "issues": []}}


def material(flow):
    return {**flow.result, "ready": False, "reason": "前一轮把口语分行判断成核心缺漏",
            "subtitle_assessment": assessment("major_omission", severity="material", clear=False, impact="material")}


async def test_wrong_material_label_gets_fresh_evidence_based_review_without_previous_answer(flow):
    first, second = material(flow), approved(flow)
    flow.answers.extend([first, second])
    metadata, review = await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == 2 and len(flow.validated) == 1
    assert [m["role"] for m in flow.calls[1]["messages"]] == ["system", "user", "user"]
    assert flow.calls[1]["messages"][:2] == flow.calls[0]["messages"]
    assert first["reason"] not in json.dumps(flow.calls[1], ensure_ascii=False)
    feedback = json.loads(flow.calls[1]["messages"][-1]["content"])
    assert feedback["independent_review"] and feedback["requires_content_focus"]
    assert review["decision"] == second and review["attempts"][0]["decision"] == first
    assert review["outcome"] == "ready" and metadata["title"].endswith(second["title_body"])


@pytest.mark.parametrize("error", ["editorial_response_invalid", "editorial_review_truncated"])
async def test_model_output_failure_gets_one_complete_review_with_audit(flow, error):
    flow.answers.extend([ValueError(error), approved(flow)])
    _, review = await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == 2 and review["attempts"][0]["reason"] == error
    assert "decision" not in review["attempts"][0]
    assert review["outcome"] == "ready"


async def test_invalid_issue_locations_require_new_complete_review_not_auto_repair(flow):
    first = material(flow)
    first["subtitle_assessment"]["issues"][0]["caption_ids"] = [0, 2]
    flow.answers.extend([first, approved(flow)])
    _, review = await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == 2 and review["attempts"][0]["decision"] == first
    assert review["attempts"][0]["reason"] == "editorial_material_subtitle_error"
    assert review["attempts"][0]["issue_location_repair"]["status"] == "repaired_unique_exact_locations"


async def test_first_pass_without_focus_must_be_completed_by_a_new_review(flow):
    first = approved(flow)
    first.pop("content_focus")
    flow.answers.extend([first, approved(flow)])
    _, review = await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == 2 and len(flow.validated) == 1
    assert review["attempts"][0]["reason"] == "editorial_content_focus_invalid"


@pytest.mark.parametrize("change,error", [
    ("only_ready", "editorial_material_subtitle_error"),
    ("drop_assessment", "editorial_subtitle_assessment_invalid"),
    ("drop_focus", "editorial_content_focus_invalid"),
    ("invent_focus_ids", "editorial_content_focus_invalid"),
    ("invent_number", "editorial_numeric_claim_without_evidence"),
])
async def test_reconsideration_cannot_approve_by_flipping_ready_or_dropping_evidence(flow, change, error):
    first, second = material(flow), approved(flow)
    if change == "only_ready":
        second = {**first, "ready": True, "content_focus": focus()}
    elif change == "drop_assessment":
        second.pop("subtitle_assessment")
    elif change == "drop_focus":
        second.pop("content_focus")
    elif change == "invent_focus_ids":
        second["content_focus"]["essential_facts"][0]["caption_ids"] = [10000]
    else:
        second["title_body"] = "猜出密码254"
    flow.answers.extend([first, second])
    with pytest.raises(ValueError, match=error):
        await flow.controller.review(flow.job, flow.session)
    saved = json.loads((flow.folder / "publication-review.json").read_text())
    assert len(flow.calls) == 2 and not flow.validated and len(saved["attempts"]) == 2
    assert saved["status"] == "held" and saved["reason"] == error


@pytest.mark.parametrize("reason", ["editorial_material_subtitle_error", "editorial_subtitle_assessment_invalid"])
def test_old_policy_two_rejections_get_one_new_review_and_never_again(candidate, reason):
    c = candidate
    c.job["live_publication_review"].update(reason=reason, editorial_policy_version=2)
    c.review.update(reason=reason, editorial_policy_version=2)
    c.save()
    before = deepcopy(c.job)
    assert editorial_policy_retry(c.data, c.job, EDITORIAL_POLICY_VERSION)
    assert c.job == before
    c.job["live_publication_review"]["editorial_policy_version"] = EDITORIAL_POLICY_VERSION
    assert not editorial_policy_retry(c.data, c.job, EDITORIAL_POLICY_VERSION)


def test_peak_frame_neighborhood_uses_source_clock_and_keeps_old_indices():
    times = editorial_frame_times(90, {"start": 1000, "peak": 1045})
    assert times[:4] == [9, 36, 63, 89.85]
    assert times[4:] == [43, 44.3, 45.7, 47]
    for anchor in ({}, {"start": 1000, "peak": 45}, {"start": 0, "peak": float("nan")},
                   {"start": 0, "peak": True}, {"start": "0", "peak": 45}):
        assert editorial_frame_times(90, anchor) == times[:4]
    clipped = editorial_frame_times(90, {"start": 1000, "peak": 1000})
    assert all(0 <= x <= 89.85 for x in clipped) and len(clipped) <= 8
    assert len(set(clipped)) == len(clipped)


def test_visual_context_does_not_link_a_later_drawing_frame_to_earlier_conversation():
    cues = [{"id": 3, "start": 33., "end": 35., "text": "聊宠物叫什么名字"},
            {"id": 8, "start": 72., "end": 74., "text": "这个简笔画不像车"},
            {"id": 9, "start": 76., "end": 77., "text": "给轮子补上细节"}]
    result = editorial_frame_context([34., 74., 89.], cues)
    assert result == [{"frame_index": 0, "time": 34., "nearby_caption_ids": [3]},
                      {"frame_index": 1, "time": 74., "nearby_caption_ids": [8, 9]},
                      {"frame_index": 2, "time": 89., "nearby_caption_ids": []}]


async def test_review_sends_labeled_peak_frames_and_keeps_draft_unverified(flow):
    flow.job["anchor"].update(peak=55, title="AI画的车", reason="未经核验的草稿")
    flow.answers.append(approved(flow))
    _, review = await flow.controller.review(flow.job, flow.session)
    content = flow.calls[0]["messages"][1]["content"]
    info = json.loads(content[0]["text"])
    assert len(content) == 9 and len(info["frame_times"]) == 8
    assert info["candidate_anchor_unverified"]["title"] == "AI画的车"
    assert info["visual_evidence"]["continuous_video_provided"] is False
    assert info["visual_evidence"]["peak_neighborhood_indices"] == [4, 5, 6, 7]
    assert len(info["frame_context"]) == len(info["frame_times"])
    assert review["frame_times"] == info["frame_times"]


async def test_old_asr_has_one_labeled_copy_without_detector_reason_or_selected_transcript_duplicates(flow):
    flow.job["anchor"].update(title="候选标题待核验", reason="旧候选理由重复错词")
    flow.job["evidence_snapshot"] = [
        {"kind": "transcript", "text": "选片旧转写重复错词"},
        {"kind": "danmaku", "text": "实际观众回应", "id": "chat-1"},
        {"kind": "frame", "text": "实际画面观察", "id": "frame-1"}]
    flow.answers.append(approved(flow))
    await flow.controller.review(flow.job, flow.session)
    encoded = flow.calls[0]["messages"][1]["content"][0]["text"]
    info = json.loads(encoded)
    assert "旧候选理由重复错词" not in encoded and "选片旧转写重复错词" not in encoded
    assert info["candidate_anchor_unverified"] == {"title": "候选标题待核验"}
    assert info["earlier_live_asr_unverified"] == flow.report["original_subtitles"]
    assert [row["text"] for row in info["final_aligned_captions"]] == [
        row["text"] for row in flow.report["reviewed_subtitles"]]
    assert [row["kind"] for row in info["selected_evidence"]] == ["danmaku", "frame"]


def test_evidence_can_only_reference_actually_supplied_frames(flow):
    answer = approved(flow)
    answer["content_focus"]["essential_facts"][0].update(caption_ids=[], frame_indices=[7])
    answer.update(tags=["绘画"], tag_evidence=[{"tag": "绘画", "caption_ids": [], "frame_indices": [7]}])
    args = (answer, flow.session, flow.job, captions(flow), [{"id": 21}])
    assert validate_editorial(*args, frame_count=8)[1]["status"] == "ready"
    with pytest.raises(ValueError, match="editorial_content_focus_invalid"):
        validate_editorial(*args, frame_count=4)
    answer["content_focus"] = focus()
    with pytest.raises(ValueError, match="editorial_tag_without_evidence"):
        validate_editorial(*args, frame_count=4)


@pytest.mark.parametrize("value", [None, [], {"format": []}, {"format": "reaction"},
                                   {"format": "reaction", "watchpoint": "看点", "essential_facts": [None]}])
def test_malformed_focus_has_fixed_failure_code(value):
    with pytest.raises(ValueError, match="editorial_content_focus_invalid"):
        validate_content_focus(value, [], 4)


def test_review_failure_and_policy_holds_have_distinct_outcomes():
    assert review_outcome("editorial_subtitle_assessment_invalid") == "review_incomplete"
    assert review_outcome("editorial_material_subtitle_error") == "content_held"
    assert review_outcome("source_overlap") == "publication_held"
    assert review_outcome("duplicate_video") == "publication_held"
