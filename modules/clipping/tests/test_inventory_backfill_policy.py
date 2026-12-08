from copy import deepcopy
from types import SimpleNamespace
import pytest
from clipper.publication_schedule import PublicationSchedule
import scripts.run_scheduled_publications as module

def test_35_attempt_daily_cap_and_random_day_spread():
    state={'phase':'draining','next_attempt_at':0,'config':{'daily_limit':PublicationSchedule.DAILY_35,'pacing_policy':PublicationSchedule.BACKFILL_SPREAD},'attempts':[{'consumed_at':100000} for _ in range(34)]}
    q=PublicationSchedule._daily_usage(state,100001)
    assert (q['limit'],q['used'],q['remaining'])==(35,34,1)
    state['attempts'].append({'consumed_at':100000})
    assert PublicationSchedule._due(state,100001)==q['next_reset_at']
    for _ in range(20):assert 2100<=PublicationSchedule._next_interval(state)<=2820

def test_inventory_uses_frozen_score_order_without_new_only_cutoff(monkeypatch):
    first,second='a'*16,'b'*16
    gate={'enabled':True,'phase':'draining','next_due_at':0,'account_uid':42,'config':{'submission_scope':{'mode':'new_only','not_before':999999},'inventory_backfill':{'enabled':True,'order':'score_desc','minimum_score':88,'job_ids':[first,second]}}}
    snapshot={'publications':[],'jobs':[{'id':second,'anchor':{'score':88}},{'id':first,'anchor':{'score':95}}]}
    calls=[]
    def check(snap,data,uid,**kw):
        calls.append(kw)
        raise RuntimeError('selection checked')
    monkeypatch.setattr(module,'candidates',check)
    w=module.ScheduledPublicationWorker.__new__(module.ScheduledPublicationWorker)
    w.data_dir='unused';w.clock=lambda:1000;w.state={};w.save=lambda **kw:w.state.update(kw)
    w.schedule=SimpleNamespace(refresh_submission_scope=lambda:None,snapshot=lambda:deepcopy(gate))
    w.snapshot_reader=lambda:snapshot;w.reconcile=lambda *args:False
    w.priority_plan=lambda gate:None;w.api=SimpleNamespace(get=lambda path:{'logged_in':True,'uid':42})
    with pytest.raises(RuntimeError,match='selection checked'):w.tick()
    assert calls==[{'job_ids':{first}}]
