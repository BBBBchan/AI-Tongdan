from copy import deepcopy
import hashlib
import json

import pytest

from scripts.run_publication_retries import RetryError, RetryWorker, Workbench, validate_plan


class FakeAPI:
    def __init__(self, publications, jobs):
        self.publications, self.jobs = publications, jobs
        self.account = {"logged_in": True, "uid": 42}
        self.calls = []
        self.post_behavior = "accepted"

    def get(self, path):
        if path == "/api/publications":
            return {"publications": deepcopy(list(self.publications.values()))}
        if path == "/api/publishing/account":
            return deepcopy(self.account)
        return deepcopy(self.jobs[path.rsplit("/", 1)[1]])

    def submit(self, item):
        self.calls.append(deepcopy(item))
        row = self.publications[item["publication_id"]]
        if self.post_behavior == "timeout_unchanged":
            raise TimeoutError("not safe to print")
        row["status"] = "queued"
        if self.post_behavior == "timeout_after_enqueue":
            raise TimeoutError("response lost")
        return deepcopy(row)


@pytest.fixture
def fixture(tmp_path):
    exports = tmp_path / "exports"
    metadata = {"title": "【主播】一个有据可查的看点", "description": "来源说明", "tags": ["直播切片"],
                "source": "https://live.bilibili.com/123", "tid": 21, "copyright": 2}
    items, publications, jobs = [], {}, {}
    for i in range(2):
        jid, pid = f"{i+1:016x}", f"{i+101:016x}"
        folder = exports / jid
        folder.mkdir(parents=True)
        media = {}
        for name, key in [("clip.mp4", "video_sha256"), ("cover.jpg", "cover_sha256")]:
            raw = f"{name}-{i}".encode()
            (folder / name).write_bytes(raw)
            media[key] = hashlib.sha256(raw).hexdigest()
        (folder / "publication-review.json").write_text(json.dumps({"status": "ready", "decision": {"ready": True}}))
        item = {"job_id": jid, "publication_id": pid, "metadata": deepcopy(metadata),
                "expected_media": media, "expected_account_uid": 42}
        items.append(item)
        publications[pid] = {"id": pid, "job_id": jid, "status": "failed", "metadata": deepcopy(metadata),
                             "expected_media": deepcopy(media), "platform_code": 601}
        jobs[jid] = {"id": jid, "status": "complete", "duration": 120,
                     "options": {"resolution": 1080}, "anchor": {"score": 88},
                     "publication_metadata": deepcopy(metadata)}
    api = FakeAPI(publications, jobs)
    plan = {"id": "test-retries", "items": items}
    now = [1000.]
    state = tmp_path / "state.json"
    def worker():
        return RetryWorker(plan, state, api, exports_dir=exports, clock=lambda: now[0])
    return worker, plan, api, now, exports, state


def test_sequential_success_never_queues_two_backlog_items(fixture):
    make, plan, api, now, exports, state = fixture
    worker = make()
    worker.tick()
    assert len(api.calls) == 1
    receipt = json.loads(state.read_text())
    assert receipt["records"][plan["items"][0]["job_id"]]["intent"]["response_confirmed"]
    worker.tick()
    assert len(api.calls) == 1
    first = api.publications[plan["items"][0]["publication_id"]]
    first.update(status="submitted", aid=123, bvid="BV-test", url="https://www.bilibili.com/video/BV-test/")
    worker.tick()
    assert len(api.calls) == 1
    worker.tick()
    assert len(api.calls) == 2
    first_record = worker.state["records"][plan["items"][0]["job_id"]]
    assert first_record["status"] == "submitted" and first_record["bvid"] == "BV-test"


def test_current_live_upload_gets_priority(fixture):
    make, _, api, *_ = fixture
    api.publications["live"] = {"id": "live", "status": "uploading"}
    worker = make(); worker.tick()
    assert worker.state["status"] == "waiting_live_upload" and not api.calls


