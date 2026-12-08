#!/usr/bin/env python3
"""Retire old low-view uncommented archives to owner-only visibility.

The creator account is discovered remotely, including manually posted archives.
Every write has a private durable intent. Interrupted or ambiguous writes are
reconciled by GET only and are never repeated automatically. This worker never
constructs Store, deletes a video, or consumes the new-publication quota.
"""
from __future__ import annotations

import argparse
import asyncio
from copy import deepcopy
import fcntl
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
from clipper.bili_publish import BiliPublisher, PublishError
from clipper.config import Settings

VERSION = 1
MAX_WRITES_PER_SCAN = 10
WRITE_INTERVAL_SECONDS = 10
STOP_CODES = {-101, -111, -352, -400, -403, -412, -509, -702,
              403, 406, 412, 429, 601, 137022}
FIELDS = {'version', 'enabled', 'account_uid', 'age_seconds', 'views_below',
          'comments_equal', 'poll_seconds', 'autostart_worker'}
BV = re.compile(r'BV[A-Za-z0-9]{10}\Z')
PID = re.compile(r'[a-f0-9]{16}\Z')


class RetirementError(ValueError):
    """Only fixed, credential-free reason codes leave the worker."""


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name+f'.{os.getpid()}.tmp')
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush(); os.fsync(handle.fileno())
        temporary.replace(path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(fd)
        finally: os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path):
    try:
        if path.is_symlink() or path.stat().st_size > 16*1024*1024:
            raise RetirementError('retirement_file_invalid')
        value = json.loads(path.read_text())
    except (OSError, ValueError, TypeError):
        raise RetirementError('retirement_file_unreadable') from None
    if not isinstance(value, dict):
        raise RetirementError('retirement_file_invalid')
    return value


def uid(value):
    if isinstance(value, bool) or not re.fullmatch(r'[1-9][0-9]*', str(value)):
        raise RetirementError('retirement_account_invalid')
    return int(value)


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def count(value):
    return type(value) is int and value >= 0


def policy(data_dir):
    path = Path(data_dir)/'publication-retirement/policy.json'
    if not path.exists():
        return {'version': VERSION, 'enabled': False, 'autostart_worker': False}
    value = read_json(path)
    if (set(value) != FIELDS or type(value.get('version')) is not int or value['version'] != VERSION
            or type(value.get('enabled')) is not bool
            or type(value.get('autostart_worker')) is not bool
            or any(type(value.get(k)) is not int for k in
                   ('age_seconds', 'views_below', 'comments_equal', 'poll_seconds'))
            or value['age_seconds'] != 259200 or value['views_below'] not in {100, 200}
            or value['comments_equal'] != 0 or value['poll_seconds'] != 3600):
        raise RetirementError('retirement_policy_invalid')
    uid(value.get('account_uid'))
    return deepcopy(value)


