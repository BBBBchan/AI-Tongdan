from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from clipper.publication_schedule import PublicationSchedule
from scripts.run_scheduled_publications import ScheduledPublicationWorker, candidates, digest, read_snapshot


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False))


def reference(path):
    return {'path': str(path), 'sha256': digest(path)}


def request(now):
    return {'requested_at': now, 'first_probe_at': now+28800, 'cooldown_seconds':28800,
            'minimum_score':88, 'rolling_window_seconds':3600,
            'max_submissions_per_window':5, 'order':'newest_first'}


class FakeAPI:
    def __init__(self, snapshot, schedule):
        self.snapshot, self.schedule = snapshot, schedule
        self.calls=[]
        self.account={'logged_in':True,'uid':42}
        self.behavior='accepted'

    def get(self,path):
        if path=='/api/publishing/account':return deepcopy(self.account)
        return deepcopy(next(j for j in self.snapshot['jobs'] if j['id']==path.rsplit('/',1)[1]))

    def submit(self,item,permit):
        self.calls.append((deepcopy(item),permit))
        if self.behavior=='timeout_unchanged':raise TimeoutError('response unknown')
        pid=item['publication_id'] or f'{900+len(self.calls):016x}'
        self.schedule.bind_publication(item['job_id'],42,item['expected_media'],item['metadata'],permit,pid)
        row=next((p for p in self.snapshot['publications'] if p['job_id']==item['job_id']),None)
        if row is None:
            row={'id':pid,'job_id':item['job_id'],'anchor_id':next(j['anchor_id'] for j in self.snapshot['jobs'] if j['id']==item['job_id'])}
            self.snapshot['publications'].append(row)
        row.update(status='queued',metadata=deepcopy(item['metadata']),expected_media=item['expected_media'])
        if self.behavior=='timeout_after_enqueue':raise TimeoutError('response lost after enqueue')
        return deepcopy(row)

    def complete(self,status='submitted',code=None,*,record_in_publisher=False):
        item,permit=self.calls[-1]
        row=next(p for p in self.snapshot['publications'] if p['job_id']==item['job_id'])
        self.schedule.consume_permit(item['job_id'],42,item['expected_media'],item['metadata'],permit,row['id'])
        row.update(status=status,platform_code=code)
        if status in {'submitted','published'}:row.update(aid=1000+len(self.calls),bvid='BV1234567890')
        if record_in_publisher:self.schedule.record_result(item['job_id'],permit,status,platform_code=code,publication_id=row['id'])
        return row


@pytest.fixture
def fixture(tmp_path):
    data=tmp_path/'data';data.mkdir()
    now=[1000.]
    schedule=PublicationSchedule(data,clock=lambda:now[0]);schedule.initialize(request(now[0]),account_uid=42)
    snapshot={'sessions':[],'jobs':[],'publications':[]}
    for i in range(6):
        jid,sid,aid=f'{i+1:016x}',f'{100+i:016x}',f'{200+i:016x}'
        source=10000.+i*1000
        snapshot['sessions'].append({'id':sid,'mode':'live','streamer_uid':321,
            'room':{'room_id':123,'owner_uid':321},'created_at':source,'capture_clock_started_at':source})
        metadata={'title':f'【主播】看点{i}','description':'素材来源','tags':['直播切片'],
            'source':'https://live.bilibili.com/123','tid':21,'copyright':2}
        folder=data/'exports'/jid;folder.mkdir(parents=True)
        (folder/'clip.mp4').write_bytes(f'complete-video-{i}'.encode())
        (folder/'cover.jpg').write_bytes(f'approved-cover-{i}'.encode())
        subtitle={'applied':True,'status':'complete','model':'Qwen3-ASR-1.7B',
            'aligner':'Qwen3-ForcedAligner-0.6B','timing_basis':'forced_alignment',
            'duration':120,'text':'这是完整的人声','words':[{'text':'这是完整的人声','start':0,'end':100}]}
        write(folder/'subtitle-review.json',subtitle)
        hashes={'video_sha256':digest(folder/'clip.mp4'),'cover_sha256':digest(folder/'cover.jpg')}
        review={'status':'ready','outcome':'ready','decision':{'ready':True},
            'subtitle_report_sha256':digest(folder/'subtitle-review.json'),
            'expected_media':hashes,'approved_metadata':metadata}
        write(folder/'publication-review.json',review)
        write(folder/'metadata.json',{'publication_metadata':metadata})
        snapshot['jobs'].append({'id':jid,'session_id':sid,'anchor_id':aid,'status':'complete',
            'duration':120,'created_at':source+200,'options':{'resolution':1080},
            'anchor':{'start':0,'end':120,'score':85},'publication_metadata':metadata,
            'live_publication_review':deepcopy(review)})
    api=FakeAPI(snapshot,schedule)
    def worker():return ScheduledPublicationWorker(data,api,schedule,snapshot_reader=lambda:deepcopy(snapshot),clock=lambda:now[0])
    return data,now,schedule,snapshot,api,worker


