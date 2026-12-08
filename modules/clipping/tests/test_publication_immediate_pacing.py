"""Immediate pacing removes hourly gates, retaining durable submission safety."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json

import pytest

from clipper.publication_schedule import PublicationSchedule, ScheduleError, ScheduleWait


DAY = datetime(2026, 11, 3, tzinfo=timezone(timedelta(hours=8))).timestamp()
REASON = '用户解除每小时4条及14–16分钟间隔，保留每天30条和失败冷却'


class Clock:
    def __init__(self):
        self.now = DAY + 4 * 3600

    def __call__(self):
        return self.now


def binding(index=1):
    return (f'{index:016x}', 42,
            {'video_sha256': 'a' * 64, 'cover_sha256': 'b' * 64},
            {'title': '已审标题', 'tags': ['直播切片']})


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr('clipper.publication_schedule.secrets.randbelow', lambda _: 0)
    clock = Clock()
    schedule = PublicationSchedule(tmp_path, clock)
    request = {'requested_at': clock(), 'first_probe_at': clock() + 28800,
               'cooldown_seconds': 28800, 'minimum_score': 88,
               'rolling_window_seconds': 3600, 'max_submissions_per_window': 5,
               'order': 'newest_first'}
    schedule.initialize(request, account_uid=42)
    schedule.configure_pacing(reason='Earlier four/hour policy')
    schedule.configure_daily_limit(reason='Daily quota')
    schedule.configure_new_only(reason='Only new clips')
    clock.now = request['first_probe_at']
    return schedule, clock, request


def finish(schedule, index=1, status='submitted'):
    args = binding(index)
    token = schedule.issue_permit(*args)
    schedule.consume_permit(*args, token, f'publication-{index}')
    schedule.record_result(args[0], token, status, publication_id=f'publication-{index}')
    return args, token


def set_state(schedule, **changes):
    state = schedule.snapshot()
    state.pop('next_due_at', None)
    state.pop('daily_quota', None)
    state.update(changes)
    schedule.path.write_text(json.dumps(state))


def history(count, now):
    return [{'consumed_at': now, 'status': 'submitted'} for _ in range(count)]


def test_configuration_is_audited_durable_and_preserves_other_policies(setup):
    schedule, clock, request = setup
    finish(schedule)
    before = schedule.snapshot()
    clock.now += 10
    schedule.configure_immediate_pacing(reason=REASON)
    after = schedule.snapshot()
    assert after['config']['pacing_policy'] == PublicationSchedule.IMMEDIATE_POLICY
    assert before['next_attempt_at'] > clock()
    assert after['next_attempt_at'] == after['next_due_at'] == clock()
    for field in ('parameters', 'request_sha256', 'account_uid', 'attempts',
                  'phase', 'submission_scope_changes', 'daily_limit_changes'):
        assert after[field] == before[field]
    for field in ('submission_scope', 'daily_limit', 'autostart_worker'):
        assert after['config'][field] == before['config'][field]
    assert after['pacing_changes'][:-1] == before['pacing_changes']
    assert after['pacing_changes'][-1] == {
        'requested_at': clock(), 'reason': REASON,
        'previous_policy': PublicationSchedule.RANDOM_FOUR,
        'policy': PublicationSchedule.IMMEDIATE_POLICY,
        'previous_next_attempt_at': before['next_attempt_at'],
        'next_attempt_at': clock()}
    clock.now += 10
    restarted = PublicationSchedule(schedule.path.parent, clock)
    restarted.initialize(request, account_uid=42)
    restarted.configure_immediate_pacing(reason=REASON)
    assert restarted.snapshot() == after
    assert restarted.safe_summary()['limits']['max_submissions_per_window'] is None
    assert restarted.safe_summary()['limits']['spacing_seconds'] == 0
    assert restarted.safe_summary()['daily_quota']['limit'] == 30


def test_more_than_four_can_issue_and_consume_without_spacing_or_randomness(setup, monkeypatch):
    schedule, clock, _ = setup
    finish(schedule)
    schedule.configure_immediate_pacing(reason=REASON)

    def unexpected_randomness(_):
        raise AssertionError('Immediate pacing must not sample an interval')

    monkeypatch.setattr('clipper.publication_schedule.secrets.randbelow', unexpected_randomness)
    for index in range(2, 8):
        finish(schedule, index)
        assert schedule.snapshot()['next_due_at'] == clock()
    assert schedule.safe_summary()['used_in_current_window'] == 7
    assert schedule.snapshot()['daily_quota']['used'] == 7


def test_final_consume_ignores_hourly_history_added_after_issuance(setup):
    schedule, clock, _ = setup
    schedule.configure_immediate_pacing(reason=REASON)
    args = binding()
    token = schedule.issue_permit(*args)
    set_state(schedule, attempts=history(8, clock()))
    assert schedule.consume_permit(*args, token, 'publication-9')
    assert schedule.snapshot()['daily_quota']['used'] == 9


def test_initial_cooldown_is_not_released(setup):
    schedule, clock, _ = setup
    before = schedule.snapshot()
    clock.now -= 100
    schedule.configure_immediate_pacing(reason=REASON)
    assert schedule.snapshot()['next_attempt_at'] == before['next_attempt_at']
    with pytest.raises(ScheduleWait) as error:
        schedule.issue_permit(*binding())
    assert error.value.next_due_at == before['next_attempt_at']
    clock.now = before['next_attempt_at']
    assert schedule.issue_permit(*binding())


@pytest.mark.parametrize('consumed', [False, True])
def test_failure_cooldown_is_not_shortened_and_reconciliation_is_idempotent(setup, consumed):
    schedule, clock, _ = setup
    args = binding()
    token = schedule.issue_permit(*args)
    if consumed:
        schedule.consume_permit(*args, token, 'publication-1')
    schedule.record_result(args[0], token, 'failed', platform_code=137022)
    deadline = clock() + 28800
    before = schedule.snapshot()
    clock.now += 100
    schedule.configure_immediate_pacing(reason=REASON)
    schedule.record_result(args[0], token, 'failed', platform_code=137022)
    after = schedule.snapshot()
    assert after['phase'] == 'cooldown'
    assert after['next_attempt_at'] == after['next_due_at'] == deadline
    assert after['attempts'] == before['attempts']
    assert after['config']['submission_scope'] == before['config']['submission_scope']
    assert after['daily_quota']['used'] == int(consumed)
    with pytest.raises(ScheduleWait):
        schedule.issue_permit(*binding(2))
    clock.now = deadline
    assert schedule.issue_permit(*binding(2))


def test_failure_under_immediate_pacing_still_waits_eight_hours(setup):
    schedule, clock, _ = setup
    schedule.configure_immediate_pacing(reason=REASON)
    finish(schedule, status='failed')
    deadline = clock() + 28800
    assert schedule.snapshot()['next_due_at'] == deadline
    clock.now = deadline - 1
    with pytest.raises(ScheduleWait):
        schedule.issue_permit(*binding(2))
    clock.now = deadline
    assert schedule.issue_permit(*binding(2))


@pytest.mark.parametrize('status', ['reserved', 'enqueued', 'submitting', 'uncertain'])
def test_configuration_refuses_any_inflight_state_without_writing(setup, status):
    schedule, _, _ = setup
    args = binding()
    token = schedule.issue_permit(*args)
    if status != 'reserved':
        schedule.bind_publication(*args, token, 'publication-1')
    if status in {'submitting', 'uncertain'}:
        schedule.consume_permit(*args, token, 'publication-1')
    if status == 'uncertain':
        schedule.record_result(args[0], token, 'uncertain', publication_id='publication-1')
    before = schedule.path.read_bytes()
    with pytest.raises(ScheduleWait, match='submission_already_inflight'):
        schedule.configure_immediate_pacing(reason=REASON)
    assert schedule.path.read_bytes() == before


def test_uncertain_result_stays_blocked_after_restart(setup):
    schedule, clock, _ = setup
    schedule.configure_immediate_pacing(reason=REASON)
    args, token = finish(schedule, status='uncertain')
    before = schedule.path.read_bytes()
    clock.now += 100000
    restarted = PublicationSchedule(schedule.path.parent, clock)
    assert restarted.snapshot()['next_due_at'] is None
    with pytest.raises(ScheduleError, match='submission_result_uncertain'):
        restarted.issue_permit(*binding(2))
    with pytest.raises(ScheduleError):
        restarted.consume_permit(*args, token, 'publication-1')
    assert schedule.path.read_bytes() == before


def test_exact_binding_single_consumption_and_single_inflight_remain_required(setup):
    schedule, _, _ = setup
    schedule.configure_immediate_pacing(reason=REASON)
    args = binding()
    token = schedule.issue_permit(*args)
    with pytest.raises(ScheduleWait):
        schedule.issue_permit(*binding(2))
    for index in range(4):
        altered = list(deepcopy(args))
        if index == 0:
            altered[0] = '2' * 16
        elif index == 1:
            altered[1] = 43
        elif index == 2:
            altered[2]['video_sha256'] = 'c' * 64
        else:
            altered[3]['title'] = 'Different metadata'
        with pytest.raises(ScheduleError, match='schedule_permit_binding_mismatch'):
            schedule.consume_permit(*altered, token)
    schedule.bind_publication(*args, token, 'publication-1')
    with pytest.raises(ScheduleError, match='schedule_publication_changed'):
        schedule.consume_permit(*args, token, 'other-publication')
    assert schedule.consume_permit(*args, token, 'publication-1')
    with pytest.raises(ScheduleError, match='schedule_permit_already_consumed'):
        schedule.consume_permit(*args, token, 'publication-1')


def test_daily_thirtieth_is_allowed_and_thirty_first_waits_for_beijing_midnight(setup):
    schedule, clock, _ = setup
    set_state(schedule, phase='draining', attempts=history(29, clock()))
    schedule.configure_immediate_pacing(reason=REASON)
    finish(schedule, 30)
    assert schedule.snapshot()['daily_quota']['used'] == 30
    assert schedule.snapshot()['next_due_at'] == DAY + 86400
    with pytest.raises(ScheduleWait) as error:
        schedule.issue_permit(*binding(31))
    assert error.value.next_due_at == DAY + 86400
    clock.now = DAY + 86400
    assert schedule.snapshot()['daily_quota']['used'] == 0
    assert schedule.issue_permit(*binding(31))


def test_final_consume_still_rechecks_daily_quota(setup):
    schedule, clock, _ = setup
    schedule.configure_immediate_pacing(reason=REASON)
    set_state(schedule, attempts=history(29, clock()))
    args = binding()
    token = schedule.issue_permit(*args)
    set_state(schedule, attempts=history(30, clock()))
    before = schedule.path.read_bytes()
    with pytest.raises(ScheduleWait) as error:
        schedule.consume_permit(*args, token, 'publication-next-day')
    assert error.value.next_due_at == DAY + 86400
    assert schedule.path.read_bytes() == before
    clock.now = DAY + 86400
    assert schedule.consume_permit(*args, token, 'publication-next-day')
    assert schedule.snapshot()['daily_quota']['used'] == 1


def test_revision_does_not_release_an_exhausted_daily_quota(setup):
    schedule, clock, _ = setup
    set_state(schedule, phase='draining', attempts=history(30, clock()),
              next_attempt_at=clock() + 900)
    schedule.configure_immediate_pacing(reason=REASON)
    assert schedule.snapshot()['next_due_at'] == DAY + 86400
    with pytest.raises(ScheduleWait):
        schedule.issue_permit(*binding(31))
    before_scope = schedule.snapshot()['config']['submission_scope']
    schedule.refresh_submission_scope()
    assert schedule.snapshot()['config']['submission_scope']['not_before'] == DAY + 86400
    assert before_scope['mode'] == 'new_only'


@pytest.mark.parametrize('change', [
    {'max_submissions_per_window': 0}, {'max_submissions_per_window': False},
    {'max_submissions_per_window': 4}, {'spacing_seconds': False},
    {'spacing_max_seconds': 0.0}, {'spacing_seconds': -1},
    {'distribution': 'unlimited'}, {'unexpected': True},
])
def test_malformed_immediate_policy_fails_closed(setup, change):
    schedule, _, _ = setup
    schedule.configure_immediate_pacing(reason=REASON)
    state = schedule.snapshot()
    state['config']['pacing_policy'].update(change)
    schedule.path.write_text(json.dumps(state))
    with pytest.raises(ScheduleError, match='schedule_pacing_invalid'):
        schedule.snapshot()


@pytest.mark.parametrize('reason', ['', None, ' '])
def test_configuration_requires_a_reason_and_does_not_write(setup, reason):
    schedule, _, _ = setup
    before = schedule.path.read_bytes()
    with pytest.raises(ScheduleError, match='schedule_pacing_reason_required'):
        schedule.configure_immediate_pacing(reason=reason)
    assert schedule.path.read_bytes() == before


def test_inactive_schedule_cannot_be_enabled_by_pacing_revision(tmp_path):
    schedule = PublicationSchedule(tmp_path)
    with pytest.raises(ScheduleError, match='schedule_inactive'):
        schedule.configure_immediate_pacing(reason=REASON)
    assert not schedule.path.exists()
