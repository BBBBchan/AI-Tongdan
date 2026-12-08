"""Optional dated title preferences preserve ordinary patrol safety."""
import asyncio
import json

import pytest

from clipper.config import Settings
from clipper.patrol import FollowingPatrol, read_title_priority


def make(tmp_path, policy=None):
    p = FollowingPatrol(Settings(data_dir=tmp_path), tmp_path / 'patrol')
    if policy is not None:
        (p.directory / 'priority.json').write_text(json.dumps(policy))
    p.rooms = [{'room_id': 1, 'name': 'ordinary', 'title': '普通直播'},
               {'room_id': 2, 'name': 'matching', 'title': '试玩影之刃： 零！'}]
    p.state['visits'] = [{'room': {'room_id': 2}, 'started_at': 100}]
    return p


def policy(**changes):
    return {'version': 1, 'enabled': True, 'title_keywords': ['影之刃零'],
            'expires_at': 2000, **changes}


@pytest.mark.parametrize('title', ['影之刃零试玩', '影之刃：零', '影之刃 零', '影之刃-零'])
def test_matching_titles_get_priority_without_losing_rotation(tmp_path, title):
    async def run():
        p = make(tmp_path, policy())
        p.rooms[1]['title'] = title
        assert p.select_room(p.rooms, 1000)['room_id'] == 2
        assert p.state['title_priority']['matched_count'] == 1
        p.rooms.append({'room_id': 3, 'title': '影之刃零'})
        assert p.select_room(p.rooms, 1000)['room_id'] == 3
        await p.client.aclose()
    asyncio.run(run())


@pytest.mark.parametrize('value', [None, policy(enabled=False), policy(expires_at=1000),
                                  policy(title_keywords=['别的游戏'])])
def test_no_active_match_falls_back_to_normal_patrol(tmp_path, value):
    async def run():
        p = make(tmp_path, value)
        assert p.select_room(p.rooms, 1000)['room_id'] == 1
        assert p.state['title_priority']['matched_count'] == 0
        await p.client.aclose()
    asyncio.run(run())


def test_retry_and_occupied_exclusions_are_preserved(tmp_path):
    async def run():
        p = make(tmp_path, policy())
        p.state['retry_after']['2'] = 1100
        assert p.select_room(p.rooms, 1000)['room_id'] == 1
        assert p.select_room(p.rooms, 1100)['room_id'] == 2
        assert p.select_room([p.rooms[0]], 1100)['room_id'] == 1
        p.state['retry_after']['1'] = 1200
        p.state['retry_after']['2'] = 1200
        assert p.select_room(p.rooms, 1100) is None
        await p.client.aclose()
    asyncio.run(run())


def test_explicit_next_room_overrides_title_priority(tmp_path):
    async def run():
        p = make(tmp_path, policy())
        p.capacity = lambda snapshot: None
        p.refreshed_at = 1000
        p.state['requested_next_room'] = 1
        selected = []
        async def request(*args, **kwargs):
            return {'sessions': [], 'jobs': [], 'anchors': []}
        async def start(room, snapshot):
            selected.append(room['room_id'])
        p.request, p.start_visit = request, start
        from unittest.mock import patch
        with patch('clipper.patrol.time.time', return_value=1000):
            await p.tick()
        assert selected == [1]
        await p.client.aclose()
    asyncio.run(run())


def test_policy_survives_restart_and_expires_at_exact_deadline(tmp_path):
    async def run():
        p = make(tmp_path, policy())
        assert p.select_room(p.rooms, 1999)['room_id'] == 2
        await p.client.aclose()
        resumed = FollowingPatrol(Settings(data_dir=tmp_path), tmp_path / 'patrol')
        assert resumed.select_room(p.rooms, 1999)['room_id'] == 2
        assert resumed.select_room(p.rooms, 2000)['room_id'] == 1
        assert resumed.state['title_priority']['status'] == 'expired'
        await resumed.client.aclose()
    asyncio.run(run())


@pytest.mark.parametrize('broken', [{}, [], policy(expires_at=float('nan')),
    policy(expires_at=True), policy(enabled='true'), policy(title_keywords=['： -']),
    policy(title_keywords='影之刃零'), policy(title_keywords=['影之刃零'] * 9),
    policy(version=True), policy(secret='must_not_be_exposed')])
def test_bad_policy_falls_back_without_exposing_raw_fields(tmp_path, broken):
    async def run():
        p = make(tmp_path, broken)
        assert p.select_room(p.rooms, 1000)['room_id'] == 1
        assert p.state['title_priority'] == {'enabled': False, 'status': 'invalid', 'matched_count': 0}
        await p.client.aclose()
    asyncio.run(run())


def test_malformed_policy_does_not_stop_patrol(tmp_path):
    path = tmp_path / 'priority.json'
    path.write_text('{bad')
    assert read_title_priority(path, 1000)['status'] == 'invalid'
