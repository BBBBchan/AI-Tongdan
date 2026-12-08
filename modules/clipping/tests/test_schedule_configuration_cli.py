from copy import deepcopy
import pytest
from clipper.publication_schedule import PublicationSchedule
from scripts.configure_publication_schedule import configure
import scripts.configure_publication_schedule as cli


def test_new_only_35_preserves_request_and_submission_history(tmp_path):
    configure(tmp_path, 123456, clock=lambda: 1000)
    schedule = PublicationSchedule(tmp_path, clock=lambda: 2000)
    before = schedule.snapshot()
    configure(tmp_path, 123456, daily_limit=35, pacing="spread", clock=lambda: 2000)
    after = schedule.snapshot()
    assert after["parameters"] == before["parameters"]
    assert after["attempts"] == before["attempts"]
    assert after["next_attempt_at"] == before["next_attempt_at"]
    assert after["daily_quota"]["limit"] == 35
    assert after["config"]["inventory_backfill"]["enabled"] is False


def test_inventory_requires_explicit_opt_in_and_matching_account(tmp_path):
    with pytest.raises(ValueError, match="allow-inventory"):
        configure(tmp_path, 123456, mode="inventory")
    assert not (tmp_path / PublicationSchedule.NAME).exists()
    configure(tmp_path, 123456, clock=lambda: 1000)
    with pytest.raises(ValueError, match="account"):
        configure(tmp_path, 654321, clock=lambda: 1000)


def test_inventory_freezes_score_order_and_excludes_published_and_low_scores(tmp_path, monkeypatch):
    def job(number, score):
        return {"id": f"{number:016x}", "status": "complete", "created_at": number,
                "anchor": {"score": score}, "live_publication_review": {"outcome": "ready"}}
    jobs = [job(1, 88), job(2, 95), job(3, 95), job(4, 85), job(5, 99)]
    monkeypatch.setattr(cli, "read_snapshot", lambda _: {"jobs": jobs,
        "publications": [{"job_id": jobs[-1]["id"], "status": "submitted", "bvid": "BV1234567890"}]})
    configure(tmp_path, 123456, mode="inventory", allow_inventory=True, clock=lambda: 1000)
    state = PublicationSchedule(tmp_path, clock=lambda: 1000).snapshot()
    assert state["config"]["inventory_backfill"]["job_ids"] == [jobs[2]["id"], jobs[1]["id"], jobs[0]["id"]]


def test_daily_limit_api_can_select_35_without_resetting_history(tmp_path):
    configure(tmp_path, 123456, daily_limit=30, clock=lambda: 1000)
    schedule = PublicationSchedule(tmp_path, clock=lambda: 2000)
    before = schedule.snapshot()
    schedule.configure_daily_limit(reason='Operator selected 35', max_submissions_per_day=35)
    after = schedule.snapshot()
    assert after['daily_quota']['limit'] == 35
    assert after['attempts'] == before['attempts']
    assert after['next_attempt_at'] == before['next_attempt_at']
