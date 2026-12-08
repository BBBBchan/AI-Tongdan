"""No-network coverage of private visibility retirement and restart safety."""
from copy import deepcopy
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from clipper.bili_publish import PublishError
from scripts.run_publication_retirement import RetirementWorker, policy
import scripts.run_publication_retirement as retirement_module


UID = 123456
NOW = 1800000000.
POLICY = {'version': 1, 'enabled': True, 'account_uid': str(UID),
          'age_seconds': 259200, 'views_below': 100, 'comments_equal': 0,
          'poll_seconds': 3600, 'autostart_worker': True}


def row(aid=1001, **changes):
    return {'aid': aid, 'bvid': f'BV{aid:010d}', 'owner_uid': UID,
            'published_at': NOW-259201, 'views': 99, 'comments': 0,
            'state': 0, 'is_only_self': False, 'title': '一条符合条件的稿件',
            **changes}


def snapshot(aid=1001, **changes):
    return {**row(aid), 'comments_total': 0, 'comments_present': False,
            'visibility': 'public', 'observed_at': NOW, **changes}


class API:
    def __init__(self, publications=None):
        self.publications = publications or []
        self.refreshes = []
        self.fail_refresh = False

    async def get(self, path):
        assert path == '/api/publications'
        return {'publications': deepcopy(self.publications)}

    async def refresh(self, pid):
        self.refreshes.append(pid)
        if self.fail_refresh:
            raise OSError('temporary local service outage')
        return {'id': pid, 'status': 'private'}


class Client:
    def __init__(self, settings, rows=None):
        self.settings = settings
        self.rows = rows if rows is not None else [row()]
        self.details = {item['aid']: snapshot(item['aid']) for item in self.rows}
        self.writes = []
        self.reads = []
        self.uid = UID
        self.logged_in = True
        self.write_error = None
        self.commit_before_error = False
        self.intent_seen = []
        self.read_error = None

    async def account(self):
        return {'uid': self.uid, 'logged_in': self.logged_in}

    async def creator_archives(self, uid):
        assert uid == UID
        status = json.loads((self.settings.data_dir/'publication-retirement/status.json').read_text())
        assert status['status'] == 'scanning'
        assert status['pid'] > 0 and status['last_scan_started_at'] is not None
        return deepcopy(self.rows)

    async def retirement_snapshot(self, aid, uid):
        assert uid == UID
        self.reads.append(aid)
        if self.read_error:
            raise self.read_error
        return deepcopy(self.details[aid])

    async def set_only_self(self, aid, uid):
        assert uid == UID
        ledger_path = self.settings.data_dir/'publication-retirement/ledger.json'
        ledger = json.loads(ledger_path.read_text())
        entry = ledger['entries'][str(aid)]
        self.intent_seen.append(deepcopy(entry))
        assert entry['status'] in {'intent', 'hiding'}
        self.writes.append(aid)
        if self.write_error:
            if self.commit_before_error:
                self.details[aid].update(visibility='private', is_only_self=True)
            raise self.write_error
        self.details[aid].update(visibility='private', is_only_self=True)
        return {'code': 0}


@pytest.fixture
def setup(tmp_path):
    directory = tmp_path/'publication-retirement'
    directory.mkdir()
    (directory/'policy.json').write_text(json.dumps(POLICY))
    settings = SimpleNamespace(data_dir=tmp_path)
    client = Client(settings)
    api = API()
    now = [NOW]
    sleeps = []
    async def sleep(seconds):
        sleeps.append(seconds)
    def make():
        return RetirementWorker(settings, client, api=api,
                                clock=lambda: now[0], sleep=sleep)
    return settings, client, api, now, sleeps, make


def entry(settings, aid=1001):
    return json.loads((settings.data_dir/'publication-retirement/ledger.json').read_text())['entries'][str(aid)]


