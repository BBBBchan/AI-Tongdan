from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from clipper.review_repair import editorial_policy_retry
from test_live_publishing import report as subtitle_report


@pytest.fixture
def candidate(tmp_path):
    jid = "0123456789abcdef"
    folder = tmp_path / "exports" / jid
    folder.mkdir(parents=True)
    review = {"status": "held", "reason": "editorial_review_requires_changes",
              "validation_version": 5, "decision": {"ready": False}}
    job = {"id": jid, "status": "complete", "live_publication_review": deepcopy(review)}
    subtitles = subtitle_report()
    def save():
        (folder / "publication-review.json").write_text(json.dumps(review))
        (folder / "subtitle-review.json").write_text(json.dumps(subtitles))
    save()
    return SimpleNamespace(data=tmp_path, folder=folder, review=review, job=job,
                           subtitles=subtitles, save=save,
                           retry=lambda: editorial_policy_retry(tmp_path, job, 2))


def test_old_content_hold_only_gets_new_full_review_without_mutating_approval(candidate):
    c = candidate
    before_job = deepcopy(c.job)
    before_files = {p.name: p.read_bytes() for p in c.folder.iterdir()}
    assert c.retry()
    assert c.job == before_job and c.job["live_publication_review"]["status"] == "held"
    assert {p.name: p.read_bytes() for p in c.folder.iterdir()} == before_files


def test_quote_format_rejection_can_be_reassessed_as_content(candidate):
    c = candidate
    c.job["live_publication_review"]["reason"] = c.review["reason"] = "editorial_evidence_invalid"
    c.save()
    assert c.retry()


@pytest.mark.parametrize("where", ["job", "report", "history"])
def test_current_policy_attempt_is_never_retried_even_if_other_report_is_stale(candidate, where):
    c = candidate
    if where == "history":
        c.job["live_publication_review_history"] = [{"editorial_policy_version": 2, "status": "held"}]
    else:
        target = c.job["live_publication_review"] if where == "job" else c.review
        target["editorial_policy_version"] = 2
    c.save()
    assert not c.retry()


@pytest.mark.parametrize("reason", ["strong_asr_not_applied", "asr_tail_missing", "source_overlap",
    "editorial_numeric_claim_without_evidence", "session_model_profile_unavailable"])
def test_other_holds_do_not_become_minor_subtitle_errors(candidate, reason):
    c = candidate
    c.job["live_publication_review"]["reason"] = c.review["reason"] = reason
    c.save()
    assert not c.retry()


@pytest.mark.parametrize("change", ["fallback", "missing_speech", "caption_text", "policy_mismatch"])
def test_complete_transcription_is_still_required(candidate, change):
    c = candidate
    if change == "fallback":
        c.subtitles.update(status="fallback", applied=False)
    elif change == "missing_speech":
        c.subtitles["words"] = c.subtitles["words"][:2]
        c.subtitles["text"] = "说话说话"
        c.subtitles["reviewed_subtitles"] = c.subtitles["reviewed_subtitles"][:2]
    elif change == "caption_text":
        c.subtitles["reviewed_subtitles"][0]["text"] = "未识别的不同台词"
    else:
        c.subtitles.update(version=3, language_policy="fixed", requested_language="Chinese")
    c.save()
    assert not c.retry()


@pytest.mark.parametrize("status", ["rendering", "failed"])
def test_incomplete_job_is_not_a_policy_retry(candidate, status):
    candidate.job["status"] = status
    assert not candidate.retry()


def test_stale_or_unsafe_artifacts_cannot_admit(candidate, tmp_path):
    c = candidate
    c.review["reason"] = "source_overlap"
    c.save()
    assert not c.retry()
    c.review["reason"] = c.job["live_publication_review"]["reason"]
    c.save()
    path = c.folder / "subtitle-review.json"
    outside = tmp_path / "outside.json"
    path.rename(outside)
    path.symlink_to(outside)
    assert not c.retry()


@pytest.mark.parametrize("version", [True, 0, None, "1"])
def test_malformed_policy_versions_do_not_admit(candidate, version):
    candidate.job["live_publication_review"]["editorial_policy_version"] = version
    assert not candidate.retry()
