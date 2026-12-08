"""New-only recovery excludes old footage without consuming a probe."""
from copy import deepcopy
import json

import pytest

from clipper.publication_schedule import PublicationSchedule, ScheduleError
from scripts.run_scheduled_publications import candidates, InventoryError
from test_scheduled_publications import fixture as worker_fixture, request


REASON = '再次启动后，别投库存，只投新的'


def move_source(snapshot, index, source_time):
    job = snapshot['jobs'][index]
    session = next(s for s in snapshot['sessions'] if s['id'] == job['session_id'])
    session.update(created_at=source_time, capture_clock_started_at=source_time)
    job['created_at'] = source_time + 200
    return job


def test_source_start_cutoff_excludes_old_rerender_and_straddling_clip(worker_fixture):
    data, _, _, snapshot, _, _ = worker_fixture
    snapshot['jobs'][0]['created_at'] = 9999999  # A new export of old footage.
    ready, _ = candidates(snapshot, data, 42, new_only_after=12000)
    assert {item['job_id'] for item in ready} == {j['id'] for j in snapshot['jobs'][2:]}
    # This clip ends after the cutoff but began before it.
    ready, _ = candidates(snapshot, data, 42, new_only_after=12060)
    assert snapshot['jobs'][2]['id'] not in {item['job_id'] for item in ready}
    assert snapshot['jobs'][0]['id'] not in {item['job_id'] for item in ready}


def test_capture_clock_is_used_instead_of_session_or_job_creation(worker_fixture):
    data, _, _, snapshot, _, _ = worker_fixture
    job = snapshot['jobs'][0]
    session = snapshot['sessions'][0]
    session.update(created_at=999999, capture_clock_started_at=11000)
    job['created_at'] = 999999
    ready, _ = candidates(snapshot, data, 42, new_only_after=12000)
    assert job['id'] not in {item['job_id'] for item in ready}
    session.update(created_at=100, capture_clock_started_at=12000)
    ready, _ = candidates(snapshot, data, 42, new_only_after=12000)
    assert job['id'] in {item['job_id'] for item in ready}


def test_all_old_candidates_are_excluded_before_review_and_hashing(worker_fixture, monkeypatch):
    data, _, _, snapshot, _, _ = worker_fixture
    def unexpected(*args, **kwargs):
        pytest.fail('old footage must be filtered before metadata or media proof reads')
    monkeypatch.setattr('scripts.run_scheduled_publications._metadata', unexpected)
    monkeypatch.setattr('scripts.run_scheduled_publications._live_proof', unexpected)
    ready, skipped = candidates(snapshot, data, 42, new_only_after=20000)
    assert not ready and len(skipped) == len(snapshot['jobs'])


@pytest.mark.parametrize('cutoff', [0, -1, True, float('nan'), float('inf'), 'tomorrow'])
def test_invalid_cutoff_never_relaxes_the_candidate_scope(worker_fixture, cutoff):
    data, _, _, snapshot, _, _ = worker_fixture
    with pytest.raises(InventoryError):
        candidates(snapshot, data, 42, new_only_after=cutoff)






def test_revision_keeps_original_request_deadline_and_is_restart_idempotent(worker_fixture):
    data, now, schedule, _, _, _ = worker_fixture
    before = schedule.snapshot()
    schedule.configure_new_only(reason=REASON)
    revised = schedule.snapshot()
    assert revised['request_sha256'] == before['request_sha256']
    assert revised['parameters'] == before['parameters']
    assert revised['attempts'] == before['attempts']
    assert revised['next_attempt_at'] == before['next_attempt_at']
    scope = revised['config']['submission_scope']
    assert scope == {'mode': 'new_only', 'not_before': before['next_attempt_at'],
                     'renew_after_failure': True}
    now[0] += 100
    restarted = PublicationSchedule(data, clock=lambda: now[0])
    restarted.initialize(request(1000.), account_uid=42)
    restarted.configure_new_only(reason=REASON)
    restarted.refresh_submission_scope()
    assert restarted.snapshot() == revised