@pytest.mark.asyncio
async def test_qualifying_manual_archive_is_hidden_without_a_local_record(setup):
    settings, client, api, _, _, make = setup
    await make().run_once()
    assert client.writes == [1001]
    assert client.intent_seen
    assert entry(settings)['status'] == 'private'
    assert api.refreshes == []


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [
    {'published_at': NOW-259200}, {'published_at': NOW-259199},
    {'published_at': NOW+10}, {'published_at': None},
    {'views': 100}, {'views': 101}, {'views': None}, {'views': -1},
    {'views': True}, {'comments': 1}, {'comments': None},
    {'comments': False}, {'state': -1}, {'is_only_self': True},
])
async def test_creator_list_requires_strict_age_view_and_comment_evidence(setup, change):
    _, client, _, _, _, make = setup
    client.rows = [row(**change)]
    await make().run_once()
    assert client.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [
    {'views': 100}, {'comments': 1}, {'comments_total': 1},
    {'comments_present': True}, {'comments_total': None},
    {'comments_total': False}, {'comments_present': None}, {'published_at': NOW-259200},
    {'owner_uid': UID+1}, {'aid': 1002}, {'bvid': 'BV0000009999'},
])
async def test_fresh_snapshot_can_protect_an_archive_that_looked_eligible(setup, change):
    _, client, _, _, _, make = setup
    client.details[1001].update(change)
    await make().run_once()
    assert client.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize('logged_in,uid', [(False, UID), (True, UID+1)])
async def test_changed_or_logged_out_account_never_writes(setup, logged_in, uid):
    _, client, _, _, _, make = setup
    client.logged_in, client.uid = logged_in, uid
    try:
        await make().run_once()
    except (ValueError, PublishError):
        pass
    assert client.writes == []


@pytest.mark.asyncio
async def test_uncertain_public_archive_is_only_read_after_restart(setup):
    settings, client, _, now, _, make = setup
    client.write_error = PublishError('unknown write outcome', uncertain=True)
    await make().run_once()
    assert client.writes == [1001]
    assert entry(settings)['status'] == 'uncertain'
    client.write_error = None
    now[0] += 7200
    client.details[1001]['observed_at'] = now[0]
    await make().run_once()
    await make().run_once()
    assert client.writes == [1001]
    assert entry(settings)['status'] == 'uncertain'


@pytest.mark.asyncio
async def test_uncertain_write_that_committed_is_reconciled_as_private(setup):
    settings, client, _, _, _, make = setup
    client.write_error = PublishError('response lost', uncertain=True)
    client.commit_before_error = True
    await make().run_once()
    client.write_error = None
    await make().run_once()
    assert client.writes == [1001]
    assert entry(settings)['status'] == 'private'


@pytest.mark.asyncio
async def test_private_archive_local_sync_failure_retries_sync_without_another_hide(setup):
    settings, client, api, _, _, make = setup
    api.publications = [{'id': '0123456789abcdef', 'aid': 1001, 'bvid': row()['bvid'],
                         'account_uid': UID, 'status': 'published'}]
    api.fail_refresh = True
    await make().run_once()
    assert client.writes == [1001]
    assert entry(settings)['status'] == 'private'
    assert api.refreshes == ['0123456789abcdef']
    api.fail_refresh = False
    await make().run_once()
    assert client.writes == [1001]
    assert api.refreshes == ['0123456789abcdef', '0123456789abcdef']


@pytest.mark.asyncio
async def test_dry_run_revalidates_but_does_not_hide(setup):
    _, client, api, _, _, make = setup
    result = await make().run_once(dry_run=True)
    assert client.reads == [1001]
    assert not client.writes and not api.refreshes
    assert result['eligible'] == 1


@pytest.mark.asyncio
async def test_existing_private_archive_is_idempotent(setup):
    settings, client, _, _, _, make = setup
    await make().run_once()
    await make().run_once()
    assert client.writes == [1001]
    assert entry(settings)['status'] == 'private'


@pytest.mark.asyncio
async def test_definite_rejection_does_not_repeat_on_each_hourly_scan(setup):
    settings, client, _, _, _, make = setup
    client.write_error = PublishError('explicitly rejected', code=-403)
    await make().run_once()
    client.write_error = None
    await make().run_once()
    assert client.writes == [1001]
    assert entry(settings)['status'] == 'failed'