def test_lost_response_reconciles_queued_then_success_without_second_post(fixture):
    make, plan, api, *_ = fixture
    api.post_behavior = "timeout_after_enqueue"
    worker = make(); worker.tick()
    assert worker.state["status"] == "reconciling_post"
    worker = make(); worker.tick()
    assert len(api.calls) == 1 and worker.state["status"] == "waiting_submission"
    api.publications[plan["items"][0]["publication_id"]]["status"] = "published"
    worker.tick()
    assert len(api.calls) == 1
    assert worker.state["records"][plan["items"][0]["job_id"]]["status"] == "submitted"


def test_lost_response_unchanged_failed_state_never_retries(fixture):
    make, _, api, *_ = fixture
    api.post_behavior = "timeout_unchanged"
    worker = make(); worker.tick()
    worker = make(); worker.tick(); worker.tick()
    assert len(api.calls) == 1
    assert worker.state["halt_reason"] == "post_result_needs_reconciliation"


@pytest.mark.parametrize("code", [601, 406])
def test_rate_limit_backoff_is_durable_and_bounded(fixture, code):
    make, plan, api, now, *_ = fixture
    pid = plan["items"][0]["publication_id"]
    worker = make()
    for attempt, delay in [(1, 300), (2, 600), (3, None)]:
        worker.tick()
        assert len(api.calls) == attempt
        api.publications[pid].update(status="failed", platform_code=code)
        worker.tick()
        if delay is not None:
            assert worker.state["next_due"] == now[0] + delay
            worker = make(); worker.tick()
            assert len(api.calls) == attempt
            now[0] += delay
        else:
            assert worker.state["halt_reason"] == "rate_limit_retry_budget_exhausted"
    worker.tick()
    assert len(api.calls) == 3


def test_same_platform_rejection_stops_batch_without_trying_remaining_items(fixture):
    make, plan, api, *_ = fixture
    worker = make(); worker.tick()
    api.publications[plan["items"][0]["publication_id"]].update(status="failed", platform_code=137022)
    worker.tick(); worker.tick()
    assert worker.state["halt_reason"] == "platform_rejected_again_137022"
    assert len(api.calls) == 1


@pytest.mark.parametrize("change,reason", [
    ("media", "reviewed_media_changed"),
    ("approval", "editorial_approval_not_ready"),
    ("metadata", "reviewed_publication_changed"),
    ("duration", "completed_clip_requirements_changed"),
])
def test_changed_reviewed_inputs_are_held_before_any_post(fixture, change, reason):
    make, plan, api, _, exports, _ = fixture
    item = plan["items"][0]
    if change == "media":
        (exports / item["job_id"] / "clip.mp4").write_bytes(b"changed")
    elif change == "approval":
        (exports / item["job_id"] / "publication-review.json").write_text('{"status":"held","decision":{"ready":false}}')
    elif change == "metadata":
        api.publications[item["publication_id"]]["metadata"]["title"] = "changed"
    else:
        api.jobs[item["job_id"]]["duration"] = 59.9
    worker = make(); worker.tick()
    assert not api.calls and worker.state["records"][item["job_id"]]["reason"] == reason


@pytest.mark.parametrize("status", ["private", "rejected", "uncertain", "published", "submitted"])
def test_existing_protected_or_successful_publications_are_never_reposted(fixture, status):
    make, plan, api, *_ = fixture
    api.publications[plan["items"][0]["publication_id"]]["status"] = status
    worker = make(); worker.tick()
    assert not api.calls


def test_target_account_must_match(fixture):
    make, _, api, *_ = fixture
    api.account["uid"] = 99
    worker = make(); worker.tick()
    assert worker.state["halt_reason"] == "account_unavailable_or_changed" and not api.calls


def test_changed_frozen_plan_rejected_after_restart(fixture):
    make, plan, *_ = fixture
    make()
    plan["items"][0]["metadata"]["title"] = "changed"
    with pytest.raises(RetryError, match="frozen_plan_changed"):
        make()


def test_duplicate_plan_and_external_url_rejected(fixture):
    _, plan, *_ = fixture
    plan["items"].append(deepcopy(plan["items"][0]))
    with pytest.raises(RetryError, match="duplicate"):
        validate_plan(plan)
    with pytest.raises(RetryError, match="local_workbench_required"):
        Workbench("https://example.com")
