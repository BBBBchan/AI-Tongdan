"""Durable random pacing revisions without network calls or live state."""
from copy import deepcopy
import json

import pytest

from clipper.publication_schedule import PublicationSchedule, ScheduleError, ScheduleWait
from test_scheduled_publications import digest, fixture as worker_fixture, write


POLICY = {
    'max_submissions_per_window': 4,
    'spacing_seconds': 840,
    'spacing_max_seconds': 960,
    'distribution': 'uniform_random_interval',
}
REASON = '每小时最多4条，在小时内均匀随机投稿'


class Clock:
    def __init__(self):
        self.now = 1000.

    def __call__(self):
        return self.now


def original_request():
    return {
        'requested_at': 1000., 'first_probe_at': 29800.,
        'cooldown_seconds': 28800, 'minimum_score': 88,
        'rolling_window_seconds': 3600,
        'max_submissions_per_window': 5, 'order': 'newest_first',
    }


def binding(index=1):
    return (f'{index:016x}', 42,
            {'video_sha256': 'a' * 64, 'cover_sha256': 'b' * 64},
            {'title': '已审核的标题', 'tags': ['直播切片']})


@pytest.fixture
def setup(tmp_path):
    clock = Clock()
    schedule = PublicationSchedule(tmp_path, clock)
    schedule.initialize(original_request(), account_uid=42)
    return schedule, clock


def configure(setup):
    schedule, clock = setup
    schedule.configure_pacing(reason=REASON)
    return schedule, clock


def ready(setup, index=1):
    schedule, clock = configure(setup)
    clock.now = schedule.snapshot()['next_due_at']
    args = binding(index)
    token = schedule.issue_permit(*args)
    return schedule, clock, args, token


def test_revision_preserves_cooldown_original_binding_and_request_idempotence(setup):
    schedule, clock = setup
    original = schedule.snapshot()
    clock.now += 60
    schedule.configure_pacing(reason=REASON)
    revised = schedule.snapshot()
    assert revised['phase'] == 'cooldown'
    assert revised['next_attempt_at'] == original['next_attempt_at']
    assert revised['next_due_at'] == original['next_due_at']
    assert revised['parameters'] == original['parameters']
    assert revised['request_sha256'] == original['request_sha256']
    assert revised['config']['pacing_policy'] == POLICY
    assert REASON in json.dumps(revised['pacing_changes'], ensure_ascii=False)
    assert len(revised['pacing_changes']) == 1

    # A pre-revision launcher can still initialize its original request safely.
    restarted = PublicationSchedule(schedule.path.parent, clock)
    restarted.initialize(original_request(), account_uid=42)
    assert restarted.snapshot() == revised
    clock.now += 60
    restarted.configure_pacing(reason=REASON)
    assert restarted.snapshot() == revised


@pytest.mark.parametrize('draw', [0, 60, 120])
def test_random_success_deadline_is_persisted_and_not_redrawn(setup, monkeypatch, draw):
    schedule, clock, args, token = ready(setup)
    draws = []

    def random_draw(upper):
        draws.append(upper)
        return draw

    monkeypatch.setattr('clipper.publication_schedule.secrets.randbelow', random_draw)
    schedule.consume_permit(*args, token, 'publication-a')
    consumed_at = clock()
    # A slow upstream response must not leave a deadline already in the past.
    clock.now += 1000
    schedule.record_result(args[0], token, 'submitted', publication_id='publication-a')
    deadline = schedule.snapshot()['next_attempt_at']
    assert deadline == max(clock(), consumed_at) + 840 + draw
    assert draws == [121]

    for _ in range(4):
        assert PublicationSchedule(schedule.path.parent, clock).snapshot()['next_due_at'] == deadline
    clock.now += 30
    schedule.record_result(args[0], token, 'published', publication_id='publication-a')
    assert schedule.snapshot()['next_attempt_at'] == deadline
    assert draws == [121]


def test_safe_summary_advertises_effective_four_per_hour_policy(setup):
    schedule, _ = configure(setup)
    summary = schedule.safe_summary()
    for key, value in POLICY.items():
        assert summary['limits'][key] == value
    assert summary['limits']['rolling_window_seconds'] == 3600
    assert summary['limits']['cooldown_seconds'] == 28800


