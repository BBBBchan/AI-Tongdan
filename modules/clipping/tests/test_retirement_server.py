"""Retirement controls stay opt-in and expose only safe operational fields."""
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from clipper.config import Settings
from clipper import server


POLICY_KEYS = {
    'version', 'enabled', 'account_uid', 'age_seconds', 'views_below',
    'comments_equal', 'poll_seconds', 'autostart_worker',
}
STATUS_KEYS = {
    'pid', 'status', 'phase', 'updated_at', 'summary', 'next_scan_at',
    'last_scan_started_at', 'last_scan_completed_at',
}


def policy(**changes):
    return {
        'version': 1, 'enabled': True, 'account_uid': 42,
        'age_seconds': 3 * 86400, 'views_below': 100, 'comments_equal': 0,
        'poll_seconds': 300, 'autostart_worker': True, **changes,
    }


def write_control(data_dir, name, value):
    path = data_dir / 'publication-retirement' / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False))
    return path


@contextmanager
def running(data_dir, monkeypatch, *, spawn=None):
    spawn = spawn if spawn is not None else Mock()
    monkeypatch.setattr(server.subprocess, 'Popen', spawn)
    settings = Settings(data_dir=data_dir, import_roots=(data_dir,))
    with TestClient(server.create_app(settings)) as client:
        yield client, spawn


def test_missing_policy_is_disabled_by_default_and_returns_empty_status(tmp_path, monkeypatch):
    with running(tmp_path, monkeypatch) as (client, spawn):
        response = client.get('/api/publishing/retirement')
        assert response.status_code == 200
        assert response.json() == {'configured': False, 'policy': None, 'status': None}
        spawn.assert_not_called()


@pytest.mark.parametrize('account_uid', [42, '42'])
def test_explicit_opt_in_starts_only_the_retirement_worker(tmp_path, monkeypatch, account_uid):
    write_control(tmp_path, 'policy.json', policy(account_uid=account_uid))
    with running(tmp_path, monkeypatch) as (client, spawn):
        response = client.get('/api/publishing/retirement')
        assert response.status_code == 200
        assert response.json()['configured'] is True
        spawn.assert_called_once()
        command = spawn.call_args.args[0]
        worker = Path(server.__file__).resolve().parents[1] / 'scripts/run_publication_retirement.py'
        assert command == [sys.executable, '-u', str(worker), '--data-dir', str(tmp_path),
                           '--base-url', 'http://127.0.0.1:6880']
        assert spawn.call_args.kwargs['stdin'] is subprocess.DEVNULL
        assert spawn.call_args.kwargs['stderr'] is subprocess.STDOUT
        assert spawn.call_args.kwargs['start_new_session'] is True


@pytest.mark.parametrize('changes', [
    {'enabled': False},
    {'autostart_worker': False},
    {'enabled': 'true'},
    {'autostart_worker': 'true'},
    {'enabled': 1},
    {'autostart_worker': 1},
    {'version': 2},
    {'version': True},
    {'account_uid': 0},
    {'account_uid': -1},
    {'account_uid': '0'},
    {'account_uid': 'invalid'},
    {'account_uid': True},
])
def test_disabled_or_invalid_startup_controls_never_spawn(tmp_path, monkeypatch, changes):
    write_control(tmp_path, 'policy.json', policy(**changes))
    with running(tmp_path, monkeypatch) as (_, spawn):
        spawn.assert_not_called()


@pytest.mark.parametrize('missing_key', ['enabled', 'autostart_worker', 'version', 'account_uid'])
def test_incomplete_startup_opt_in_never_spawns(tmp_path, monkeypatch, missing_key):
    value = policy()
    value.pop(missing_key)
    write_control(tmp_path, 'policy.json', value)
    with running(tmp_path, monkeypatch) as (_, spawn):
        spawn.assert_not_called()


@pytest.mark.parametrize('contents', ['{bad json', '[]', 'null'])
def test_unreadable_or_nonobject_policy_does_not_start_worker(tmp_path, monkeypatch, contents):
    path = tmp_path / 'publication-retirement' / 'policy.json'
    path.parent.mkdir()
    path.write_text(contents)
    with running(tmp_path, monkeypatch) as (client, spawn):
        spawn.assert_not_called()
        response = client.get('/api/publishing/retirement')
        assert response.status_code == 200
        assert response.json()['configured'] is False
        assert response.json()['policy'] is None


def test_status_endpoint_uses_policy_and_status_field_whitelists(tmp_path, monkeypatch):
    value = policy(autostart_worker=False)
    value.update(cookie='never-expose-cookie', raw={'private': 'never-expose-raw'},
                 access_key='never-expose-access-key')
    status = {
        'pid': 1234, 'status': 'waiting', 'phase': 'scan', 'updated_at': 1000,
        'summary': {'checked': 5, 'eligible': 1, 'hidden': 1},
        'next_scan_at': 1300, 'last_scan_started_at': 990, 'last_scan_completed_at': 999,
        'cookie': 'never-expose-status-cookie', 'raw_response': {'private': 'raw-status'},
        'authorization': 'never-expose-authorization',
    }
    write_control(tmp_path, 'policy.json', value)
    write_control(tmp_path, 'status.json', status)
    with running(tmp_path, monkeypatch) as (client, spawn):
        response = client.get('/api/publishing/retirement')
        assert response.status_code == 200
        result = response.json()
        assert result['configured'] is True
        assert result['policy'] == {key: value[key] for key in POLICY_KEYS}
        assert result['status'] == {key: status[key] for key in STATUS_KEYS}
        assert set(result) == {'configured', 'policy', 'status'}
        assert all(marker not in response.text for marker in [
            'never-expose', 'raw_response', 'access_key', 'authorization', 'raw-status',
        ])
        spawn.assert_not_called()


def test_invalid_status_is_null_and_does_not_break_preview_api(tmp_path, monkeypatch):
    write_control(tmp_path, 'policy.json', policy(autostart_worker=False))
    status = tmp_path / 'publication-retirement' / 'status.json'
    status.write_text('{bad json')
    with running(tmp_path, monkeypatch) as (client, spawn):
        response = client.get('/api/publishing/retirement')
        assert response.status_code == 200
        assert response.json()['configured'] is True
        assert response.json()['status'] is None
        assert client.get('/api/health').status_code == 200
        spawn.assert_not_called()


def test_worker_launch_failure_does_not_prevent_server_startup(tmp_path, monkeypatch):
    write_control(tmp_path, 'policy.json', policy())
    spawn = Mock(side_effect=OSError('test process launch unavailable'))
    with running(tmp_path, monkeypatch, spawn=spawn) as (client, _):
        spawn.assert_called_once()
        assert client.get('/api/health').status_code == 200
        assert client.get('/api/publishing/retirement').status_code == 200
