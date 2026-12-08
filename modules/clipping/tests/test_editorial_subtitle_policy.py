from copy import deepcopy
import json

import pytest

from clipper.editorial_policy import (EDITORIAL_POLICY_VERSION, MATERIAL_KINDS,
                                     subtitle_assessment, minor_reconsideration_feedback)
from clipper.live_publishing import validate_editorial
from test_editorial_quote_recovery_flow import flow


def assessment(kind="homophone", *, severity="minor", clear=True, cue_id=0,
               observed="先把话说完，", impact="minor"):
    return {"severity": severity, "core_meaning_clear": clear, "issues": [
        {"caption_ids": [cue_id], "observed_text": observed, "kind": kind,
         "impact": impact, "reason": "孤立错字不影响明确的核心意思"}]}


def captions(flow):
    return [{**row, "id": i} for i, row in enumerate(flow.report["reviewed_subtitles"])]


@pytest.mark.parametrize("kind", ["homophone", "typo", "peripheral_name", "punctuation", "line_break", "tail_filler"])
def test_explicit_minor_errors_allow_otherwise_valid_editorial(flow, kind):
    candidate = {**flow.result, "subtitle_assessment": assessment(kind)}
    metadata, review = validate_editorial(candidate, flow.session, flow.job, captions(flow), [{"id": 21}])
    assert review["status"] == "ready" and metadata["title"].endswith(candidate["title_body"])
    assert review["editorial_policy_version"] == EDITORIAL_POLICY_VERSION
    assert review["subtitle_assessment"]["severity"] == "minor"


@pytest.mark.parametrize("kind", sorted(MATERIAL_KINDS))
def test_core_errors_cannot_be_approved_by_labelling_them_minor(flow, kind):
    candidate = {**flow.result, "subtitle_assessment": assessment(kind)}
    with pytest.raises(ValueError, match="editorial_material_subtitle_error"):
        validate_editorial(candidate, flow.session, flow.job, captions(flow), [{"id": 21}])
    assert minor_reconsideration_feedback({**candidate, "ready": False}, captions(flow)) is None


def test_explicit_unclear_core_meaning_blocks_ready(flow):
    candidate = {**flow.result, "subtitle_assessment": assessment("uncertain_core_fact", severity="material", clear=False)}
    with pytest.raises(ValueError, match="editorial_material_subtitle_error"):
        validate_editorial(candidate, flow.session, flow.job, captions(flow), [{"id": 21}])


def test_too_many_small_issues_are_not_a_very_small_error_allowance(flow):
    value = assessment()
    value["issues"] *= 4
    candidate = {**flow.result, "subtitle_assessment": value}
    with pytest.raises(ValueError, match="editorial_material_subtitle_error"):
        validate_editorial(candidate, flow.session, flow.job, captions(flow), [{"id": 21}])


@pytest.mark.parametrize("change", [
    {"caption_ids": [999]}, {"caption_ids": [True]}, {"caption_ids": [0, 2]},
    {"caption_ids": [0, 1]},  # The observed text only touches cue 0.
    {"observed_text": "这个词只出现在旧版online识别中"},
    {"kind": "anything_is_minor"}, {"kind": []}, {"impact": {}}, {"impact": "harmless"}, {"reason": ""},
])
def test_issue_audit_cannot_invent_locations_or_current_caption_text(flow, change):
    value = assessment()
    value["issues"][0].update(change)
    with pytest.raises(ValueError, match="editorial_subtitle_assessment_invalid"):
        subtitle_assessment({"subtitle_assessment": value}, captions(flow))


def test_observed_fragment_can_cross_actual_adjacent_caption_boundary(flow):
    value = assessment(observed="说完，中间不能")
    value["issues"][0]["caption_ids"] = [0, 1]
    assert subtitle_assessment({"subtitle_assessment": value}, captions(flow))["severity"] == "minor"


@pytest.mark.parametrize("value", [None, [], {}, {"severity": []}, {"severity": {}, "core_meaning_clear": True, "issues": []}])
def test_malformed_assessment_types_have_a_fixed_auditable_validation_code(flow, value):
    with pytest.raises(ValueError, match="editorial_subtitle_assessment_invalid"):
        subtitle_assessment({"subtitle_assessment": value}, captions(flow))


def test_missing_new_model_field_preserves_previous_checks_and_audits_gap(flow):
    legacy = {key: value for key, value in flow.result.items() if key != "subtitle_assessment"}
    _, review = validate_editorial(legacy, flow.session, flow.job, captions(flow), [{"id": 21}])
    assert review["subtitle_assessment"]["status"] == "not_provided"
    assert review["editorial_policy_version"] == EDITORIAL_POLICY_VERSION