def test_four_attempts_enforce_rolling_window_even_with_short_draws(setup, monkeypatch):
    schedule, clock = configure(setup)
    monkeypatch.setattr('clipper.publication_schedule.secrets.randbelow', lambda upper: 0)
    first = schedule.snapshot()['next_due_at']
    clock.now = first
    for index in range(1, 5):
        args = binding(index)
        token = schedule.issue_permit(*args)
        schedule.consume_permit(*args, token, f'publication-{index}')
        schedule.record_result(args[0], token, 'submitted', publication_id=f'publication-{index}')
        if index < 4:
            clock.now = schedule.snapshot()['next_due_at']
    assert schedule.safe_summary()['used_in_current_window'] == 4
    assert schedule.snapshot()['next_due_at'] == first + 3600
    clock.now = first + 3599
    with pytest.raises(ScheduleWait):
        schedule.issue_permit(*binding(5))
    clock.now = first + 3600
    assert schedule.issue_permit(*binding(5))


def test_final_consume_rechecks_rolling_limit_after_issuance(setup):
    schedule, clock = configure(setup)
    first = schedule.snapshot()['parameters']['first_probe_at']
    clock.now = first + 4000
    state = schedule.snapshot()
    state.update(phase='draining', next_attempt_at=clock())
    state['attempts'] = [
        {'consumed_at': clock() - age, 'status': 'submitted'}
        for age in (3500, 2600, 1700)
    ]
    schedule.path.write_text(json.dumps(state))
    args = binding(20)
    token = schedule.issue_permit(*args)
    state = schedule.snapshot()
    state['attempts'].append({'consumed_at': clock() - 850, 'status': 'submitted'})
    schedule.path.write_text(json.dumps(state))
    with pytest.raises(ScheduleWait) as error:
        schedule.consume_permit(*args, token, 'publication-final')
    assert error.value.next_due_at == clock() + 100
    assert schedule.snapshot()['inflight']['consumed_at'] is None
    clock.now += 100
    assert schedule.consume_permit(*args, token, 'publication-final')
    assert schedule.safe_summary()['used_in_current_window'] == 4


def test_failure_retains_eight_hour_cooldown_and_duplicate_does_not_extend_it(setup):
    schedule, clock, args, token = ready(setup)
    schedule.consume_permit(*args, token, 'publication-failed')
    schedule.record_result(args[0], token, 'failed', 137022, 'publication-failed')
    failed = schedule.snapshot()
    assert failed['phase'] == 'cooldown'
    assert failed['next_attempt_at'] == clock() + 28800
    clock.now += 100
    schedule.record_result(args[0], token, 'failed', 137022, 'publication-failed')
    assert schedule.snapshot()['next_attempt_at'] == failed['next_attempt_at']
    assert schedule.snapshot()['config']['pacing_policy'] == POLICY


@pytest.mark.parametrize('reason', ['', ' ', None])
def test_revision_requires_an_explicit_nonempty_reason(setup, reason):
    schedule, _ = setup
    before = schedule.snapshot()
    with pytest.raises(ScheduleError):
        schedule.configure_pacing(reason=reason)
    assert schedule.snapshot() == before


def test_revision_refuses_disabled_schedule(tmp_path):
    with pytest.raises(ScheduleError):
        PublicationSchedule(tmp_path).configure_pacing(reason=REASON)


def test_revision_refuses_inflight_permit_and_preserves_all_state(setup):
    schedule, clock = setup
    clock.now = schedule.snapshot()['next_due_at']
    schedule.issue_permit(*binding())
    before = schedule.snapshot()
    with pytest.raises(ScheduleError):
        schedule.configure_pacing(reason=REASON)
    assert schedule.snapshot() == before


def test_draining_revision_persists_a_future_random_deadline_once(setup, monkeypatch):
    schedule, clock = setup
    clock.now = schedule.snapshot()['next_due_at']
    args = binding()
    token = schedule.issue_permit(*args)
    schedule.consume_permit(*args, token, 'publication-legacy')
    schedule.record_result(args[0], token, 'submitted', publication_id='publication-legacy')
    old = schedule.snapshot()
    monkeypatch.setattr('clipper.publication_schedule.secrets.randbelow', lambda upper: 60)
    clock.now += 120
    schedule.configure_pacing(reason=REASON)
    revised = schedule.snapshot()
    assert revised['phase'] == 'draining'
    assert revised['next_attempt_at'] >= old['next_attempt_at']
    assert clock() + 840 <= revised['next_attempt_at'] <= max(clock(), old['next_attempt_at']) + 960
    assert revised['attempts'] == old['attempts']
    assert revised['request_sha256'] == old['request_sha256']
    assert PublicationSchedule(schedule.path.parent, clock).snapshot() == revised


