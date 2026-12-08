"""Beijing calendar-day quota shares the final outbound permission gate."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json

import pytest

from clipper.publication_schedule import PublicationSchedule, ScheduleError, ScheduleWait
from test_scheduled_publications import fixture as worker_fixture, request


REASON = '把数量限制在每天30条'
POLICY = {'max_submissions_per_day': 30, 'utc_offset_seconds': 28800,
          'counting': 'final_submission_attempts'}
DAY = datetime(2026, 10, 30, tzinfo=timezone(timedelta(hours=8))).timestamp()


def binding(index=1):
    return (f'{index:016x}', 42,
            {'video_sha256': 'a'*64, 'cover_sha256': 'b'*64},
            {'title': '已审核标题', 'tags': ['直播切片']})


def history(count, *, start=DAY):
    return [{'consumed_at': start+i*1200, 'status': 'submitted'} for i in range(count)]


def set_state(schedule, **changes):
    state = schedule.snapshot()
    state.pop('next_due_at', None)
    state.pop('daily_quota', None)
    state.update(changes)
    schedule.path.write_text(json.dumps(state))


def prepare(fixture, *, count=0):
    data, now, schedule, snapshot, api, make = fixture
    now[0] = DAY+12*3600
    schedule.configure_pacing(reason=REASON)
    schedule.configure_daily_limit(reason=REASON)
    set_state(schedule, phase='draining', next_attempt_at=DAY, attempts=history(count))
    return data, now, schedule, snapshot, api, make


def move_source(snapshot, index, start):
    job = snapshot['jobs'][index]
    session = next(s for s in snapshot['sessions'] if s['id'] == job['session_id'])
    session.update(created_at=start, capture_clock_started_at=start)
    job['created_at'] = start+200
    return job


def test_configuration_preserves_original_request_and_restart_deadline(worker_fixture):
    data, now, schedule, _, _, _ = worker_fixture
    before = schedule.snapshot()
    schedule.configure_daily_limit(reason=REASON)
    after = schedule.snapshot()
    assert after['config']['daily_limit'] == POLICY
    for field in ('request_sha256', 'parameters', 'next_attempt_at', 'attempts', 'phase'):
        assert after[field] == before[field]
    now[0] += 100
    restarted = PublicationSchedule(data, clock=lambda: now[0])
    restarted.initialize(request(1000.), account_uid=42)
    restarted.configure_daily_limit(reason=REASON)
    assert restarted.snapshot() == after
    assert restarted.safe_summary()['daily_quota'] == after['daily_quota']


def test_existing_same_day_attempts_count_when_limit_is_first_enabled(worker_fixture):
    _, now, schedule, _, _, _ = worker_fixture
    now[0] = DAY+12*3600
    set_state(schedule, phase='draining', next_attempt_at=DAY, attempts=history(31))
    before = schedule.snapshot()
    schedule.configure_daily_limit(reason=REASON)
    after = schedule.snapshot()
    assert after['attempts'] == before['attempts']
    assert after['daily_quota']['used'] == 31
    assert after['daily_quota']['remaining'] == 0
    assert after['next_due_at'] == DAY+86400
    with pytest.raises(ScheduleWait):
        schedule.issue_permit(*binding())


def test_quota_resets_at_beijing_midnight_not_utc(worker_fixture):
    _, now, schedule, _, _, _ = prepare(worker_fixture)
    set_state(schedule, attempts=[{'consumed_at': DAY-10, 'status': 'submitted'}])
    now[0] = DAY-1
    quota = schedule.snapshot()['daily_quota']
    assert quota['day_start'] == DAY-86400
    assert quota['next_reset_at'] == DAY
    assert quota['used'] == 1
    now[0] = DAY
    quota = schedule.snapshot()['daily_quota']
    assert quota['day_start'] == DAY and quota['next_reset_at'] == DAY+86400
    assert quota['used'] == 0 and quota['remaining'] == 30
    set_state(schedule, attempts=[{'consumed_at': DAY, 'status': 'submitted'}])
    assert schedule.snapshot()['daily_quota']['used'] == 1


def test_final_attempts_count_even_when_failed_or_unknown_but_none_does_not(worker_fixture):
    _, _, schedule, _, _, _ = prepare(worker_fixture)
    rows = history(30)
    statuses = ['submitted', 'published', 'failed', 'uncertain', 'submitting']
    for i, row in enumerate(rows):
        row['status'] = statuses[i % len(statuses)]
    rows.append({'consumed_at': None, 'status': 'failed'})
    rows.append({'consumed_at': DAY-1, 'status': 'submitted'})
    set_state(schedule, attempts=rows)
    quota = schedule.snapshot()['daily_quota']
    assert quota['used'] == 30 and quota['remaining'] == 0
    assert schedule.snapshot()['next_due_at'] == DAY+86400


def test_thirtieth_submission_is_allowed_and_thirty_first_is_blocked(worker_fixture):
    _, _, schedule, _, _, _ = prepare(worker_fixture, count=29)
    args = binding()
    token = schedule.issue_permit(*args)
    assert schedule.consume_permit(*args, token, 'publication-30')
    schedule.record_result(args[0], token, 'submitted', publication_id='publication-30')
    assert schedule.snapshot()['daily_quota']['used'] == 30
    assert schedule.snapshot()['next_due_at'] == DAY+86400
    with pytest.raises(ScheduleWait) as error:
        schedule.issue_permit(*binding(2))
    assert error.value.next_due_at == DAY+86400


def test_final_consume_rechecks_quota_after_permit_was_issued(worker_fixture):
    _, now, schedule, _, _, _ = prepare(worker_fixture, count=29)
    args = binding()
    token = schedule.issue_permit(*args)
    set_state(schedule, attempts=history(30))
    with pytest.raises(ScheduleWait) as error:
        schedule.consume_permit(*args, token, 'publication-next-day')
    assert error.value.next_due_at == DAY+86400
    assert schedule.snapshot()['inflight']['consumed_at'] is None
    now[0] = DAY+86400
    assert schedule.consume_permit(*args, token, 'publication-next-day')
    assert schedule.snapshot()['daily_quota']['used'] == 1


def test_failed_before_consumption_preserves_quota_and_eight_hour_cooldown(worker_fixture):
    _, now, schedule, _, _, _ = prepare(worker_fixture)
    args = binding()
    token = schedule.issue_permit(*args)
    schedule.record_result(args[0], token, 'failed')
    gate = schedule.snapshot()
    assert gate['daily_quota']['used'] == 0
    assert gate['phase'] == 'cooldown'
    assert gate['next_due_at'] == now[0]+28800


def test_actual_failed_submission_counts_and_duplicate_result_does_not_reset(worker_fixture):
    _, now, schedule, _, _, _ = prepare(worker_fixture)
    args = binding()
    token = schedule.issue_permit(*args)
    schedule.consume_permit(*args, token, 'publication-failed')
    schedule.record_result(args[0], token, 'failed', 137022, 'publication-failed')
    due = schedule.snapshot()['next_due_at']
    now[0] += 100
    schedule.record_result(args[0], token, 'failed', 137022, 'publication-failed')
    assert schedule.snapshot()['daily_quota']['used'] == 1
    assert schedule.snapshot()['next_due_at'] == due


def test_daily_limit_and_longer_failure_cooldown_use_the_later_deadline(worker_fixture):
    _, now, schedule, _, _, _ = prepare(worker_fixture, count=30)
    due = DAY+86400+4*3600
    set_state(schedule, phase='cooldown', next_attempt_at=due)
    schedule.configure_new_only(reason=REASON)
    schedule.refresh_submission_scope()
    assert schedule.snapshot()['next_attempt_at'] == due
    assert schedule.snapshot()['next_due_at'] == due
    assert schedule.snapshot()['config']['submission_scope']['not_before'] == due
    now[0] = DAY+86400
    assert schedule.snapshot()['daily_quota']['used'] == 0
    assert schedule.snapshot()['next_due_at'] == due


def test_worker_waits_for_next_day_new_material_without_releasing_old_stock(worker_fixture):
    data, now, schedule, snapshot, api, make = prepare(worker_fixture, count=30)
    schedule.configure_new_only(reason=REASON)
    worker = make()
    worker.tick()
    cutoff = DAY+86400
    assert worker.state['status'] == 'daily_limit_wait'
    assert worker.state['daily_quota']['used'] == 30
    assert worker.state['next_due_at'] == cutoff
    assert worker.state['submission_scope']['not_before'] == cutoff
    assert schedule.snapshot()['next_attempt_at'] == DAY
    assert not api.calls
    # Restarting during quota wait must preserve the scope and original due.
    before = schedule.snapshot()
    PublicationSchedule(data, clock=lambda: now[0]).refresh_submission_scope()
    assert schedule.snapshot() == before
    now[0] = cutoff
    make().tick()
    assert make().state['status'] == 'waiting_fresh_clips'
    assert make().state['daily_quota']['used'] == 0
    assert not api.calls
    now[0] += 300
    fresh = move_source(snapshot, -1, cutoff+10)
    make().tick()
    assert len(api.calls) == 1 and api.calls[0][0]['job_id'] == fresh['id']


def test_worker_status_prioritizes_daily_limit_over_cooldown(worker_fixture):
    _, _, schedule, _, api, make = prepare(worker_fixture, count=30)
    later = DAY+86400+3600
    set_state(schedule, phase='cooldown', next_attempt_at=later)
    worker = make()
    worker.tick()
    assert worker.state['status'] == 'daily_limit_wait'
    assert worker.state['next_due_at'] == later
    assert worker.state['daily_quota']['remaining'] == 0
    assert not api.calls


def test_worker_daily_usage_is_visible_even_before_quota_exhaustion(worker_fixture):
    _, now, schedule, _, _, make = prepare(worker_fixture, count=2)
    set_state(schedule, next_attempt_at=now[0]+1000)
    worker = make()
    worker.tick()
    assert worker.state['status'] == 'paced_wait'
    assert worker.state['daily_quota']['used'] == 2
    assert worker.state['daily_quota']['remaining'] == 28


@pytest.mark.parametrize('reason', ['', None, ' '])
def test_configuration_requires_a_nonempty_reason(worker_fixture, reason):
    _, _, schedule, _, _, _ = worker_fixture
    with pytest.raises(ScheduleError):
        schedule.configure_daily_limit(reason=reason)


def test_configuration_refuses_inflight_permit(worker_fixture):
    _, now, schedule, _, _, _ = worker_fixture
    now[0] = schedule.snapshot()['next_due_at']
    schedule.issue_permit(*binding())
    before = schedule.snapshot()
    with pytest.raises(ScheduleError):
        schedule.configure_daily_limit(reason=REASON)
    assert schedule.snapshot() == before


@pytest.mark.parametrize('broken', [
    'missing', None, {},
    {**POLICY, 'max_submissions_per_day': 31},
    {**POLICY, 'max_submissions_per_day': True},
    {**POLICY, 'max_submissions_per_day': 30.0},
    {**POLICY, 'utc_offset_seconds': 0},
    {**POLICY, 'counting': 'successful_results'},
])
def test_bad_daily_policy_cannot_silently_remove_the_quota(worker_fixture, broken):
    data, _, schedule, _, _, _ = worker_fixture
    schedule.configure_daily_limit(reason=REASON)
    state = schedule.snapshot()
    if broken == 'missing':
        del state['config']['daily_limit']
    else:
        state['config']['daily_limit'] = deepcopy(broken)
    schedule.path.write_text(json.dumps(state))
    restarted = PublicationSchedule(data)
    with pytest.raises(ScheduleError):
        restarted.snapshot()
    with pytest.raises(ScheduleError):
        restarted.issue_permit(*binding())


def test_unconfigured_legacy_worker_still_has_no_daily_limit(worker_fixture):
    _, _, schedule, _, _, make = worker_fixture
    assert schedule.snapshot().get('daily_quota') is None
    worker = make()
    worker.tick()
    assert worker.state['daily_quota'] is None
