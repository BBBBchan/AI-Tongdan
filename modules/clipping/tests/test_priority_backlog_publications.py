"""A frozen reviewed streamer backlog precedes fresh-only submissions."""
from copy import deepcopy
import json

import pytest

from scripts.run_scheduled_publications import candidates
from scripts.run_publication_retries import fingerprint
from test_scheduled_publications import fixture as worker_fixture


def install(fixture, count=2):
    data, now, schedule, snapshot, api, make = fixture
    schedule.configure_new_only(reason='fresh only after recovery')
    ready, _ = candidates(snapshot, data, 42)
    items = deepcopy(ready[:count])
    body = {'id': 'frozen-yuchu', 'account_uid': '42', 'streamer_uid': '321', 'items': items}
    plan = {'version': 1, **body, 'fingerprint': fingerprint(body), 'phase': 'active', 'records': {}}
    worker = make()
    worker.save(priority_backlog=plan, priority_backlog_audit=[{'id': plan['id'], 'fingerprint': plan['fingerprint']}])
    return plan, items


def test_frozen_stock_precedes_newer_fresh_jobs_and_counts_limits(worker_fixture):
    data, now, schedule, snapshot, api, make = worker_fixture
    plan, items = install(worker_fixture)
    # All frozen footage predates the fresh-only boundary.
    assert items[0]['source_time'] < schedule.snapshot()['config']['submission_scope']['not_before']
    now[0] = schedule.snapshot()['next_due_at']
    make().tick()
    assert api.calls[-1][0]['job_id'] == items[0]['job_id']
    assert make().state['intent']['priority_backlog_id'] == plan['id']
    api.complete(); make().tick()
    make().tick()
    assert make().state['priority_backlog']['records'][items[0]['job_id']]['status'] == 'submitted'
    assert len(api.calls) == 1
    now[0] = schedule.snapshot()['next_due_at']
    make().tick()
    assert api.calls[-1][0]['job_id'] == items[1]['job_id']
    assert schedule.safe_summary()['used_in_current_window'] == 1


def test_finish_rebases_fresh_scope_once_and_never_sends_other_inventory(worker_fixture):
    _, now, schedule, snapshot, api, make = worker_fixture
    plan, items = install(worker_fixture, count=1)
    now[0] = schedule.snapshot()['next_due_at']; make().tick(); api.complete(); make().tick()
    completion_time = now[0]
    make().tick()
    assert make().state['priority_backlog']['phase'] == 'complete'
    assert schedule.snapshot()['config']['submission_scope']['not_before'] == completion_time
    now[0] += 4000
    make().tick()
    assert len(api.calls) == 1
    assert make().state['status'] == 'waiting_fresh_clips'
    assert make().state['priority_backlog']['completed_at'] == completion_time
    assert schedule.snapshot()['config']['submission_scope']['not_before'] == completion_time


def test_failed_item_stays_pending_and_obeys_eight_hour_cooldown(worker_fixture):
    _, now, schedule, _, api, make = worker_fixture
    plan, items = install(worker_fixture)
    now[0] = schedule.snapshot()['next_due_at']; make().tick(); api.complete('failed',137022); make().tick()
    make().tick()
    assert items[0]['job_id'] not in make().state['priority_backlog']['records']
    due = schedule.snapshot()['next_due_at']
    now[0] = due - 1; make().tick(); assert len(api.calls) == 1
    now[0] = due; make().tick(); assert len(api.calls) == 2
    assert api.calls[-1][0]['job_id'] == items[0]['job_id']


def test_explicit_source_overlap_is_skipped_after_success(worker_fixture):
    _, now, schedule, snapshot, api, make = worker_fixture
    # Overlap two frozen clips while keeping separately approved bytes.
    snapshot['sessions'][-2]['created_at'] = snapshot['sessions'][-1]['created_at'] + 20
    snapshot['sessions'][-2]['capture_clock_started_at'] = snapshot['sessions'][-1]['capture_clock_started_at'] + 20
    plan, items = install(worker_fixture)
    now[0] = schedule.snapshot()['next_due_at']; make().tick(); api.complete(); make().tick(); make().tick()
    records = make().state['priority_backlog']['records']
    assert sorted(r['status'] for r in records.values()) == ['skipped_overlap', 'submitted']
    assert make().state['priority_backlog']['phase'] == 'complete'
    assert len(api.calls) == 1


def test_unavailable_review_holds_priority_without_falling_back_to_fresh(worker_fixture):
    _, now, schedule, snapshot, api, make = worker_fixture
    _, items = install(worker_fixture)
    job = next(j for j in snapshot['jobs'] if j['id'] == items[0]['job_id'])
    job['live_publication_review']['outcome'] = 'held'
    now[0] = schedule.snapshot()['next_due_at']; make().tick()
    assert not api.calls and make().state['status'] == 'priority_backlog_held'
    assert make().state['priority_backlog']['records'] == {}


def test_frozen_copy_change_holds_queue(worker_fixture):
    data, now, schedule, snapshot, api, make = worker_fixture
    _, items = install(worker_fixture)
    job = next(j for j in snapshot['jobs'] if j['id'] == items[0]['job_id'])
    job['publication_metadata']['title'] = 'Changed copy'
    now[0] = schedule.snapshot()['next_due_at']; make().tick()
    assert not api.calls and make().state['status'] == 'priority_backlog_held'


@pytest.mark.parametrize('kind', ['missing', 'fingerprint', 'account', 'streamer', 'audit'])
def test_damaged_frozen_plan_cannot_resume_ordinary_posting(worker_fixture, kind):
    _, now, schedule, _, api, make = worker_fixture
    plan, _ = install(worker_fixture)
    worker = make()
    if kind == 'missing': worker.state.pop('priority_backlog')
    elif kind == 'fingerprint': worker.state['priority_backlog']['fingerprint'] = 'x'
    elif kind == 'account': worker.state['priority_backlog']['account_uid'] = '43'
    elif kind == 'streamer':
        worker.state['priority_backlog']['streamer_uid'] = '999'
        body = {k:worker.state['priority_backlog'][k] for k in ('id','account_uid','streamer_uid','items')}
        worker.state['priority_backlog']['fingerprint'] = fingerprint(body)
        worker.state['priority_backlog_audit'][0]['fingerprint'] = fingerprint(body)
    else: worker.state['priority_backlog_audit'] = []
    worker.save()
    now[0] = schedule.snapshot()['next_due_at']; make().tick()
    assert not api.calls and make().state['status'] == 'priority_backlog_held'


def test_completed_transition_survives_restart_without_moving_cutoff(worker_fixture):
    _, now, schedule, _, _, make = worker_fixture
    plan, items = install(worker_fixture)
    plan['records'] = {i['job_id']:{'status':'skipped_overlap'} for i in items}
    now[0] = schedule.snapshot()['next_due_at']
    plan.update(phase='completing', completed_at=now[0])
    worker = make(); worker.save(priority_backlog=plan)
    make().tick()
    cutoff = schedule.snapshot()['config']['submission_scope']['not_before']
    now[0] += 5000; make().tick()
    assert make().state['priority_backlog']['phase'] == 'complete'
    assert schedule.snapshot()['config']['submission_scope']['not_before'] == cutoff