@pytest.mark.asyncio
async def test_multiple_changes_are_paced_without_wall_clock_waits(setup):
    _, client, _, _, sleeps, make = setup
    client.rows = [row(1001), row(1002)]
    client.details[1002] = snapshot(1002)
    await make().run_once()
    assert client.writes == [1001, 1002]
    assert any(delay >= 10 for delay in sleeps)


@pytest.mark.asyncio
async def test_ten_write_batch_resumes_remaining_archive_next_hour(setup):
    _, client, _, now, _, make = setup
    client.rows = [row(aid) for aid in range(1001, 1012)]
    client.details = {item['aid']: snapshot(item['aid']) for item in client.rows}
    first = await make().run_once()
    assert client.writes == list(range(1001, 1011))
    assert first['status'] == 'batch_limited'
    assert first['write_attempts'] == 10
    now[0] += 3600
    for detail in client.details.values():
        detail['observed_at'] = now[0]
    second = await make().run_once()
    assert client.writes == list(range(1001, 1012))
    assert second['write_attempts'] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('code', [-412, 429, -702, -101, -111, None])
async def test_read_access_restriction_stops_before_scanning_the_next_candidate(setup, code):
    _, client, _, _, _, make = setup
    client.rows = [row(1001), row(1002)]
    client.details[1002] = snapshot(1002)
    client.read_error = PublishError('B站读取暂不可用', code=code)
    result = await make().run_once()
    assert client.reads == [1001]
    assert client.writes == []
    assert result['status'] in {'failed', 'platform_stopped'}


@pytest.mark.asyncio
async def test_preflight_failure_has_three_bounded_attempts_and_persistent_history(setup):
    settings, client, _, now, _, make = setup
    error = PublishError('稿件身份读取暂不可用', code=-412)
    error.retirement_preflight = True
    client.write_error = error
    result = await make().run_once()
    first = entry(settings)
    assert first['status'] == 'failed'
    assert first['reason'] == 'preflight_unavailable'
    assert first['attempt_count'] == 1
    assert first['retry_after'] >= NOW+3600
    assert first['error'] == '稿件身份读取暂不可用'
    assert result['status'] in {'platform_stopped', 'failed'}

    # A restart before the saved deadline cannot create another wire attempt.
    await make().run_once()
    assert client.writes == [1001]
    for attempt in [2, 3]:
        now[0] = entry(settings)['retry_after']
        client.details[1001]['observed_at'] = now[0]
        await make().run_once()
        current = entry(settings)
        assert current['attempt_count'] == attempt
        assert len(current['previous_attempts']) >= attempt-1
    assert len(client.writes) == 3
    client.write_error = None
    now[0] += 7200
    client.details[1001]['observed_at'] = now[0]
    await make().run_once()
    assert len(client.writes) == 3


@pytest.mark.asyncio
async def test_preflight_retry_revalidates_metrics_and_can_succeed_once(setup):
    settings, client, _, now, _, make = setup
    error = PublishError('temporary identity read failed')
    error.retirement_preflight = True
    client.write_error = error
    await make().run_once()
    now[0] = entry(settings)['retry_after']
    client.details[1001].update(observed_at=now[0], comments_total=1)
    client.write_error = None
    await make().run_once()
    assert client.writes == [1001]
    # The retry is still due; a later fresh qualifying observation can finish.
    client.details[1001].update(comments_total=0)
    await make().run_once()
    assert client.writes == [1001, 1001]
    assert entry(settings)['status'] == 'private'
    assert entry(settings)['attempt_count'] == 2
    assert entry(settings)['previous_attempts']


@pytest.mark.asyncio
async def test_unknown_unmarked_write_error_stops_batch_without_automatic_retry(setup):
    settings, client, _, _, _, make = setup
    client.rows = [row(1001), row(1002)]
    client.details[1002] = snapshot(1002)
    client.write_error = PublishError('固定的未知错误')
    result = await make().run_once()
    assert client.writes == [1001]
    assert result['status'] in {'platform_stopped', 'failed'}
    assert entry(settings)['error'] == '固定的未知错误'
    client.write_error = None
    client.rows = [row(1001)]
    await make().run_once()
    assert client.writes == [1001]