class LocalAPI:
    def __init__(self, base_url):
        parsed = urlsplit(base_url)
        if (parsed.scheme != 'http' or parsed.hostname not in {'127.0.0.1', 'localhost', '::1'}
                or parsed.path not in {'', '/'} or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise RetirementError('retirement_local_api_required')
        self.client = httpx.AsyncClient(base_url=base_url.rstrip('/'), timeout=30,
                                       trust_env=False, follow_redirects=False)

    async def get(self, path):
        if path != '/api/publications':
            raise RetirementError('retirement_api_read_invalid')
        response = await self.client.get(path)
        response.raise_for_status()
        return response.json()

    async def refresh(self, pid):
        if not isinstance(pid, str) or not PID.fullmatch(pid):
            raise RetirementError('retirement_publication_identity_invalid')
        response = await self.client.post('/api/publications/'+pid+'/refresh')
        response.raise_for_status()
        return response.json()

    async def close(self):
        await self.client.aclose()


class RetirementWorker:
    def __init__(self, settings, client, *, base_url='http://127.0.0.1:6880',
                 api=None, clock=time.time, sleep=asyncio.sleep):
        self.settings, self.client, self.clock, self.sleep = settings, client, clock, sleep
        self.directory = Path(settings.data_dir)/'publication-retirement'
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.ledger_path = self.directory/'ledger.json'
        self.status_path = self.directory/'status.json'
        self.api, self.owns_api = (api or LocalAPI(base_url)), api is None
        self.ledger = read_json(self.ledger_path) if self.ledger_path.exists() else {'version': VERSION, 'entries': {}}
        if (self.ledger.get('version') != VERSION or not isinstance(self.ledger.get('entries'), dict)
                or any(not isinstance(k, str) or not k.isdigit() or not isinstance(v, dict)
                       or v.get('status') not in {'intent', 'hiding', 'private', 'uncertain', 'failed'}
                       for k, v in self.ledger['entries'].items())):
            raise RetirementError('retirement_ledger_invalid')
        self.stopping = False
        self.last_write_at = None

    async def close(self):
        if self.owns_api:
            await self.api.close()

    def _save(self, entry=None, *, action=None):
        self.ledger['updated_at'] = self.clock()
        atomic_json(self.ledger_path, self.ledger)
        if action:
            row = {'at': self.clock(), 'action': action}
            if entry:
                row.update({k: entry.get(k) for k in ('aid', 'bvid', 'title', 'status', 'reason')})
            path = self.directory/'events.jsonl'
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, 'a') as handle:
                handle.write(json.dumps(row, ensure_ascii=False)+'\n')
                handle.flush(); os.fsync(handle.fileno())

    def _progress(self, summary):
        summary['updated_at'] = self.clock()
        atomic_json(self.status_path, summary)

    def _identity(self, row, *, aid=None, bvid=None):
        return (isinstance(row, dict) and type(row.get('aid')) is int and row['aid'] > 0
                and isinstance(row.get('bvid'), str) and BV.fullmatch(row['bvid'])
                and not isinstance(row.get('owner_uid'), bool)
                and str(row.get('owner_uid')) == str(self.expected_uid)
                and (aid is None or row['aid'] == aid) and (bvid is None or row['bvid'] == bvid))

    def _eligible(self, row, now, *, fresh=False):
        if (not self._identity(row) or type(row.get('state')) is not int or row['state'] != 0
                or row.get('is_only_self') not in (0, False)
                or not finite(row.get('published_at')) or row['published_at'] <= 0
                or now-row['published_at'] <= 259200
                or not count(row.get('views')) or row['views'] >= getattr(self, 'views_below', 100)
                or not count(row.get('comments')) or row['comments'] != 0):
            return False
        return not fresh or (row.get('visibility') == 'public'
            and count(row.get('comments_total')) and row['comments_total'] == 0
            and row.get('comments_present') is False
            and finite(row.get('observed_at')) and -5 <= now-row['observed_at'] <= 300)

    def _retryable_preflight(self, entry):
        return (isinstance(entry, dict) and entry.get('status') == 'failed'
                and entry.get('reason') == 'preflight_unavailable'
                and count(entry.get('attempt_count')) and 0 < entry['attempt_count'] < 3
                and finite(entry.get('retry_after')) and entry['retry_after'] <= self.clock())

    async def _account(self):
        account = await self.client.account()
        if account.get('logged_in') is not True or str(account.get('uid')) != str(self.expected_uid):
            raise RetirementError('retirement_account_unavailable_or_changed')

    async def _local_map(self):
        try:
            data = await self.api.get('/api/publications')
            rows = data.get('publications')
            if not isinstance(rows, list):
                raise RetirementError('retirement_local_publications_invalid')
        except Exception:
            return None
        result = {}
        for row in rows:
            if not isinstance(row, dict) or type(row.get('aid')) is not int:
                continue
            identities = [row[k] for k in ('account_uid', 'expected_account_uid') if row.get(k) is not None]
            if (not identities or any(str(v) != str(self.expected_uid) for v in identities)
                    or not isinstance(row.get('id'), str) or not PID.fullmatch(row['id'])):
                continue
            result.setdefault(row['aid'], []).append(row)
        return result

    async def _sync(self, entry, local, summary):
        if local is None:
            entry['local_sync'] = {'status': 'pending', 'reason': 'local_api_unavailable'}
            self._save(); return
        matches = [p for p in local.get(entry['aid'], []) if p.get('bvid') == entry['bvid']]
        if not matches:
            entry['local_sync'] = {'status': 'not_recorded'}
            self._save(); return
        synced = set(entry.get('local_synced_pids') or [])
        pending = []
        for row in matches:
            if row['id'] in synced:
                continue
            try:
                result = await self.api.refresh(row['id'])
                result = result.get('publication', result)
                if result.get('status') != 'private':
                    raise RetirementError('retirement_local_state_not_private')
                synced.add(row['id']); summary['local_synced'] += 1
            except Exception:
                pending.append(row['id'])
        entry['local_synced_pids'] = sorted(synced)
        entry['local_sync'] = {'status': 'pending' if pending else 'synced', 'pending_pids': pending}
        self._save()

    async def _private(self, entry, observation, local, summary):
        entry.update(status='private', verified_at=self.clock(), verification=self._evidence(observation))
        self._save(entry, action='private_verified')
        await self._sync(entry, local, summary)

    async def _reconcile(self, entry, local, summary):
        try:
            detail = await self.client.retirement_snapshot(entry['aid'], self.expected_uid)
            if not self._identity(detail, aid=entry['aid'], bvid=entry['bvid']):
                raise RetirementError('retirement_identity_changed')
            if detail.get('visibility') == 'private':
                await self._private(entry, detail, local, summary)
                summary['reconciled'] += 1
                return
            entry.update(status='uncertain', reason='write_outcome_not_confirmed_private', checked_at=self.clock())
        except Exception:
            entry.update(status='uncertain', reason='visibility_reconciliation_unavailable', checked_at=self.clock())
        self._save(entry, action='uncertain')
        summary['uncertain'] += 1

    @staticmethod
    def _evidence(row):
        return {k: deepcopy(row.get(k)) for k in
                ('aid', 'bvid', 'owner_uid', 'published_at', 'views', 'comments',
                 'state', 'is_only_self', 'title', 'comments_total',
                 'comments_present', 'visibility', 'observed_at')}

    async def run_once(self, dry_run=False):
        cfg = policy(self.settings.data_dir)
        self.views_below = cfg.get('views_below', 100)
        summary = {'version': VERSION, 'pid': os.getpid(), 'checked_at': self.clock(),
                   'last_scan_started_at': self.clock(), 'last_scan_completed_at': None,
                   'next_scan_at': None, 'dry_run': bool(dry_run), 'status': 'scanning', 'scanned': 0, 'eligible': 0,
                   'hidden': 0, 'skipped': 0, 'uncertain': 0, 'failed': 0,
                   'reconciled': 0, 'local_synced': 0, 'cursor': None, 'recent_actions': [],
                   'write_attempts': 0, 'batch_limit': MAX_WRITES_PER_SCAN}
        if not cfg.get('enabled'):
            summary.update(status='disabled', last_scan_completed_at=self.clock(), next_scan_at=self.clock()+3600)
            self._progress(summary); return summary
        self.expected_uid = uid(cfg['account_uid'])
        self._progress(summary)
        try:
            await self._account()
            local = await self._local_map()
            if not dry_run:
                for entry in self.ledger['entries'].values():
                    if str(entry.get('owner_uid')) != str(self.expected_uid):
                        raise RetirementError('retirement_ledger_account_changed')
                    if entry['status'] in {'intent', 'hiding', 'uncertain'}:
                        await self._reconcile(entry, local, summary)
                    elif entry['status'] == 'private':
                        await self._sync(entry, local, summary)
            rows = await self.client.creator_archives(self.expected_uid)
            if not isinstance(rows, list):
                raise RetirementError('retirement_archive_inventory_invalid')
            seen = set()
            for row in rows:
                if self.stopping:
                    summary['status'] = 'stopped'; break
                if summary['write_attempts'] >= MAX_WRITES_PER_SCAN:
                    summary['status'] = 'batch_limited'; break
                summary['scanned'] += 1
                summary['cursor'] = row.get('aid') if isinstance(row, dict) else None
                self._progress(summary)
                if not self._identity(row) or row['aid'] in seen:
                    summary['skipped'] += 1; continue
                seen.add(row['aid']); summary['cursor'] = row['aid']
                previous = self.ledger['entries'].get(str(row['aid']))
                if ((previous is not None and not self._retryable_preflight(previous))
                        or not self._eligible(row, self.clock())):
                    summary['skipped'] += 1; continue
                if not dry_run:
                    if self.last_write_at is not None:
                        await self.sleep(max(0, WRITE_INTERVAL_SECONDS-(self.clock()-self.last_write_at)))
                    await self._account()
                try:
                    detail = await self.client.retirement_snapshot(row['aid'], self.expected_uid)
                    if (not self._identity(detail, aid=row['aid'], bvid=row['bvid'])
                            or not self._eligible(detail, self.clock(), fresh=True)):
                        summary['skipped'] += 1; continue
                except PublishError as error:
                    if error.code is None or error.code in STOP_CODES:
                        raise
                    summary['skipped'] += 1; continue
                except Exception:
                    summary['skipped'] += 1; continue
                summary['eligible'] += 1
                action = {k: detail.get(k) for k in ('aid', 'bvid', 'title', 'published_at', 'views', 'comments',
                                                     'comments_total', 'comments_present', 'observed_at')}
                summary['recent_actions'] = (summary['recent_actions']+[action])[-20:]
                if dry_run:
                    continue
                entry = {'aid': row['aid'], 'bvid': row['bvid'], 'owner_uid': self.expected_uid,
                         'title': str(detail.get('title') or '')[:200], 'status': 'intent',
                         'attempted_at': self.clock(), 'evidence': self._evidence(detail),
                         'thresholds': {k: cfg[k] for k in ('age_seconds', 'views_below', 'comments_equal')},
                         'attempt_count': (previous.get('attempt_count', 0) if previous else 0)+1}
                if previous:
                    entry['previous_attempts'] = deepcopy(previous.get('previous_attempts') or [])+[
                        {k: deepcopy(previous.get(k)) for k in
                         ('status', 'reason', 'platform_code', 'error', 'attempted_at', 'evidence')}]
                self.ledger['entries'][str(row['aid'])] = entry
                self._save(entry, action='intent')
                try:
                    self.last_write_at = self.clock()
                    summary['write_attempts'] += 1
                    await self.client.set_only_self(row['aid'], self.expected_uid)
                except PublishError as error:
                    if not error.uncertain:
                        preflight = getattr(error, 'retirement_preflight', False) is True
                        entry.update(status='failed', reason='preflight_unavailable' if preflight else 'platform_rejected',
                                     platform_code=error.code, error=str(error)[:240])
                        if preflight:
                            entry['retry_after'] = self.clock()+cfg['poll_seconds']
                        self._save(entry, action='failed'); summary['failed'] += 1
                        if preflight or error.code is None or error.code in STOP_CODES:
                            summary['status'] = 'platform_stopped'; break
                        continue
                    entry.update(status='uncertain', reason='write_outcome_unknown', platform_code=error.code)
                    self._save(entry, action='uncertain')
                    await self._reconcile(entry, local, summary)
                    continue
                except Exception:
                    entry.update(status='uncertain', reason='write_outcome_unknown')
                    self._save(entry, action='uncertain')
                    await self._reconcile(entry, local, summary)
                    continue
                await self._reconcile(entry, local, summary)
                if entry['status'] == 'private':
                    summary['hidden'] += 1
            if summary['status'] == 'scanning':
                summary['status'] = 'complete'
        except Exception as error:
            summary.update(status='platform_stopped' if isinstance(error, PublishError)
                           and error.code in STOP_CODES else 'failed',
                           error=(str(error) if isinstance(error, (RetirementError, PublishError))
                                                  else 'retirement_scan_failed'),
                           platform_code=getattr(error, 'code', None))
        summary['finished_at'] = self.clock()
        summary['last_scan_completed_at'] = summary['finished_at']
        summary['next_scan_at'] = summary['finished_at']+cfg['poll_seconds']
        self._progress(summary)
        return summary


