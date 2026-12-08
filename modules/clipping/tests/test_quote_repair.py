from copy import deepcopy

import pytest

from clipper.live_publishing import check_evidence_quote
from clipper.quote_repair import diagnose_quote, repair_missing_caption_ids, quote_repair_feedback


def rows():
    return [
        {"id": 3, "start": 1, "end": 2, "text": "我之前一直没懂，"},
        {"id": 4, "start": 2, "end": 3, "text": "以为就是说，"},
        {"id": 5, "start": 3.1, "end": 4, "text": "给手保养一下，"},
        {"id": 6, "start": 4.2, "end": 5, "text": "然后滴点精油。"},
        {"id": 7, "start": 5.2, "end": 6, "text": "后面又聊了别的。"},
    ]


def decision():
    return {"ready": True, "caption_ids": [3, 6, 7],
            "evidence_quote": "我之前一直没懂，以为就是说，给手保养一下，然后滴点精油。",
            "title_body": "研究护肤品之后才懂了", "cover_text": "原来是这个意思",
            "tags": ["杂谈"], "tag_evidence": [{"tag": "杂谈", "caption_ids": [7]}]}


def test_fill_only_proven_interior_ids_and_preserve_full_decision():
    original, captions = decision(), rows()
    before, before_captions = deepcopy(original), deepcopy(captions)
    with pytest.raises(ValueError):
        check_evidence_quote(original["caption_ids"], original["evidence_quote"], captions)
    repaired, receipt = repair_missing_caption_ids(original, captions, check_evidence_quote)
    assert receipt["status"] == "repaired"
    assert receipt["added_caption_ids"] == [4, 5]
    assert receipt["matched_caption_ids"] == [3, 4, 5, 6]
    assert repaired == {**original, "caption_ids": [3, 4, 5, 6, 7]}
    assert original == before and captions == before_captions
    check_evidence_quote(repaired["caption_ids"], repaired["evidence_quote"], captions)
    assert repaired["tag_evidence"] is not original["tag_evidence"]


def test_valid_quote_is_unchanged_and_not_given_publication_approval():
    original = {**decision(), "caption_ids": [3, 4, 5, 6, 7]}
    repaired, receipt = repair_missing_caption_ids(original, rows(), check_evidence_quote)
    assert repaired == original
    assert receipt == {"version": 1, "status": "valid", "reason": "strict_quote_check_passed"}


@pytest.mark.parametrize("ids,missing", [
    ([3, 4, 5, 7], [6]),
    ([4, 5, 6, 7], [3]),
    ([4, 5, 7], [3, 6]),
])
def test_missing_first_or_last_split_cue_can_be_filled_from_exact_overlapping_quote(ids, missing):
    original = {**decision(), "caption_ids": ids}
    repaired, receipt = repair_missing_caption_ids(original, rows(), check_evidence_quote)
    assert repaired == {**original, "caption_ids": [3, 4, 5, 6, 7]}
    assert receipt["reason"] == "missing_boundary_caption_ids"
    assert receipt["added_caption_ids"] == missing
    check_evidence_quote(repaired["caption_ids"], repaired["evidence_quote"], rows())


@pytest.mark.parametrize("value", [False, None, 1, "true"])
def test_no_metadata_repair_can_promote_an_editorial_rejection(value):
    original = {**decision(), "ready": value}
    repaired, receipt = repair_missing_caption_ids(original, rows(), check_evidence_quote)
    assert repaired == original and receipt["reason"] == "editorial_not_ready"


@pytest.mark.parametrize("separator", [" ", "\n"])
def test_exact_legacy_boundary_separators_remain_supported(separator):
    captions = rows()
    original = {**decision(), "evidence_quote": separator.join(row["text"] for row in captions[:4])}
    repaired, receipt = repair_missing_caption_ids(original, captions, check_evidence_quote)
    assert receipt["status"] == "repaired"
    check_evidence_quote(repaired["caption_ids"], repaired["evidence_quote"], captions)


@pytest.mark.parametrize("ids,quote,reason", [
    ([3, 6], "我之前一直没懂，然后滴点精油。", "quote_skips_intervening_captions"),
    ([3, 6, 7], "我之前一直没懂，以为就是说，给手保养一下，然后滴点精油！", "quote_not_verbatim"),
    ([3, 6, 7], "我之前一直没懂，以为就是说，给脸保养一下，然后滴点精油。", "quote_not_verbatim"),
    ([7], decision()["evidence_quote"], "quote_does_not_overlap_cited_captions"),
    ([6, 3, 7], decision()["evidence_quote"], "reordered_caption_ids"),
    ([3, 3, 6], decision()["evidence_quote"], "invalid_quote_metadata"),
    ([3, True, 6], decision()["evidence_quote"], "invalid_quote_metadata"),
    ([3, 999], decision()["evidence_quote"], "invalid_quote_metadata"),
])
def test_no_rewrite_reordering_wrong_location_or_speech_splicing(ids, quote, reason):
    original = {**decision(), "caption_ids": ids, "evidence_quote": quote}
    repaired, receipt = repair_missing_caption_ids(original, rows(), check_evidence_quote)
    assert repaired == original and receipt["status"] == "unrepairable"
    assert receipt["reason"] == reason


@pytest.mark.parametrize("change", [
    {"start": 35, "end": 36},
    {"start": 2.9, "end": 4},
    {"start": float("nan")},
    {"end": None},
])
def test_exact_text_across_a_gap_overlap_or_invalid_clock_is_not_repaired(change):
    captions = rows()
    captions[2].update(change)
    repaired, receipt = repair_missing_caption_ids(decision(), captions, check_evidence_quote)
    assert repaired == decision()
    assert receipt["reason"] == "quote_crosses_timeline_gap"


def test_repeated_quote_cannot_select_an_unproven_occurrence():
    captions = rows()
    captions.extend({**row, "id": row["id"] + 10,
                     "start": row["start"] + 20, "end": row["end"] + 20} for row in rows())
    repaired, receipt = repair_missing_caption_ids(decision(), captions, check_evidence_quote)
    assert repaired == decision() and receipt["reason"] == "ambiguous_exact_quote"


def test_caller_policy_still_has_the_final_veto():
    def stricter_checker(*_):
        raise ValueError("independent_policy")
    repaired, receipt = repair_missing_caption_ids(decision(), rows(), stricter_checker)
    assert repaired == decision() and receipt["reason"] == "strict_checker_rejected_exact_match"


@pytest.mark.parametrize("captions", [None, [], [None],
    [{"id": 3, "text": "foo"}, {"id": 3, "text": "bar"}],
    [{"id": 3, "text": "x" * 1_000_001}],
])
def test_malformed_or_unbounded_captions_fail_closed(captions):
    receipt = diagnose_quote([3], "foo", captions, check_evidence_quote)
    assert receipt["reason"] == "invalid_quote_metadata"


def test_quote_size_limit_includes_whitespace():
    assert diagnose_quote([3], " " * 16000 + "我之前", rows(), check_evidence_quote)["reason"] == "invalid_quote_metadata"


def test_feedback_requests_full_review_and_never_selects_an_alternative_quote():
    original = {**decision(), "caption_ids": [3, 6],
                "evidence_quote": "我之前一直没懂，然后滴点精油。"}
    feedback = quote_repair_feedback(original, rows(), check_evidence_quote)
    assert feedback["diagnosis"] == "quote_skips_intervening_captions"
    assert feedback["requires_complete_validation"] is True
    assert "ready必须为false" in feedback["instruction"]
    assert "evidence_quote" not in feedback and "caption_ids" not in feedback and "ready" not in feedback
