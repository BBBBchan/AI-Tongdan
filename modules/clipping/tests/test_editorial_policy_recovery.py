import asyncio

import pytest

from clipper.editorial_policy import EDITORIAL_POLICY_VERSION
from clipper.live_publishing import atomic_json
from test_live_publishing import setup, arm


def held_review():
    return {"status": "held", "reason": "editorial_review_requires_changes", "validation_version": 5}


async def test_cancelled_historical_policy_retry_is_consumed_before_model_request(setup):
    s = setup
    arm(s, True)
    s.store.job("j")["live_publication_review"] = held_review()
    s.ctl.validation_retry_candidate = lambda job: job["live_publication_review"].get("editorial_policy_version", 1) < 2
    calls = []
    async def review(*args):
        in_progress = s.store.job("j")["live_publication_review"]
        assert in_progress["editorial_policy_version"] == EDITORIAL_POLICY_VERSION
        assert in_progress["retry_from_held"] is True
        calls.append(1)
        raise asyncio.CancelledError()
    s.ctl.review = review
    with pytest.raises(asyncio.CancelledError):
        await s.ctl.process("j")
    await s.ctl.tick()
    state = s.store.job("j")["live_publication_review"]
    assert len(calls) == 1 and not s.publisher.calls
    assert state["status"] == "held" and state["editorial_policy_version"] == EDITORIAL_POLICY_VERSION
    assert state["reason"] == "editorial_policy_review_interrupted"


@pytest.mark.parametrize("status", ["reviewing", "ready"])
async def test_interrupted_historical_retry_does_not_become_fresh_work_after_restart(setup, status):
    s = setup
    arm(s, True)
    s.store.job("j")["live_publication_review"] = {
        "status": status, "editorial_policy_version": EDITORIAL_POLICY_VERSION, "retry_from_held": True}
    async def never(*args):
        raise AssertionError("bounded historical retry must not repeat after restart")
    s.ctl.review = never
    await s.ctl.tick()
    state = s.store.job("j")["live_publication_review"]
    assert state["status"] == "held" and state["reason"] == "editorial_policy_review_interrupted"
    assert not s.publisher.calls


async def test_interrupted_fresh_review_retains_ordinary_restart_behavior(setup):
    s = setup
    arm(s, True)
    s.store.job("j")["live_publication_review"] = {
        "status": "reviewing", "editorial_policy_version": EDITORIAL_POLICY_VERSION, "retry_from_held": False}
    async def review(*args): return {"title": "approved"}, {"status": "ready", "cover_text": "approved"}
    async def apply(*args): pass
    s.ctl.review, s.ctl.apply_review = review, apply
    await s.ctl.tick()
    assert s.store.job("j")["live_publication_review"]["status"] == "submitted"
    assert s.store.job("j")["live_publication_review"]["editorial_policy_version"] == EDITORIAL_POLICY_VERSION
    assert s.publisher.calls == [("enqueue", "j", True), ("run", "p")]


async def test_failure_summary_keeps_current_subtitle_assessment_and_policy_version(setup):
    import time
    s = setup
    arm(s, True)
    assessment = {"severity": "material", "core_meaning_clear": False, "issues": []}
    async def review(*args):
        atomic_json(s.settings.data_dir / "exports/j/publication-review.json", {
            "editorial_policy_version": EDITORIAL_POLICY_VERSION, "checked_at": time.time(),
            "subtitle_assessment": assessment})
        raise ValueError("editorial_material_subtitle_error")
    s.ctl.review = review
    await s.ctl.process("j")
    state = s.store.job("j")["live_publication_review"]
    assert state["editorial_policy_version"] == EDITORIAL_POLICY_VERSION
    assert state["subtitle_assessment"] == assessment
    assert state["status"] == "held" and not s.publisher.calls


@pytest.mark.parametrize("session_status,allowed", [("live", True), ("reconnecting", True), ("ended", False)])
def test_retired_extra_model_profile_does_not_receive_historical_retries(setup, monkeypatch, session_status, allowed):
    s = setup
    s.store.session("s").update(model_profile="extra", status=session_status)
    monkeypatch.setattr("clipper.review_repair.bounded_validation_retry", lambda *a, **k: True)
    assert s.ctl.validation_retry_candidate(s.store.job("j")) is allowed


def test_default_profile_can_recheck_history_after_stream_ended(setup, monkeypatch):
    s = setup
    s.store.session("s")["status"] = "ended"
    monkeypatch.setattr("clipper.review_repair.bounded_validation_retry", lambda *a, **k: True)
    assert s.ctl.validation_retry_candidate(s.store.job("j")) is True