@pytest.mark.asyncio
async def test_global_platform_rejection_stops_the_batch_and_progress_is_persisted(setup):
    settings, client, _, _, _, make = setup
    client.rows = [row(1001), row(1002)]
    client.details[1002] = snapshot(1002)
    client.write_error = PublishError('access denied', code=-403)
    result = await make().run_once()
    assert client.writes == [1001]
    assert result['status'] == 'platform_stopped'
    state = json.loads((settings.data_dir/'publication-retirement/status.json').read_text())
    assert state['scanned'] == 1 and state['cursor'] == 1001
    assert state['last_scan_completed_at'] == NOW
    assert state['next_scan_at'] == NOW+3600


@pytest.mark.parametrize('change', [
    {'age_seconds': 0}, {'views_below': 1000}, {'comments_equal': 1},
    {'poll_seconds': 0}, {'enabled': 'true'}, {'version': True},
    {'account_uid': ''}, {'autostart_worker': 'true'},
])
def test_invalid_policy_cannot_relax_retirement_rules(setup, change):
    settings, _, _, _, _, _ = setup
    p = settings.data_dir/'publication-retirement/policy.json'
    p.write_text(json.dumps({**POLICY, **change}))
    with pytest.raises(ValueError):
        policy(settings.data_dir)


@pytest.mark.asyncio
async def test_daemon_restart_waits_for_persisted_next_scan_before_constructing_client(setup, monkeypatch):
    settings, _, _, _, _, _ = setup
    settings.upload_cookie = lambda: 'fixture'
    (settings.data_dir/'publication-retirement/status.json').write_text(
        json.dumps({'status': 'platform_stopped', 'next_scan_at': NOW+3600}))
    monkeypatch.setattr(retirement_module, 'Settings', SimpleNamespace(from_env=lambda: settings))
    monkeypatch.setattr(retirement_module.time, 'time', lambda: NOW)
    calls = []
    def unexpected_client(cookie):
        calls.append(cookie)
        raise AssertionError('daemon must preserve the saved read-limit backoff')
    monkeypatch.setattr(retirement_module, 'BiliPublisher', unexpected_client)
    monkeypatch.setattr(asyncio.get_running_loop(), 'add_signal_handler', lambda *args: None)
    args = SimpleNamespace(data_dir=settings.data_dir, base_url='http://127.0.0.1:6880',
                           once=False, dry_run=False)
    task = asyncio.create_task(retirement_module.main_async(args))
    try:
        await asyncio.sleep(.01)
        assert not calls
        assert not task.done()
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize('once,dry_run', [(True, False), (False, True)])
async def test_explicit_single_scan_may_bypass_restart_delay(setup, monkeypatch, once, dry_run):
    settings, _, _, _, _, _ = setup
    settings.upload_cookie = lambda: 'fixture'
    (settings.data_dir/'publication-retirement/status.json').write_text(
        json.dumps({'status': 'platform_stopped', 'next_scan_at': NOW+3600}))
    monkeypatch.setattr(retirement_module, 'Settings', SimpleNamespace(from_env=lambda: settings))
    monkeypatch.setattr(retirement_module.time, 'time', lambda: NOW)
    monkeypatch.setattr(asyncio.get_running_loop(), 'add_signal_handler', lambda *args: None)
    calls = []
    class Context:
        def __init__(self, cookie): calls.append(cookie)
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
    class Worker:
        def __init__(self, *args, **kwargs): pass
        async def run_once(self, dry_run=False): return {'status': 'complete'}
        async def close(self): pass
    monkeypatch.setattr(retirement_module, 'BiliPublisher', Context)
    monkeypatch.setattr(retirement_module, 'RetirementWorker', Worker)
    args = SimpleNamespace(data_dir=settings.data_dir, base_url='http://127.0.0.1:6880',
                           once=once, dry_run=dry_run)
    assert await retirement_module.main_async(args) == 0
    assert calls == ['fixture']
