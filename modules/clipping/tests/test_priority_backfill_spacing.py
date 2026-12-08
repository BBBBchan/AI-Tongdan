from types import SimpleNamespace
from scripts.run_scheduled_publications import ScheduledPublicationWorker

def test_backfill_waits_twenty_minutes_and_survives_recreation():
    plan={'phase':'active','minimum_spacing_seconds':1200,'records':{'first':{'status':'submitted','observed_at':100.0}}}
    for now, waits in [(1299.9,True),(1300.0,False)]:
        calls=[]
        worker=ScheduledPublicationWorker.__new__(ScheduledPublicationWorker)
        worker.clock=lambda:now
        worker.state={}
        worker.save=lambda **kw:worker.state.update(kw)
        worker.schedule=SimpleNamespace(refresh_submission_scope=lambda:None,snapshot=lambda:{'enabled':True,'phase':'draining','next_due_at':0,'config':{},'account_uid':42})
        worker.snapshot_reader=lambda:{'publications':[]}
        worker.reconcile=lambda *args:False
        worker.priority_plan=lambda gate:plan
        worker.priority_pending=lambda *args:{'job_id':'second'}
        worker.api=SimpleNamespace(get=lambda path:(calls.append(path) or {'logged_in':False}))
        worker.tick()
        if waits:
            assert worker.state['status']=='priority_spacing_wait'
            assert worker.state['next_due_at']==1300
            assert calls==[]
        else:
            assert calls==['/api/publishing/account']
            assert worker.state['status']=='account_unavailable_or_changed'
