from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest

from clipper import candidate_maturity as maturity
from clipper.detector import Detector
from clipper.store import Store


@pytest.fixture
def scene(tmp_path, monkeypatch):
    store = Store(tmp_path / "journal")
    sid = store.create_session(status="live", duration=180, minimum_score=88)["id"]
    store.add_segment(sid, 0, 180, tmp_path / "complete.ts")
    setup = store.add_event(sid, "transcript", 25, 35, "我以为这次不会忘记带伞。")
    closing = store.add_event(sid, "transcript", 90, 98, "结果我把垃圾袋带去了公司，最后还是淋雨了。")
    following = store.add_event(sid, "transcript", 130, 140, "故事讲完了，接下来我们开始今天的游戏。")
    proposal = {"start": 20., "end": 100., "peak": 94., "score": 88, "story_complete": True,
                "boundary_reason": "从出门带伞讲到到公司淋雨", "reason": "带错物品的完整趣事",
                "quote": "结果我把垃圾袋带去了公司，最后还是淋雨了。",
                "evidence_ids": [setup, closing], "focus_event_ids": [],
                "title_variants": ["带着垃圾袋出门了"], "cover_text": "又忘了带伞"}
    aid = store.add_anchor(sid, **proposal, status="candidate", origin="automatic", method="model",
                           review_reason=maturity.TAIL_REASON)["id"]
    settings = SimpleNamespace(data_dir=tmp_path, minimum_score=88, import_roots=(),
        model_config=lambda: {"base_url": "http://model.invalid/v1", "model": "test-model"})
    async def empty(*args, **kwargs): return {"anchors": []}
    monkeypatch.setattr(Detector, "_ask_model", empty)
    calls = []
    result = {"ready": True, "checks": {key: True for key in maturity.CHECKS},
              "closing_evidence_ids": [closing], "following_evidence_ids": [following],
              "reason": "故事已自然收尾，后续开始新游戏。"}
    async def review(*args):
        calls.append(args)
        return deepcopy(result)
    monkeypatch.setattr(maturity, "review_candidate", review)
    return SimpleNamespace(store=store, sid=sid, aid=aid, settings=settings,
        detector=Detector(settings, store), proposal=proposal, result=result, calls=calls,
        following=following, closing=closing)


async def test_mature_candidate_is_reviewed_without_rediscovery_and_resumes_before_job(scene):
    anchors = await scene.detector.analyze(scene.sid)
    assert [a["id"] for a in anchors] == [scene.aid]
    assert anchors[0]["status"] == "ready"
    assert anchors[0]["maturity_review"]["status"] == "approved"
    assert scene.calls[0][2]["end"] == 100
    assert any(e["id"] == scene.following for e in scene.calls[0][3])
    # A new detector after a process restart recovers approval without another
    # model call if no render job was created yet.
    detector = Detector(scene.settings, scene.store)
    assert [a["id"] for a in await detector.analyze(scene.sid)] == [scene.aid]
    assert len(scene.calls) == 1
    scene.store.create_job(scene.aid, scene.sid, anchor=anchors[0], options={})
    assert await detector.analyze(scene.sid) == []
    assert len(scene.calls) == 1


async def test_elapsed_time_without_completed_tail_does_not_approve(scene):
    assert await scene.detector.analyze(scene.sid, end=150) == []
    assert not scene.calls
    assert scene.store.anchor(scene.aid)["status"] == "candidate"


async def test_recording_gap_blocks_review(scene, tmp_path):
    scene.store.db.execute("DELETE FROM segments WHERE session_id=?", (scene.sid,))
    scene.store.db.commit()
    scene.store.add_segment(scene.sid, 0, 120, tmp_path / "one.ts")
    scene.store.add_segment(scene.sid, 130, 180, tmp_path / "two.ts")
    assert await scene.detector.analyze(scene.sid) == []
    assert not scene.calls


@pytest.mark.parametrize("patch", [
    {"score": 87}, {"end": 70}, {"story_complete": False}, {"editorial_locked": True},
    {"origin": "manual"}, {"method": "rules"}, {"evidence_ids": ["invented"]},
    {"quote": "没有说过的句子"},
])
async def test_ineligible_or_unverifiable_candidates_cannot_mature(scene, patch):
    scene.store.update_anchor(scene.aid, **patch)
    assert await scene.detector.analyze(scene.sid) == []
    assert not scene.calls


async def test_other_exported_interval_blocks_candidate(scene):
    other = scene.store.add_anchor(scene.sid, start=90, end=170)
    scene.store.create_job(other["id"], scene.sid, anchor=other, options={})
    assert await scene.detector.analyze(scene.sid) == []
    assert not scene.calls


async def test_even_subframe_overlap_is_not_reexported(scene):
    other = scene.store.add_anchor(scene.sid, start=99.99, end=170)
    scene.store.create_job(other["id"], scene.sid, anchor=other, options={})
    assert await scene.detector.analyze(scene.sid) == []
    assert not scene.calls