def test_waits_eight_hours_without_any_submission_and_recovers_after_restart(fixture):
    data,now,schedule,snapshot,api,make=fixture
    make().tick();assert not api.calls
    now[0]+=28799;make().tick();assert not api.calls
    now[0]+=1;make().tick();assert len(api.calls)==1
    assert api.calls[0][0]['job_id']==snapshot['jobs'][-1]['id']
    assert schedule.snapshot()['inflight']['kind']=='probe'


def test_any_definite_failed_probe_waits_another_eight_hours(fixture):
    _,now,schedule,_,api,make=fixture
    now[0]+=28800;worker=make();worker.tick();api.complete('failed',137022)
    worker.tick();assert schedule.snapshot()['phase']=='cooldown'
    assert schedule.snapshot()['next_due_at']==now[0]+28800
    now[0]+=28799;make().tick();assert len(api.calls)==1
    now[0]+=1;make().tick();assert len(api.calls)==2


def test_success_drains_smoothly_and_probe_counts_in_rolling_hour(fixture):
    _,now,schedule,_,api,make=fixture
    now[0]+=28800
    for i in range(5):
        worker=make();worker.tick();assert len(api.calls)==i+1
        api.complete('submitted');worker.tick()
        assert schedule.snapshot()['phase']=='draining'
        now[0]+=719;make().tick();assert len(api.calls)==i+1
        now[0]+=1
    consumed=[a['consumed_at'] for a in schedule.snapshot()['attempts']]
    assert len(consumed)==5 and all(b-a>=720 for a,b in zip(consumed,consumed[1:]))
    assert max(sum(at-3600<x<=at for x in consumed) for at in consumed)<=5
    make().tick();assert len(api.calls)==6


def test_drain_failure_returns_to_eight_hour_cooldown(fixture):
    _,now,schedule,_,api,make=fixture
    now[0]+=28800;w=make();w.tick();api.complete();w.tick()
    now[0]+=720;w.tick();api.complete('failed',601);w.tick()
    assert schedule.snapshot()['phase']=='cooldown'
    assert schedule.snapshot()['next_due_at']==now[0]+28800


def test_publisher_result_and_worker_reconciliation_are_idempotent(fixture):
    _,now,schedule,_,api,make=fixture
    now[0]+=28800;w=make();w.tick();api.complete('failed',137022,record_in_publisher=True)
    due=schedule.snapshot()['next_due_at'];now[0]+=40;make().tick()
    assert schedule.snapshot()['next_due_at']==due and len(api.calls)==1


def test_new_source_wins_over_recent_rerender_of_old_footage(fixture):
    data,_,_,snapshot,_,_=fixture
    snapshot['jobs'][0]['created_at']=9999999
    ready,_=candidates(snapshot,data,42)
    assert ready[0]['job_id']==snapshot['jobs'][-1]['id']


def test_old_eighty_five_point_stock_remains_eligible(fixture):
    data,_,_,snapshot,_,_=fixture
    ready,_=candidates(snapshot,data,42)
    assert len(ready)==6


def test_residual_held_status_with_ready_outcome_is_not_a_quality_rejection(fixture):
    data,_,_,snapshot,_,_=fixture
    job=snapshot['jobs'][-1];job['live_publication_review']['status']='held'
    ready,_=candidates(snapshot,data,42)
    assert ready[0]['job_id']==job['id']


@pytest.mark.parametrize('change',['video','cover','subtitle','metadata','held','superseded','short','lowres','weak_asr'])
def test_unsafe_candidate_is_skipped_without_masking_good_inventory(fixture,change):
    data,_,_,snapshot,_,_=fixture
    job=snapshot['jobs'][-1];folder=data/'exports'/job['id']
    if change=='video':(folder/'clip.mp4').write_bytes(b'changed video')
    elif change=='cover':(folder/'cover.jpg').write_bytes(b'changed cover')
    elif change=='subtitle':(folder/'subtitle-review.json').write_text('{}')
    elif change=='metadata':job['publication_metadata']['title']='new unauthorized copy'
    elif change=='held':job['live_publication_review']['outcome']='held'
    elif change=='superseded':job['superseded_by']='replacement'
    elif change=='short':job['duration']=59.99
    elif change=='lowres':job['options']['resolution']=720
    elif change=='weak_asr':
        p=folder/'subtitle-review.json';s=json.loads(p.read_text());s['model']='other';write(p,s)
    ready,skipped=candidates(snapshot,data,42)
    assert len(ready)==5 and job['id'] in skipped