@pytest.mark.parametrize('broken', [
    None,
    [],
    {},
    {**POLICY, 'max_submissions_per_window': 5},
    {**POLICY, 'max_submissions_per_window': True},
    {**POLICY, 'spacing_seconds': 0},
    {**POLICY, 'spacing_max_seconds': 839},
    {**POLICY, 'spacing_max_seconds': float('nan')},
    {**POLICY, 'distribution': 'random_each_poll'},
])
def test_corrupt_policy_fails_closed_at_all_gate_entrypoints(setup, broken):
    schedule, _ = configure(setup)
    state = schedule.snapshot()
    state['config']['pacing_policy'] = deepcopy(broken)
    schedule.path.write_text(json.dumps(state))
    restarted = PublicationSchedule(schedule.path.parent)
    with pytest.raises(ScheduleError):
        restarted.active()
    with pytest.raises(ScheduleError):
        restarted.snapshot()
    with pytest.raises(ScheduleError):
        restarted.issue_permit(*binding())


def test_missing_revised_policy_cannot_silently_restore_legacy_five_per_hour(setup):
    schedule, _ = configure(setup)
    state = schedule.snapshot()
    del state['config']['pacing_policy']
    schedule.path.write_text(json.dumps(state))
    with pytest.raises(ScheduleError):
        PublicationSchedule(schedule.path.parent).snapshot()


def test_worker_restarts_drain_newest_first_with_stable_random_pacing_for_two_hours(
        worker_fixture, monkeypatch):
    data, now, schedule, snapshot, api, make_worker = worker_fixture
    # Extend the shared fixture's six independently reviewed clips to twelve.
    template = deepcopy(snapshot['jobs'][-1])
    template_session = deepcopy(snapshot['sessions'][-1])
    subtitle = (data / 'exports' / template['id'] / 'subtitle-review.json').read_bytes()
    for index in range(6, 12):
        job, session = deepcopy(template), deepcopy(template_session)
        source = 10000. + index * 1000
        job.update(id=f'{index + 1:016x}', session_id=f'{100 + index:016x}',
                   anchor_id=f'{200 + index:016x}', created_at=source + 200)
        session.update(id=job['session_id'], created_at=source, capture_clock_started_at=source)
        folder = data / 'exports' / job['id']
        folder.mkdir(parents=True)
        (folder / 'clip.mp4').write_bytes(f'complete-video-{index}'.encode())
        (folder / 'cover.jpg').write_bytes(f'approved-cover-{index}'.encode())
        (folder / 'subtitle-review.json').write_bytes(subtitle)
        review = job['live_publication_review']
        review['expected_media'] = {
            'video_sha256': digest(folder / 'clip.mp4'),
            'cover_sha256': digest(folder / 'cover.jpg'),
        }
        write(folder / 'publication-review.json', review)
        write(folder / 'metadata.json', {'publication_metadata': job['publication_metadata']})
        snapshot['jobs'].append(job)
        snapshot['sessions'].append(session)

    schedule.configure_pacing(reason=REASON)
    draws = []
    values = iter([0, 120, 60, 20, 100, 40, 80, 60, 0, 120, 60, 0])

    def random_draw(upper):
        draws.append(upper)
        return next(values)

    monkeypatch.setattr('clipper.publication_schedule.secrets.randbelow', random_draw)
    first = schedule.snapshot()['next_due_at']
    end = first + 7200
    while schedule.snapshot()['next_due_at'] <= end:
        now[0] = schedule.snapshot()['next_due_at']
        previous_count = len(api.calls)
        make_worker().tick()
        count = len(api.calls)
        assert count == previous_count + 1
        api.complete('submitted', record_in_publisher=count % 2 == 0)
        make_worker().tick()
        deadline = schedule.snapshot()['next_due_at']
        drawn = len(draws)
        assert schedule.snapshot()['phase'] == 'draining'
        assert now[0] + 840 <= deadline
        for _ in range(3):
            restarted = PublicationSchedule(data, clock=lambda: now[0])
            assert restarted.snapshot()['next_due_at'] == deadline
            make_worker().tick()
            assert len(api.calls) == count
            assert len(draws) == drawn

    consumed = [row['consumed_at'] for row in schedule.snapshot()['attempts']]
    assert len(consumed) >= 8
    assert all(first <= stamp <= end for stamp in consumed)
    assert max(sum(stamp - 3600 < other <= stamp for other in consumed)
               for stamp in consumed) <= 4
    gaps = [b - a for a, b in zip(consumed, consumed[1:])]
    assert min(gaps) >= 840
    assert len(set(gaps)) > 1
    assert len(draws) == len(consumed)
    assert all(upper == 121 for upper in draws)
    expected = [job['id'] for job in reversed(snapshot['jobs'])][:len(api.calls)]
    assert [item['job_id'] for item, _ in api.calls] == expected