def test_minor_subtitle_allowance_does_not_relax_title_numeric_evidence(flow):
    candidate = {**flow.result, "title_body": "密码254成功解开了", "subtitle_assessment": assessment()}
    with pytest.raises(ValueError, match="editorial_numeric_claim_without_evidence"):
        validate_editorial(candidate, flow.session, flow.job, captions(flow), [{"id": 21}])


def test_short_real_quote_may_coexist_with_separate_fact_caption_ids(flow):
    # The quote proves only one fact; other IDs remain independent evidence.
    candidate = {**flow.corrected, "caption_ids": [0, 2], "subtitle_assessment": assessment()}
    _, review = validate_editorial(candidate, flow.session, flow.job, captions(flow), [{"id": 21}])
    assert review["caption_ids"] == [0, 2] and review["evidence_quote"] == flow.corrected["evidence_quote"]


async def test_minor_rejection_gets_one_reconsideration_with_full_context_and_audit(flow):
    first = {**flow.result, "ready": False, "subtitle_assessment": assessment()}
    second = {**flow.result, "subtitle_assessment": assessment()}
    flow.answers.extend([first, second])
    _, review = await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == 2 and len(flow.validated) == 1
    assert flow.calls[1]["messages"][:2] == flow.calls[0]["messages"]
    feedback = json.loads(flow.calls[1]["messages"][-1]["content"])
    assert feedback["error"] == "editorial_minor_subtitle_reconsideration"
    assert feedback["requires_complete_validation"] is True
    info = json.loads(flow.calls[0]["messages"][1]["content"][0]["text"])
    assert info["editorial_policy_version"] == EDITORIAL_POLICY_VERSION
    assert review["decision"] == second and review["subtitle_assessment"]["severity"] == "minor"
    assert review["attempts"][0]["decision"] == first
    assert all(row["editorial_policy_version"] == EDITORIAL_POLICY_VERSION for row in review["attempts"])
    assert json.loads((flow.folder / "publication-review.json").read_text()) == review


@pytest.mark.parametrize("second", ["still_refused", "quote_error", "numeric_error"])
async def test_minor_reconsideration_never_auto_approves_or_allocates_third_request(flow, second):
    first = {**flow.result, "ready": False, "subtitle_assessment": assessment()}
    answer, error = {
        "still_refused": (first, "editorial_review_requires_changes"),
        "quote_error": (flow.spliced, "editorial_evidence_invalid"),
        "numeric_error": ({**flow.result, "title_body": "密码254"}, "editorial_numeric_claim_without_evidence"),
    }[second]
    flow.answers.extend([first, answer])
    with pytest.raises(ValueError, match=error):
        await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == 2 and not flow.validated
    saved = json.loads((flow.folder / "publication-review.json").read_text())
    assert saved["editorial_policy_version"] == EDITORIAL_POLICY_VERSION and saved["status"] == "held"
    assert len(saved["attempts"]) == 2


async def test_quote_repair_and_minor_reconsideration_share_one_retry_budget(flow):
    second = {**flow.corrected, "ready": False, "subtitle_assessment": assessment()}
    flow.answers.extend([flow.spliced, second])
    with pytest.raises(ValueError, match="editorial_review_requires_changes"):
        await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == 2 and not flow.validated


async def test_material_caption_defect_remains_held_after_one_independent_reconsideration(flow):
    first = {**flow.result, "ready": False,
             "subtitle_assessment": assessment("garbled", severity="material", clear=False, impact="material")}
    flow.answers.extend([first, first])
    with pytest.raises(ValueError, match="editorial_material_subtitle_error"):
        await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == 2 and not flow.validated
    saved = json.loads((flow.folder / "publication-review.json").read_text())
    assert saved["subtitle_assessment"]["severity"] == "material"
    assert saved["editorial_policy_version"] == EDITORIAL_POLICY_VERSION


async def test_malformed_assessment_is_saved_for_diagnosis_without_becoming_approval(flow):
    malformed = assessment()
    malformed["issues"][0].update(caption_ids=[10000], observed_text="这段文字根本不存在")
    first = {**flow.result, "subtitle_assessment": malformed}
    flow.answers.extend([first, first])
    with pytest.raises(ValueError, match="editorial_subtitle_assessment_invalid"):
        await flow.controller.review(flow.job, flow.session)
    saved = json.loads((flow.folder / "publication-review.json").read_text())
    assert saved["subtitle_assessment"]["status"] == "invalid"
    assert saved["decision"]["subtitle_assessment"] == malformed
    assert len(flow.calls) == 2 and not flow.validated