@pytest.mark.parametrize('status',['uncertain','private','rejected','submitted','published','queued','uploading','submitting'])
def test_protected_publications_are_never_retried(fixture,status):
    data,_,_,snapshot,_,_=fixture
    job=snapshot['jobs'][-1]
    snapshot['publications'].append({'id':'f'*16,'job_id':job['id'],'anchor_id':job['anchor_id'],'status':status})
    ready,_=candidates(snapshot,data,42)
    assert job['id'] not in {i['job_id'] for i in ready}


def test_failed_publication_with_bv_is_protected(fixture):
    data,_,_,snapshot,_,_=fixture;job=snapshot['jobs'][-1]
    snapshot['publications'].append({'id':'f'*16,'job_id':job['id'],'status':'failed','bvid':'BV1234567890','aid':123})
    ready,_=candidates(snapshot,data,42);assert job['id'] not in {i['job_id'] for i in ready}


def test_source_overlap_and_same_video_are_excluded(fixture):
    data,_,_,snapshot,_,_=fixture;job=snapshot['jobs'][-1]
    snapshot['publications'].append({'id':'f'*16,'job_id':job['id'],'status':'published','aid':123,
        'capture_span':{'streamer_uid':'321','session_id':job['session_id'],'start':0,'end':120,
            'absolute_start':15000,'absolute_end':15120}})
    clone=deepcopy(job);clone['id']='a'*16;clone['anchor_id']='b'*16
    snapshot['jobs'].append(clone)
    import shutil
    shutil.copytree(data/'exports'/job['id'],data/'exports'/clone['id'])
    ready,_=candidates(snapshot,data,42)
    assert clone['id'] not in {i['job_id'] for i in ready}


def test_lost_response_reconciles_without_another_post(fixture):
    _,now,schedule,_,api,make=fixture
    api.behavior='timeout_after_enqueue';now[0]+=28800
    w=make();w.tick();assert len(api.calls)==1
    make().tick();assert len(api.calls)==1
    api.complete();make().tick();assert len(api.calls)==1 and schedule.snapshot()['phase']=='draining'


def test_unknown_post_with_unchanged_database_never_retries(fixture):
    _,now,schedule,_,api,make=fixture
    api.behavior='timeout_unchanged';now[0]+=28800
    make().tick();make().tick()
    assert len(api.calls)==1 and schedule.snapshot()['phase']=='uncertain'
    now[0]+=28800*3;make().tick();assert len(api.calls)==1


def test_unknown_retry_does_not_mistake_old_failed_row_for_new_failure(fixture):
    data,now,schedule,snapshot,api,make=fixture
    job=snapshot['jobs'][-1];r=job['live_publication_review']
    snapshot['publications'].append({'id':'f'*16,'job_id':job['id'],'anchor_id':job['anchor_id'],
        'status':'failed','metadata':job['publication_metadata'],'expected_media':r['expected_media'],
        'expected_account_uid':'42','account_uid':42,'platform_code':137022})
    api.behavior='timeout_unchanged';now[0]+=28800
    make().tick();make().tick()
    assert len(api.calls)==1 and schedule.snapshot()['phase']=='uncertain'


def test_orphaned_reserved_permit_never_dispatches_or_assumes_old_failure(fixture):
    _,now,schedule,snapshot,api,make=fixture
    job=snapshot['jobs'][-1];r=job['live_publication_review'];now[0]+=28800
    snapshot['publications'].append({'id':'f'*16,'job_id':job['id'],'status':'failed','platform_code':137022})
    schedule.issue_permit(job['id'],42,r['expected_media'],job['publication_metadata'])
    make().tick()
    assert not api.calls and schedule.snapshot()['phase']=='uncertain'


def test_account_change_prevents_grant_and_request(fixture):
    _,now,schedule,_,api,make=fixture
    now[0]+=28800;api.account['uid']=43;make().tick()
    assert not api.calls and schedule.snapshot()['inflight'] is None


def test_imported_files_do_not_enter_live_automatic_inventory(fixture):
    data, now, schedule, snapshot, api, make = fixture
    for session in snapshot['sessions']:
        session['mode'] = 'file'
    ready, skipped = candidates(snapshot, data, 42)
    assert not ready
    assert len(skipped) == len(snapshot['jobs'])