async def main_async(args):
    settings = Settings.from_env()
    if args.data_dir:
        settings.data_dir = args.data_dir
    directory = Path(settings.data_dir)/'publication-retirement'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory/'worker.lock').open('a+') as lock:
        os.chmod(lock.name, 0o600)
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: raise RetirementError('retirement_worker_already_running') from None
        stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        current = [None]
        def stop():
            stopped.set()
            if current[0]: current[0].stopping = True
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop)
        while not stopped.is_set():
            cfg = policy(settings.data_dir)
            # Keep the persisted retry deadline through ordinary API/worker
            # restarts; restarting must not hammer a limited upstream endpoint.
            previous_status = directory/'status.json'
            if not args.once and not args.dry_run and previous_status.exists():
                status = read_json(previous_status)
                due = status.get('next_scan_at')
                if finite(due) and due > time.time():
                    status.update(pid=os.getpid(), status='waiting_next_scan', updated_at=time.time())
                    atomic_json(previous_status, status)
                    try:
                        await asyncio.wait_for(stopped.wait(), timeout=min(due-time.time(), 3600))
                    except asyncio.TimeoutError:
                        pass
                    continue
            async with BiliPublisher(settings.upload_cookie()) as client:
                worker = RetirementWorker(settings, client, base_url=args.base_url)
                current[0] = worker
                try:
                    result = await worker.run_once(dry_run=args.dry_run)
                finally:
                    await worker.close(); current[0] = None
            print(json.dumps(result, ensure_ascii=False), flush=True)
            if args.once or args.dry_run:
                return 0 if result['status'] in {'complete', 'disabled', 'batch_limited'} else 1
            try:
                await asyncio.wait_for(stopped.wait(), timeout=cfg.get('poll_seconds', 3600))
            except asyncio.TimeoutError:
                pass
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path)
    parser.add_argument('--base-url', default='http://127.0.0.1:6880')
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    try:
        return asyncio.run(main_async(args))
    except (RetirementError, OSError):
        print(json.dumps({'status': 'failed', 'error': 'retirement_worker_unavailable'}), flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
