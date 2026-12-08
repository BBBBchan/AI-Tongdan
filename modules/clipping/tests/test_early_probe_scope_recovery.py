from contextlib import nullcontext
from copy import deepcopy
from clipper.publication_schedule import PublicationSchedule

def setup(state):
    s=PublicationSchedule.__new__(PublicationSchedule)
    s.clock=lambda:1000
    s._locked=lambda:nullcontext()
    s._read=lambda:deepcopy(state)
    s._write=lambda value:state.update(deepcopy(value))
    return s

def sample():
    return {'enabled':True,'phase':'draining','next_attempt_at':700,'parameters':{'first_probe_at':100},
        'config':{'daily_limit':PublicationSchedule.DAILY_30,'submission_scope':{'mode':'new_only','not_before':2000,'renew_after_failure':True}},
        'attempts':[{'status':'submitted','consumed_at':600,'result_at':650}],
        'manual_probe_authorizations':[{'at':500,'previous_next_attempt_at':2000}],
        'priority_backlog_completions':[{'completed_at':900}]}

def test_early_probe_releases_obsolete_future_scope_after_backfill():
    state=sample();s=setup(state);s.refresh_submission_scope()
    assert state['config']['submission_scope']['not_before']==900
    s.refresh_submission_scope()
    assert len(state['submission_scope_changes'])==1

def test_no_authorization_or_success_does_not_relax_scope():
    for key in ['manual_probe_authorizations','attempts']:
        state=sample();state[key]=[];setup(state).refresh_submission_scope()
        assert state['config']['submission_scope']['not_before']==2000

def test_quota_fence_and_unrelated_future_cutoff_are_preserved():
    state=sample();state['attempts']*=30;setup(state).refresh_submission_scope()
    assert state['config']['submission_scope']['not_before']>=2000
    state=sample();state['config']['submission_scope']['not_before']=3000
    setup(state).refresh_submission_scope()
    assert state['config']['submission_scope']['not_before']==3000
