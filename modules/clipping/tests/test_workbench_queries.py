"""The browser should not retrieve audit/audio payloads to draw a list."""
import json
import sqlite3

from fastapi.testclient import TestClient
import pytest

from clipper.config import Settings
from clipper.server import create_app
from clipper.workbench_queries import WorkbenchQueries


@pytest.fixture
def workbench(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, import_roots=(tmp_path,)))
    store = app.state.store
    # Construct only an isolated Store; these queries must never construct one.
    with TestClient(app) as client:
        yield client, store, WorkbenchQueries(tmp_path)


def test_summary_pages_sessions_without_global_audits_and_keeps_old_api(workbench):
    client, store, query = workbench
    for i in range(45):
        session = store.create_session(title=f"session {i}", streamer="主播", mode="file",
                                       created_at=i, status="live" if i == 44 else "ready",
                                       asr={"trace": "large-private-model-response" * 1000})
    anchor = store.add_anchor(session["id"], start=1, end=90, title="sample")
    job = store.create_job(anchor["id"], session["id"], status="complete",
                          evidence_snapshot={"raw": "large-private-model-response" * 1000})
    store.create_publication(job["id"], status="published", uploaded_video={"private": "upload-info"})
    original = client.get("/api/state").json()
    assert len(original["sessions"]) == 45 and original["jobs"][0]["evidence_snapshot"]
    first = client.get("/api/workbench/state?limit=20").json()
    second = client.get("/api/workbench/state?limit=20&offset=20").json()
    last = client.get("/api/workbench/state?limit=20&offset=40").json()
    assert first["counts"] == {"sessions": 45, "live": 1, "anchors": 1, "jobs": 1}
    assert first["pagination"] == {"total": 45, "limit": 20, "offset": 0, "has_more": True}
    assert len(last["sessions"]) == 5 and not last["pagination"]["has_more"]
    ids = [s["id"] for page in (first, second, last) for s in page["sessions"]]
    assert len(set(ids)) == 45
    assert not {"anchors", "jobs", "publications", "collections"} & first.keys()
    assert "large-private-model-response" not in json.dumps(first)
    live = client.get("/api/workbench/state?live_only=true").json()
    assert live["pagination"]["total"] == 1 and live["sessions"][0]["id"] == session["id"]
    assert client.get("/api/workbench/state?limit=101").status_code == 422
    assert client.get("/api/workbench/state?offset=-1").status_code == 422


def test_search_is_literal_and_queries_do_not_reset_live_state(workbench):
    client, store, query = workbench
    target = store.create_session(title="百分百100%", streamer="名字_甲", status="live", duration=7)
    store.create_session(title="1000", streamer="名字乙")
    assert client.get("/api/workbench/state?q=%25").json()["pagination"]["total"] == 1
    assert client.get("/api/workbench/state?q=_").json()["sessions"][0]["id"] == target["id"]
    assert client.get("/api/workbench/state?q=名字").json()["pagination"]["total"] == 2
    with query.connection() as db:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM sessions")
    assert store.session(target["id"])["status"] == "live"


def test_detail_keeps_editor_fields_and_media_clock_without_event_or_model_blobs(workbench):
    client, store, query = workbench
    s = store.create_session(title="观看切片", mode="live", duration=50, status="live",
                             latest_frame="/private/frame.jpg", publish_profile={"tid": 21})
    anchor = store.add_anchor(s["id"], start=5, end=45, title="编辑", focus_event_ids=["f"*16],
                             focus_region={"x": .1}, evidence_snapshot={"large": "do-not-send"})
    job = store.create_job(anchor["id"], s["id"], status="complete", anchor=anchor,
                          live_publication_review={"status": "held", "reason": "review_invalid", "attempts": ["secret"]},
                          evidence_snapshot={"large": "do-not-send"}, video_url="/api/exports/x/clip.mp4")
    store.create_publication(job["id"], status="published", url="https://www.bilibili.com/video/BVtest",
                             series={"status": "added", "name": "主播切片", "raw": "do-not-send"},
                             uploaded_video={"credentials": "do-not-send"})
    store.add_segment(s["id"], 5, 15, "/private/a.ts", {"raw": "do-not-send"})
    store.add_segment(s["id"], 20, 30, "/private/b.ts")
    store.add_segment(s["id"], 30, 40, "/private/removed.ts", {"retention_removed": True})
    store.add_event(s["id"], "danmaku", 12, 12, "哈哈", {"trace": "do-not-send"})
    detail = client.get(f"/api/workbench/sessions/{s['id']}").json()
    assert detail["events"] == []
    assert detail["session"]["publish_profile"] == {"tid": 21}
    assert detail["anchors"][0]["focus_event_ids"] == ["f"*16]
    assert detail["jobs"][0]["live_publication_review"] == {"status": "held", "reason": "review_invalid"}
    assert detail["jobs"][0]["title"] == "编辑"
    assert detail["publications"][0]["series"] == {"status": "added", "name": "主播切片"}
    assert detail["media_url"].endswith("/hls/index.m3u8")
    assert detail["playback_segments"] == [
        {"media_start": 0, "media_end": 10, "start": 5, "end": 15},
        {"media_start": 10, "media_end": 20, "start": 20, "end": 30}]
    assert len(detail["heatmap"]) == 1 and detail["heatmap"][0]["count"] == 1
    assert "do-not-send" not in json.dumps(detail) and "/private" not in json.dumps(detail)
    poll = client.get(f"/api/workbench/sessions/{s['id']}?include_playback=false").json()
    assert not poll["playback_included"] and "segments" not in poll and "playback_segments" not in poll
    assert client.get("/api/workbench/sessions/missing").status_code == 404


def test_events_are_bounded_filtered_and_selected_danmaku_remain_accessible(workbench):
    client, store, query = workbench
    s = store.create_session(title="events", duration=100)
    other = store.create_session(title="other")
    for i in range(50):
        store.add_event(s["id"], "frame", i, i, "frame", {"base64": "huge"})
        store.add_event(s["id"], "danmaku", i, i, f"chat {i}", {"trace": "huge"})
    transcript = store.add_event(s["id"], "transcript", 8, 12, "boundary utterance",
                                 {"role": "unknown", "speaker_uncertain": True, "trace": "huge"})
    selected = store.add_event(s["id"], "danmaku", 49, 49, "selected")
    wrong = store.add_event(other["id"], "danmaku", 12, 12, "other session")
    path = f"/api/workbench/sessions/{s['id']}/events?start=10&end=20&limit=4&selected_ids={selected},{wrong}"
    first = client.get(path).json(); second = client.get(path + "&offset=4").json()
    assert first["pagination"] == {"total": 12, "offset": 0, "limit": 4, "has_more": True}
    assert transcript in [e["id"] for e in first["events"]]
    assert first["events"][0]["data"] == {"role": "unknown", "speaker_uncertain": 1}
    assert {e["id"] for e in first["events"]}.isdisjoint(e["id"] for e in second["events"])
    assert [e["id"] for e in first["selected_events"]] == [selected]
    assert all(e["kind"] != "frame" for e in first["events"])
    assert "huge" not in json.dumps(first)
    for suffix in ["start=21&end=20", "start=nan", "end=inf", "limit=201", "selected_ids=bad"]:
        assert client.get(f"/api/workbench/sessions/{s['id']}/events?{suffix}").status_code == 422
    assert client.get("/api/workbench/sessions/missing/events").status_code == 404