async def test_late_utterance_straddling_cut_boundary_blocks_maturity(scene):
    scene.store.add_event(scene.sid, "transcript", 18, 22, "晚到的语音跨过切入点。")
    assert await scene.detector.analyze(scene.sid) == []
    assert not scene.calls


@pytest.mark.parametrize("patch", [
    {"ready": False}, {"checks": {}}, {"closing_evidence_ids": []},
    {"closing_evidence_ids": ["invented"]}, {"following_evidence_ids": []},
    {"reason": ""},
])
async def test_model_approval_requires_checks_and_real_boundary_evidence(scene, patch):
    scene.result.update(patch)
    assert await scene.detector.analyze(scene.sid) == []
    assert scene.store.anchor(scene.aid)["maturity_review"]["status"] == "needs_changes"
    assert await scene.detector.analyze(scene.sid) == []
    assert len(scene.calls) == 1


async def test_candidate_can_mature_after_leaving_discovery_lookback(scene, tmp_path):
    scene.store.add_segment(scene.sid, 180, 2000, tmp_path / "later.ts")
    scene.store.update_session(scene.sid, duration=2000)
    # There need not be recent speech or a repeated nomination in this window.
    anchors = await scene.detector.analyze(scene.sid, start=1100, end=2000)
    assert [a["id"] for a in anchors] == [scene.aid]
    assert len(scene.calls) == 1


async def test_failed_request_retries_after_restart_with_backoff(scene, monkeypatch):
    clock = [1000.]
    monkeypatch.setattr(maturity.time, "time", lambda: clock[0])
    calls = []
    async def failing(*args):
        calls.append(1)
        raise httpx.ReadTimeout("unavailable")
    monkeypatch.setattr(maturity, "review_candidate", failing)
    assert await scene.detector.analyze(scene.sid) == []
    assert scene.store.anchor(scene.aid)["maturity_review"]["status"] == "retry"
    assert await Detector(scene.settings, scene.store).analyze(scene.sid) == []
    assert len(calls) == 1
    clock[0] += 121
    assert await Detector(scene.settings, scene.store).analyze(scene.sid) == []
    assert len(calls) == 2


async def test_manual_edit_during_review_cannot_be_overwritten(scene, monkeypatch):
    async def lock(*args):
        scene.store.update_anchor(scene.aid, editorial_locked=True, quote="人工修改")
        return scene.result
    monkeypatch.setattr(maturity, "review_candidate", lock)
    assert await scene.detector.analyze(scene.sid) == []
    anchor = scene.store.anchor(scene.aid)
    assert anchor["editorial_locked"] and anchor["quote"] == "人工修改"
    assert anchor["status"] == "candidate"


async def test_repeated_nomination_cannot_override_failed_tail_review(scene, monkeypatch):
    scene.result["ready"] = False
    async def same_story(*args): return {"anchors": [deepcopy(scene.proposal)]}
    monkeypatch.setattr(Detector, "_ask_model", same_story)
    assert await scene.detector.analyze(scene.sid) == []
    assert scene.store.anchor(scene.aid)["maturity_review"]["status"] == "needs_changes"
    assert await scene.detector.analyze(scene.sid) == []
    assert len(scene.calls) == 1


async def test_late_tail_evidence_allows_a_new_review_after_denial(scene):
    scene.result["ready"] = False
    assert await scene.detector.analyze(scene.sid) == []
    scene.result["ready"] = True
    scene.store.add_event(scene.sid, "transcript", 145, 150, "完全转到新的话题了。")
    anchors = await scene.detector.analyze(scene.sid)
    assert [a["id"] for a in anchors] == [scene.aid]
    assert len(scene.calls) == 2


async def test_each_pass_reviews_at_most_one_candidate(scene):
    scene.store.add_anchor(scene.sid, **{**scene.proposal, "start": 21.},
        status="candidate", origin="automatic", method="model", review_reason=maturity.TAIL_REASON)
    await scene.detector.analyze(scene.sid)
    assert len(scene.calls) == 1


async def test_http_review_sends_source_context_without_requesting_rediscovery(scene, monkeypatch):
    # Exercise the real request builder independently from the queue stub.
    import importlib
    real = importlib.reload(maturity)
    captured = []
    def handler(request):
        import json
        payload = json.loads(request.content)
        captured.append(payload)
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
            "message": {"content": json.dumps(scene.result, ensure_ascii=False)}}]})
    original = httpx.AsyncClient
    monkeypatch.setattr(real.httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    events = scene.store.events(scene.sid)
    result = await real.review_candidate(scene.detector, scene.settings.model_config(),
                                        scene.store.anchor(scene.aid), events, 160)
    assert result == scene.result
    assert "不重新发现或提名切片" in captured[0]["messages"][0]["content"]
    assert "开始今天的游戏" in captured[0]["messages"][1]["content"][0]["text"]
