#!/usr/bin/env python3
"""Submit reviewed inventory through the shared cooldown and pacing gate.

Reads SQLite in query-only mode; never constructs Store or calls Bilibili.
Only the local publication API receives a single-use exact-media permit.
Every POST is preceded by a durable intent; an uncertain request is reconciled,
never repeated. Selection is refreshed before every dispatch, newest source first.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re
import signal
import sqlite3
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
from clipper.publication_overlap import capture_span, overlaps, RESERVED
from clipper.publishing import validate_metadata
from scripts.run_publication_retries import (Workbench as BaseWorkbench,
    atomic_json, exclusive_lock, fingerprint)

ACTIVE = {'queued', 'uploading', 'submitting'}
SUCCESS = {'submitted', 'published'}
ID = re.compile(r'[a-f0-9]{16}\Z')
BV = re.compile(r'BV[A-Za-z0-9]{10}\Z')
METADATA_KEYS = {'title', 'description', 'tags', 'tid', 'copyright', 'source'}


class InventoryError(ValueError):
    """Only fixed reason codes leave local candidate validation."""


def positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def digest(path):
    path = Path(path)
    if not path.is_file() or path.is_symlink():
        raise InventoryError('candidate_file_missing_or_symlink')
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def read_local(path, root, maximum=16*1024*1024):
    path, root = Path(path), Path(root).resolve()
    if (path.is_symlink() or not path.resolve().is_relative_to(root)
            or not path.is_file() or path.stat().st_size > maximum):
        raise InventoryError('candidate_receipt_path_invalid')
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise InventoryError('candidate_receipt_invalid')
    return value


def read_snapshot(data_dir):
    """A single read transaction gives a coherent view without startup writes."""
    database = (Path(data_dir)/'clipper.sqlite').resolve()
    with sqlite3.connect(database.as_uri()+'?mode=ro', uri=True, timeout=15) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        result = {name: [json.loads(row[0]) for row in db.execute('SELECT payload FROM '+name)]
                  for name in ('sessions', 'jobs', 'publications')}
    return result


class ReadOnlyView:
    def __init__(self, snapshot):
        self.sessions = {s['id']: s for s in snapshot['sessions']}
        self.jobs = {j['id']: j for j in snapshot['jobs']}

    def session(self, sid): return self.sessions.get(sid)
    def job(self, jid): return self.jobs.get(jid)


def _metadata(job, folder, data_dir):
    value = job.get('publication_metadata')
    if not isinstance(value, dict) or set(value) != METADATA_KEYS or validate_metadata(value) != value:
        raise InventoryError('approved_metadata_invalid')
    stored = read_local(folder/'metadata.json', data_dir)
    if stored.get('publication_metadata') != value:
        raise InventoryError('approved_metadata_changed')
    return deepcopy(value)


def _live_proof(job, folder, metadata, publications, data_dir):
    audit = read_local(folder/'publication-review.json', data_dir)
    review = job.get('live_publication_review') or {}
    if (audit.get('outcome', audit.get('status')) != 'ready'
            or (audit.get('decision') or {}).get('ready') is not True
            or review.get('outcome', review.get('status')) != 'ready'):
        raise InventoryError('independent_review_not_ready')
    subtitle = read_local(folder/'subtitle-review.json', data_dir)
    subtitle_sha = digest(folder/'subtitle-review.json')
    if (subtitle.get('applied') is not True or subtitle.get('status') != 'complete'
            or subtitle.get('model') != 'Qwen3-ASR-1.7B'
            or subtitle.get('aligner') != 'Qwen3-ForcedAligner-0.6B'
            or subtitle.get('timing_basis') != 'forced_alignment'
            or audit.get('subtitle_report_sha256') != subtitle_sha
            or review.get('subtitle_report_sha256') != subtitle_sha):
        raise InventoryError('strong_asr_or_review_binding_invalid')
    for value in (review.get('approved_metadata'), audit.get('approved_metadata')):
        if value is not None and value != metadata:
            raise InventoryError('reviewed_copy_changed')
    hashes = {key: digest(folder/name) for key, name in
              (('video_sha256', 'clip.mp4'), ('cover_sha256', 'cover.jpg'))}
    bindings = [p.get('expected_media') for p in publications]
    bindings += [value for value in (review.get('expected_media'), audit.get('expected_media')) if value is not None]
    if not bindings or any(value != hashes for value in bindings):
        raise InventoryError('reviewed_media_unbound_or_changed')
    for p in publications:
        if p.get('metadata') != metadata:
            raise InventoryError('failed_publication_copy_changed')
    return hashes






def candidates(snapshot, data_dir, account_uid, *, new_only_after=None, job_ids=None):
    """Fail closed per candidate; one bad historical item cannot mask good stock."""
    if new_only_after is not None and not positive(new_only_after):
        raise InventoryError('new_only_cutoff_invalid')
    view = ReadOnlyView(snapshot)
    publications, ready, skipped = snapshot['publications'], [], {}
    protected = [p for p in publications if p.get('status') in RESERVED or p.get('aid') or p.get('bvid')]
    for job in snapshot['jobs']:
        jid = str(job.get('id',''))
        if job_ids is not None and jid not in job_ids:
            continue
        try:
            if (not ID.fullmatch(jid) or job.get('status') != 'complete' or job.get('superseded_by')
                    or not positive(job.get('duration')) or job['duration'] < 60
                    or (job.get('options') or {}).get('resolution') != 1080):
                raise InventoryError('completed_media_requirements_not_met')
            session = view.session(job.get('session_id')) or {}
            if not ID.fullmatch(str(job.get('anchor_id',''))):
                raise InventoryError('anchor_identity_invalid')
            own = [p for p in publications if p.get('job_id') == jid]
            if len(own)>1 or any(p in protected or p.get('status') != 'failed' for p in own):
                raise InventoryError('publication_protected_or_ambiguous')
            if any(str(p.get(key)) != str(account_uid) for p in own
                   for key in ('expected_account_uid','account_uid') if p.get(key) is not None):
                raise InventoryError('failed_publication_account_changed')
            if any(p.get('anchor_id') == job.get('anchor_id') for p in protected):
                raise InventoryError('anchor_already_reserved')
            span = None
            if session.get('mode') == 'live':
                if not positive((job.get('anchor') or {}).get('score')) or job['anchor']['score'] < 85:
                    raise InventoryError('historical_selection_threshold_not_met')
                span = capture_span(view,job)
                if new_only_after is not None and span['absolute_start'] < new_only_after:
                    raise InventoryError('source_before_resumption')
                source_time = span['absolute_end']
            else:
                raise InventoryError('unsupported_session_mode')
            # Apply the scope before hashing media or reopening review files.
            # An old source cannot become new by being rendered again later.
            folder = Path(data_dir)/'exports'/jid
            metadata = _metadata(job,folder,data_dir)
            if span:
                hashes = _live_proof(job,folder,metadata,own,data_dir)

            for other in protected:
                if (other.get('video_sha256') == hashes['video_sha256']
                        or (other.get('expected_media') or {}).get('video_sha256') == hashes['video_sha256']):
                    raise InventoryError('video_already_reserved')
                if span:
                    other_span = other.get('capture_span')
                    if not other_span:
                        old = view.job(other.get('job_id'))
                        if not old: raise InventoryError('historical_source_missing')
                        other_span = capture_span(view,old)
                    if other_span and overlaps(span,other_span):
                        raise InventoryError('source_overlaps_reserved_publication')
            ready.append({'job_id':jid,'publication_id':own[0]['id'] if own else None,
                'metadata':metadata,'expected_media':hashes,'expected_account_uid':str(account_uid),
                'source_time':source_time,'created_at':job.get('created_at') if positive(job.get('created_at')) else 0})
        except (InventoryError,ValueError,TypeError,KeyError,OSError):
            skipped[jid] = 'candidate_not_publishable'
    ready.sort(key=lambda item:(item['source_time'],item['created_at'],item['job_id']),reverse=True)
    return ready, skipped


class Workbench(BaseWorkbench):
    def submit(self,item,permit):
        response=self.client.post('/api/jobs/'+item['job_id']+'/publish',json={
            **deepcopy(item['metadata']), 'expected_media':item['expected_media'],
            'expected_account_uid':int(item['expected_account_uid']), 'schedule_permit':permit})
        response.raise_for_status()
        return response.json()


class ScheduledPublicationWorker:
    def __init__(self,data_dir,api,schedule,*,state_path=None,snapshot_reader=None,clock=time.time):
        self.data_dir,self.api,self.schedule,self.clock=Path(data_dir),api,schedule,clock
        self.path=Path(state_path) if state_path else self.data_dir/'scheduled-publications/status.json'
        self.snapshot_reader=snapshot_reader or (lambda:read_snapshot(self.data_dir))
        self.state=read_local(self.path,self.data_dir) if self.path.exists() else {'version':1,'created_at':clock(),'intent':None}

    def save(self,**values):
        self.state.update(values,updated_at=self.clock());atomic_json(self.path,self.state)

    def priority_plan(self, gate):
        plan, audit = self.state.get('priority_backlog'), self.state.get('priority_backlog_audit') or []
        if plan is None:
            if audit: raise InventoryError('priority_backlog_missing')
            return None
        if (not isinstance(plan,dict) or plan.get('version') != 1
                or not isinstance(plan.get('id'),str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',plan['id'])
                or str(plan.get('account_uid')) != str(gate.get('account_uid'))
                or not str(plan.get('streamer_uid','')).isdigit()
                or (int(plan['streamer_uid']) <= 0 and not (plan.get('streamer_uid') == '0'
                    and plan.get('selection_policy') == 'highest_score_backfill' and len(plan.get('items',[])) == 3))
                or plan.get('phase') not in {'active','completing','complete'}
                or not isinstance(plan.get('items'),list) or not 1 <= len(plan['items']) <= 200
                or not isinstance(plan.get('records'),dict)):
            raise InventoryError('priority_backlog_invalid')
        if 'minimum_spacing_seconds' in plan and (type(plan['minimum_spacing_seconds']) is not int
                or plan['minimum_spacing_seconds'] != 1200):
            raise InventoryError('priority_spacing_invalid')
        body={key:plan[key] for key in ('id','account_uid','streamer_uid','items')}
        if 'minimum_spacing_seconds' in plan:
            body['minimum_spacing_seconds'] = plan['minimum_spacing_seconds']
        if (plan.get('fingerprint') != fingerprint(body) or not isinstance(audit,list)
                or not any(isinstance(row,dict) and row.get('id')==plan['id']
                           and row.get('fingerprint')==plan['fingerprint'] for row in audit)):
            raise InventoryError('priority_backlog_binding_changed')
        ids=[]
        for item in plan['items']:
            if (not isinstance(item,dict) or not ID.fullmatch(str(item.get('job_id','')))
                    or str(item.get('expected_account_uid')) != str(gate.get('account_uid'))
                    or not isinstance(item.get('metadata'),dict)
                    or not isinstance(item.get('expected_media'),dict)
                    or set(item['expected_media']) != {'video_sha256','cover_sha256'}
                    or any(not re.fullmatch(r'[a-f0-9]{64}',str(v)) for v in item['expected_media'].values())):
                raise InventoryError('priority_backlog_item_invalid')
            ids.append(item['job_id'])
        if (len(set(ids)) != len(ids) or set(plan['records'])-set(ids)
                or any(not isinstance(row,dict) or row.get('status') not in {'submitted','skipped_overlap'}
                       for row in plan['records'].values())
                or plan['phase'] in {'completing','complete'} and
                   (not positive(plan.get('completed_at')) or set(plan['records']) != set(ids))):
            raise InventoryError('priority_backlog_records_invalid')
        return plan

    def priority_pending(self, snapshot, gate, plan):
        """Reconcile the frozen whitelist without weakening publication guards."""
        if plan['phase']=='complete': return None
        if plan['phase']=='completing':
            self.schedule.complete_priority_backlog(plan['id'],plan['completed_at'])
            plan['phase']='complete';self.save(priority_backlog=plan)
            return None
        view=ReadOnlyView(snapshot); pending=[]
        protected=[p for p in snapshot['publications'] if p.get('status') in RESERVED or p.get('aid') or p.get('bvid')]
        for item in plan['items']:
            jid=item['job_id']
            if jid in plan['records']: continue
            own=[p for p in snapshot['publications'] if p.get('job_id')==jid]
            if len(own)>1: raise InventoryError('priority_publication_ambiguous')
            if own and own[0].get('aid') and BV.fullmatch(str(own[0].get('bvid',''))):
                plan['records'][jid]={'status':'submitted','publication_id':own[0]['id'],
                    'bvid':own[0]['bvid'],'observed_at':self.clock()}
                continue
            if own and own[0].get('status') in RESERVED:
                raise InventoryError('priority_publication_still_reserved')
            job=view.job(jid)
            if not job: raise InventoryError('priority_job_missing')
            span=capture_span(view,job)
            expected_streamer = (str(item.get('streamer_uid')) if plan.get('selection_policy') == 'highest_score_backfill'
                                 and plan.get('streamer_uid') == '0' else str(plan['streamer_uid']))
            if not span or span['streamer_uid'] != expected_streamer:
                raise InventoryError('priority_streamer_changed')
            overlap=None
            for other in protected:
                if other.get('job_id')==jid: continue
                same=(other.get('video_sha256')==item['expected_media']['video_sha256']
                      or (other.get('expected_media') or {}).get('video_sha256')==item['expected_media']['video_sha256'])
                other_span=other.get('capture_span')
                if not same and not other_span:
                    old=view.job(other.get('job_id'))
                    if not old: raise InventoryError('priority_historical_source_missing')
                    other_span=capture_span(view,old)
                if same or other_span and overlaps(span,other_span):
                    if (other.get('status') in ACTIVE or other.get('status')=='uncertain') and not (
                            other.get('aid') and BV.fullmatch(str(other.get('bvid','')))):
                        raise InventoryError('priority_overlapping_publication_pending')
                    overlap=other;break
            if overlap:
                plan['records'][jid]={'status':'skipped_overlap','publication_id':overlap['id'],
                    'observed_at':self.clock()}
            else: pending.append(item)
        self.save(priority_backlog=plan)
        if not pending:
            plan.update(phase='completing',completed_at=self.clock())
            self.save(priority_backlog=plan)
            self.schedule.complete_priority_backlog(plan['id'],plan['completed_at'])
            plan['phase']='complete';self.save(priority_backlog=plan)
            return None
        return pending[0]

    def reconcile(self,snapshot,gate):
        intent=self.state.get('intent')
        inflight=gate.get('inflight')
        if not intent and not inflight: return False
        if not intent:
            # A permit from another interrupted caller is never dispatched here.
            intent={'job_id':inflight['job_id'],'permit':inflight['permit'],
                    'response_confirmed':False,'request_at':self.clock(),'recovered_without_local_intent':True}
            self.save(intent=intent)
        jid,permit=intent['job_id'],intent['permit']
        rows=[p for p in snapshot['publications'] if p.get('job_id')==jid]
        if len(rows)>1:
            self.schedule.record_result(jid,permit,'uncertain');self.save(status='uncertain');return True
        row=rows[0] if rows else None
        observed=bool(row and (row.get('status') in ACTIVE|SUCCESS
                      or (not intent.get('recovered_without_local_intent')
                          and intent.get('publication_id') is None and row.get('id'))))
        token_sha=hashlib.sha256(permit.encode()).hexdigest()
        ledger=[a for a in gate.get('attempts',[]) if a.get('permit_sha256')==token_sha]
        admitted=bool(intent.get('response_confirmed') or observed
            or inflight and inflight.get('job_id')==jid and
               (inflight.get('consumed_at') or inflight.get('status') in {'enqueued','submitting'})
            or any(a.get('consumed_at') for a in ledger))
        if row and row.get('aid') and BV.fullmatch(str(row.get('bvid',''))):
            self.schedule.record_result(jid,permit,'submitted',publication_id=row['id'])
            self.save(status='submitted',last_publication={k:row.get(k) for k in ('id','job_id','status','bvid','aid','url')},intent=None)
        elif row and row.get('status') in ACTIVE:
            intent.update(response_confirmed=True,publication_id=row['id'])
            self.save(status='waiting_submission',intent=intent)
        elif row and row.get('status')=='failed' and admitted:
            self.schedule.record_result(jid,permit,'failed',platform_code=row.get('platform_code'),publication_id=row['id'])
            self.save(status='cooldown',last_failure={'job_id':jid,'platform_code':row.get('platform_code')},intent=None)
        else:
            self.schedule.record_result(jid,permit,'uncertain',publication_id=row.get('id') if row else None)
            self.save(status='uncertain',intent=intent)
        return True

    def tick(self):
        from clipper.publication_schedule import ScheduleError,ScheduleWait
        self.schedule.refresh_submission_scope()
        gate=self.schedule.snapshot()
        scope=(gate.get('config') or {}).get('submission_scope')
        self.state['submission_scope']=deepcopy(scope)
        daily_quota=gate.get('daily_quota')
        self.state['daily_quota']=deepcopy(daily_quota)
        if not gate.get('enabled'):
            self.save(status='disabled');return
        snapshot=self.snapshot_reader()
        if self.reconcile(snapshot,gate):return
        if gate.get('phase')=='uncertain':
            self.save(status='uncertain');return
        try:
            plan=self.priority_plan(gate)
            priority_item=self.priority_pending(snapshot,gate,plan) if plan else None
        except (InventoryError,ValueError,TypeError,KeyError):
            self.save(status='priority_backlog_held',priority_backlog_error='priority_plan_or_candidate_unavailable');return
        if plan and plan['phase']=='complete':
            gate=self.schedule.snapshot();scope=(gate.get('config') or {}).get('submission_scope')
            self.state['submission_scope']=deepcopy(scope)
        due=gate.get('next_due_at')
        if type(due) in (int,float) and due>self.clock():
            status=('daily_limit_wait' if daily_quota and daily_quota['used']>=daily_quota['limit']
                    else 'cooldown' if gate.get('phase')=='cooldown' else 'paced_wait')
            self.save(status=status,
                      next_due_at=due,eligible_count=None,skipped_count=None);return
        if priority_item and plan.get('minimum_spacing_seconds'):
            submitted_at = [row['observed_at'] for row in plan['records'].values()
                            if row.get('status') == 'submitted']
            if submitted_at:
                spacing_due = max(submitted_at) + plan['minimum_spacing_seconds']
                if self.clock() < spacing_due:
                    self.save(status='priority_spacing_wait', next_due_at=spacing_due)
                    return
        if any(p.get('status') in ACTIVE for p in snapshot['publications']):
            self.save(status='waiting_existing_upload');return
        uid=gate.get('account_uid')
        account=self.api.get('/api/publishing/account')
        if not account.get('logged_in') or str(account.get('uid'))!=str(uid):
            self.save(status='account_unavailable_or_changed');return
        cutoff=(None if priority_item else scope['not_before']
                if scope and scope.get('mode')=='new_only' else None)
        selection_snapshot = snapshot
        if priority_item:
            # Keep historical jobs for overlap lookups without rehashing unrelated stock.
            selection_snapshot = {**snapshot, 'jobs': [job if job['id'] == priority_item['job_id']
                else {**job, 'status': 'priority_lookup_only'} for job in snapshot['jobs']]}
        backlog = (gate.get('config') or {}).get('inventory_backfill')
        if backlog and backlog.get('enabled') and not priority_item:
            if (backlog.get('order') != 'score_desc' or backlog.get('minimum_score') != 88
                    or not isinstance(backlog.get('job_ids'), list)
                    or any(not ID.fullmatch(str(jid)) for jid in backlog['job_ids'])
                    or len(set(backlog['job_ids'])) != len(backlog['job_ids'])):
                self.save(status='inventory_backfill_invalid'); return
            ready, skipped = [], {}
            jobs_by_id = {job['id']: job for job in snapshot['jobs']}
            for jid in backlog['job_ids']:
                job = jobs_by_id.get(jid) or {}
                if (job.get('anchor') or {}).get('score', 0) < 88:
                    continue
                found, rejected = candidates(snapshot, self.data_dir, uid, job_ids={jid})
                skipped.update(rejected)
                if found:
                    ready = found
                    break
            cutoff = None
        else:
            ready,skipped=candidates(selection_snapshot,self.data_dir,uid,new_only_after=cutoff)
        if priority_item:
            current=next((row for row in ready if row['job_id']==priority_item['job_id']),None)
            if (not current or any(current.get(key)!=priority_item.get(key)
                    for key in ('metadata','expected_media','expected_account_uid','source_time'))):
                self.save(status='priority_backlog_held',priority_backlog_error='frozen_reviewed_item_changed');return
            ready=[current]
        if not ready:
            self.save(status='waiting_fresh_clips' if cutoff is not None else 'waiting_approved_inventory',
                      eligible_count=0,skipped_count=len(skipped),next_due_at=due);return
        item=ready[0]
        current=self.api.get('/api/jobs/'+item['job_id'])
        if current.get('status')!='complete' or current.get('publication_metadata')!=item['metadata'] or current.get('superseded_by'):
            self.save(status='selection_changed');return
        try:
            permit=self.schedule.issue_permit(item['job_id'],int(uid),item['expected_media'],item['metadata'])
        except ScheduleWait as exc:
            self.save(status='schedule_wait',next_due_at=getattr(exc,'next_due_at',None));return
        except ScheduleError:
            self.save(status='schedule_blocked');return
        intent={'job_id':item['job_id'],'publication_id':item['publication_id'],'permit':permit,
            'request_at':self.clock(),'response_confirmed':False,'metadata_sha256':fingerprint(item['metadata']),
            'expected_media':item['expected_media']}
        if priority_item: intent['priority_backlog_id']=plan['id']
        self.save(status='dispatching',intent=intent,eligible_count=len(ready),skipped_count=len(skipped))
        try:
            response=self.api.submit(item,permit)
        except httpx.HTTPStatusError as exc:
            if 400<=exc.response.status_code<500:
                self.schedule.record_result(item['job_id'],permit,'failed')
                self.save(status='cooldown',intent=None,last_local_error='local_publish_rejected');return
            self.save(status='reconciling_post');return
        except Exception:
            self.save(status='reconciling_post');return
        if (response.get('job_id')!=item['job_id'] or not response.get('id')
                or response.get('status') not in ACTIVE|SUCCESS):
            self.schedule.record_result(item['job_id'],permit,'uncertain')
            self.save(status='uncertain');return
        intent.update(response_confirmed=True,publication_id=response['id'])
        self.save(status='waiting_submission',intent=intent)


def main():
    from clipper.publication_schedule import PublicationSchedule
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir',type=Path,default=ROOT/'data')
    parser.add_argument('--base-url',default='http://127.0.0.1:6880')
    parser.add_argument('--request',type=Path)
    parser.add_argument('--account-uid',type=int,required=True)
    parser.add_argument('--poll-seconds',type=float,default=15)
    parser.add_argument('--once',action='store_true')
    args=parser.parse_args()
    if not 1<=args.poll_seconds<=60:parser.error('poll-seconds must be between 1 and 60')
    stopped=False
    def stop(*_):
        nonlocal stopped
        stopped=True
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    schedule=PublicationSchedule(args.data_dir)
    if args.request:
        schedule.initialize(json.loads(args.request.read_text()),account_uid=args.account_uid)
    existing=schedule.snapshot()
    if not existing.get('enabled') or str(existing.get('account_uid'))!=str(args.account_uid):
        parser.error('An active schedule for the expected account is required')
    with exclusive_lock(args.data_dir/'scheduled-publications/worker'):
        api=Workbench(args.base_url)
        try:
            worker=ScheduledPublicationWorker(args.data_dir,api,schedule)
            worker.save(pid=__import__('os').getpid())
            while not stopped:
                try:worker.tick()
                except (OSError,sqlite3.Error,httpx.HTTPError,ValueError,TypeError,KeyError):
                    worker.save(status='retrying_local_state',error='local_state_temporarily_unavailable')
                print(json.dumps({k:worker.state.get(k) for k in ('status','next_due_at','eligible_count','last_failure')},ensure_ascii=False),flush=True)
                if args.once:break
                until=time.monotonic()+args.poll_seconds
                while not stopped and time.monotonic()<until:time.sleep(min(.5,max(0,until-time.monotonic())))
        finally:api.close()


if __name__=='__main__':main()
