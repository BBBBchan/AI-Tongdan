"""No-network coverage of durable submission permissions and pacing."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import threading

import pytest

from clipper.publication_schedule import PublicationSchedule, ScheduleError, ScheduleWait


class Clock:
    def __init__(self): self.now = 1000.
    def __call__(self): return self.now


def request(clock):
    return {'requested_at': clock(), 'first_probe_at': clock()+28800,
        'cooldown_seconds':28800, 'minimum_score':88, 'rolling_window_seconds':3600,
        'max_submissions_per_window':5, 'order':'newest_first'}


def binding(index=1):
    return (f'{index:016x}', 42,
        {'video_sha256':'a'*64,'cover_sha256':'b'*64}, {'title':'已审标题','tags':['直播切片']})


@pytest.fixture
def setup(tmp_path):
    clock=Clock();s=PublicationSchedule(tmp_path,clock);s.initialize(request(clock),account_uid=42)
    return s,clock


def ready(setup,index=1):
    schedule,clock=setup;clock.now=max(clock.now,schedule.snapshot()['next_due_at'] or 0)
    args=binding(index);token=schedule.issue_permit(*args)
    return schedule,clock,args,token


def test_initial_cooldown_and_idempotent_restart(setup):
    s,c=setup;original=s.snapshot();c.now+=400
    again=PublicationSchedule(s.path.parent,c);again.initialize(request(Clock()),account_uid=42)
    assert again.snapshot()['next_due_at']==original['next_due_at']
    with pytest.raises(ScheduleWait) as error:again.issue_permit(*binding())
    assert error.value.next_due_at==29800
    with pytest.raises(ScheduleError):again.validate_permit(*binding())


def test_permit_exact_binding_and_single_consumption(setup):
    s,c,args,token=ready(setup)
    for index in range(4):
        altered=list(deepcopy(args))
        if index==0:altered[0]='2'*16
        if index==1:altered[1]=43
        if index==2:altered[2]['video_sha256']='c'*64
        if index==3:altered[3]['title']='换了标题'
        with pytest.raises(ScheduleError):s.validate_permit(*altered,token)
    with pytest.raises(ScheduleError):s.validate_permit(*args,'x'*43)
    assert s.validate_permit(*args,token)
    s.bind_publication(*args,token,'publication-a')
    with pytest.raises(ScheduleError):s.consume_permit(*args,token,'publication-b')
    assert s.consume_permit(*args,token,'publication-a')
    with pytest.raises(ScheduleError):s.consume_permit(*args,token,'publication-a')
    assert len(s.snapshot()['attempts'])==1


def test_inflight_survives_restart_and_blocks_other_issuance(setup):
    s,c,args,token=ready(setup)
    restarted=PublicationSchedule(s.path.parent,c)
    assert restarted.snapshot()['inflight']['permit']==token
    with pytest.raises(ScheduleWait):restarted.issue_permit(*binding(2))


def test_double_issuance_is_atomic(setup):
    s,c=setup;c.now=29800;barrier=threading.Barrier(2)
    def issue(index):
        barrier.wait()
        try:return PublicationSchedule(s.path.parent,c).issue_permit(*binding(index))
        except ScheduleWait:return None
    with ThreadPoolExecutor(max_workers=2) as executor:results=list(executor.map(issue,[1,2]))
    assert sum(value is not None for value in results)==1


def test_failed_probe_waits_eight_hours_and_reconcile_does_not_extend_it(setup):
    s,c,args,token=ready(setup);s.consume_permit(*args,token,'p')
    s.record_result(args[0],token,'failed',137022,'p');due=c()+28800
    assert s.snapshot()['phase']=='cooldown' and s.snapshot()['next_due_at']==due
    c.now+=120;s.record_result(args[0],token,'failed',137022,'p')
    assert s.snapshot()['next_due_at']==due
    with pytest.raises(ScheduleWait):s.issue_permit(*binding(2))
    c.now=due;new=s.issue_permit(*binding(2));assert new!=token


def test_failure_before_final_post_does_not_count_as_post_but_cools_down(setup):
    s,c,args,token=ready(setup);s.record_result(args[0],token,'failed')
    assert s.safe_summary()['used_in_current_window']==0
    assert s.snapshot()['next_due_at']==c()+28800


def test_success_drains_smoothly_and_probe_counts_toward_five(setup):
    s,c,args,token=ready(setup);first=c()
    for index in range(1,6):
        if index>1:
            c.now=first+(index-1)*720;args=binding(index);token=s.issue_permit(*args)
        s.consume_permit(*args,token,f'p{index}');s.record_result(args[0],token,'submitted',publication_id=f'p{index}')
        assert s.snapshot()['phase']=='draining'
        with pytest.raises(ScheduleWait):s.issue_permit(*binding(index+1))
    assert s.safe_summary()['used_in_current_window']==5
    c.now=first+3599
    with pytest.raises(ScheduleWait):s.issue_permit(*binding(6))
    c.now=first+3600;assert s.issue_permit(*binding(6))


def test_rolling_limit_survives_a_clustered_history(setup):
    s,c=setup;state=s.snapshot();first=state['parameters']['first_probe_at']
    state.update(phase='draining',next_attempt_at=first)
    state['attempts']=[{'consumed_at':first+n*100,'status':'submitted'} for n in range(5)]
    s.path.write_text(json.dumps(state));c.now=first+1000
    assert s.snapshot()['next_due_at']==first+3600
    with pytest.raises(ScheduleWait):s.issue_permit(*binding())
    c.now=first+3600;assert s.issue_permit(*binding())


def test_uncertain_never_retries_and_can_be_reconciled_without_second_post(setup):
    s,c,args,token=ready(setup);s.consume_permit(*args,token,'p')
    s.record_result(args[0],token,'uncertain',publication_id='p');c.now+=100000
    restarted=PublicationSchedule(s.path.parent,c)
    assert restarted.snapshot()['phase']=='uncertain' and restarted.snapshot()['inflight']
    with pytest.raises(ScheduleError):restarted.issue_permit(*binding(2))
    with pytest.raises(ScheduleError):restarted.consume_permit(*args,token,'p')
    restarted.record_result(args[0],token,'published',publication_id='p')
    assert restarted.snapshot()['phase']=='draining'
    assert len(restarted.snapshot()['attempts'])==1


def test_success_without_consumption_and_unknown_results_are_rejected(setup):
    s,c,args,token=ready(setup)
    with pytest.raises(ScheduleError):s.record_result(args[0],token,'submitted')
    with pytest.raises(ScheduleError):s.record_result(args[0],'x'*43,'failed')


def test_safe_summary_never_exposes_permit(setup):
    s,c,args,token=ready(setup);text=json.dumps(s.safe_summary())
    assert token not in text and 'permit' not in text
    assert s.safe_summary()['inflight']['job_id']==args[0]


def test_missing_schedule_retains_existing_manual_workflow_but_corruption_closes(tmp_path):
    s=PublicationSchedule(tmp_path)
    assert not s.active() and s.validate_permit('anything',None,None,{}) is False
    s.path.write_text('{bad')
    with pytest.raises(ScheduleError):s.active()
    with pytest.raises(ScheduleError):s.validate_permit(*binding())


@pytest.mark.parametrize('value',[None,float('nan'),float('inf'),0,'tomorrow'])
def test_corrupt_deadline_never_defaults_to_immediate_submission(setup,value):
    s,c=setup;state=s.snapshot();state['next_attempt_at']=value;s.path.write_text(json.dumps(state))
    with pytest.raises(ScheduleError):PublicationSchedule(s.path.parent,c).active()
    with pytest.raises(ScheduleError):s.issue_permit(*binding())


@pytest.mark.parametrize('mutate',[
    lambda value:value.pop('next_attempt_at'),
    lambda value:value.update(account_uid='43'),
    lambda value:value['parameters'].update(cooldown_seconds=0),
    lambda value:value['parameters'].update(first_probe_at=1000),
    lambda value:value['parameters'].update(max_submissions_per_window=500),
])
def test_corrupt_restart_settings_fail_closed(setup,mutate):
    s,c=setup;state=s.snapshot();mutate(state);s.path.write_text(json.dumps(state))
    with pytest.raises(ScheduleError):PublicationSchedule(s.path.parent,c).snapshot()


def test_worker_autostart_opt_in_preserves_the_live_deadline(setup):
    s,c=setup;before=s.snapshot();assert before['config']['autostart_worker'] is False
    s.set_worker_autostart(True);after=s.snapshot()
    assert after['config']['autostart_worker'] is True
    assert before['next_attempt_at']==after['next_attempt_at']
    assert before['request_sha256']==after['request_sha256']