def test_cooldown_status_exposes_scope_without_stale_inventory_counts(worker_fixture):
    _, _, schedule, _, api, make = worker_fixture
    schedule.configure_new_only(reason=REASON)
    worker = make()
    worker.save(eligible_count=56, skipped_count=900)
    worker.tick()
    assert worker.state['status'] == 'cooldown'
    assert worker.state['submission_scope']['mode'] == 'new_only'
    assert worker.state['eligible_count'] is None
    assert worker.state['skipped_count'] is None
    assert not api.calls


def test_expired_cooldown_waits_for_new_clip_before_first_probe(worker_fixture):
    _, now, schedule, snapshot, api, make = worker_fixture
    schedule.configure_new_only(reason=REASON)
    due = schedule.snapshot()['next_due_at']
    now[0] = due
    worker = make()
    worker.tick()
    assert not api.calls
    assert worker.state['status'] == 'waiting_fresh_clips'
    assert worker.state['eligible_count'] == 0
    assert schedule.snapshot()['inflight'] is None
    assert schedule.snapshot()['phase'] == 'cooldown'
    now[0] += 300
    fresh = move_source(snapshot, -1, due + 10)
    make().tick()
    assert len(api.calls) == 1
    assert api.calls[0][0]['job_id'] == fresh['id']
    assert schedule.snapshot()['inflight']['kind'] == 'probe'


def test_failure_advances_cutoff_and_restarts_cannot_send_previous_recovery_stock(worker_fixture):
    data, now, schedule, snapshot, api, make = worker_fixture
    schedule.configure_new_only(reason=REASON)
    first_due = schedule.snapshot()['next_due_at']
    now[0] = first_due + 300
    move_source(snapshot, -1, first_due + 10)
    worker = make()
    worker.tick()
    assert len(api.calls) == 1
    item, token = api.calls[-1]
    api.complete('failed', 137022)
    worker.tick()  # Reconcile the newly failed publication.
    worker.tick()  # Refresh the cutoff for this next recovery.
    gate = schedule.snapshot()
    next_due = gate['next_due_at']
    assert next_due == now[0] + 28800
    assert gate['config']['submission_scope']['not_before'] == next_due
    assert len(gate['submission_scope_changes']) == 2
    schedule.record_result(item['job_id'], token, 'failed', 137022,
                           api.snapshot['publications'][-1]['id'])
    now[0] += 100
    restarted = PublicationSchedule(data, clock=lambda: now[0])
    restarted.refresh_submission_scope()
    assert restarted.snapshot()['next_due_at'] == next_due
    assert restarted.snapshot()['config']['submission_scope']['not_before'] == next_due
    now[0] = next_due
    make().tick()
    assert len(api.calls) == 1
    assert make().state['status'] == 'waiting_fresh_clips'


@pytest.mark.parametrize('mutation', [
    'missing', None, {},
    {'mode': 'reviewed_inventory', 'not_before': 29800, 'renew_after_failure': True},
    {'mode': 'new_only', 'not_before': float('nan'), 'renew_after_failure': True},
    {'mode': 'new_only', 'not_before': 0, 'renew_after_failure': True},
    {'mode': 'new_only', 'not_before': 29800, 'renew_after_failure': False},
])
def test_damaged_scope_cannot_silently_restore_old_inventory(worker_fixture, mutation):
    data, _, schedule, _, api, _ = worker_fixture
    schedule.configure_new_only(reason=REASON)
    state = schedule.snapshot()
    if mutation == 'missing':
        del state['config']['submission_scope']
    else:
        state['config']['submission_scope'] = deepcopy(mutation)
    schedule.path.write_text(json.dumps(state))
    restarted = PublicationSchedule(data)
    with pytest.raises(ScheduleError):
        restarted.refresh_submission_scope()
    with pytest.raises(ScheduleError):
        restarted.snapshot()
    assert not api.calls
