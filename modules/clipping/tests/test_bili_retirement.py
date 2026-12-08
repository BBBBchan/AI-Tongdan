"""No-network proof of owner-bound retirement reads and visibility-only writes."""
from urllib.parse import parse_qs

import httpx
import pytest

from clipper.bili_publish import BiliPublisher, PublishError


UID, AID, BVID = 42, 123, 'BV1234567890'
COOKIE = 'SESSDATA=test-session; bili_jct=test-csrf; DedeUserID=42'


@pytest.fixture(autouse=True)
def no_real_page_delay(monkeypatch):
    async def sleep(_seconds):
        pass
    monkeypatch.setattr('clipper.bili_publish.asyncio.sleep', sleep)


def archive(**changes):
    return {'aid': AID, 'bvid': BVID, 'mid': UID, 'state': 0, 'is_only_self': 0,
            'ptime': 100, 'ctime': 50, 'title': 'a clip', **changes}


def public(**changes):
    return {'aid': AID, 'bvid': BVID, 'owner': {'mid': UID}, 'state': 0,
            'pubdate': 90, 'stat': {'view': 20, 'reply': 0}, **changes}


def replies(**changes):
    return {'page': {'acount': 0, 'count': 0}, 'replies': None, 'top': {},
            'upper': {'top': None}, 'control': {}, **changes}


def transport(*, creator=None, view=None, reply=None, account_uid=UID, write_error=None):
    calls = []
    creator = archive() if creator is None else creator
    view = public() if view is None else view
    reply = replies() if reply is None else reply
    def handle(request):
        calls.append(request)
        path = request.url.path
        if path == '/x/web-interface/nav':
            data = {'isLogin': True, 'mid': account_uid, 'uname': 'owner'}
        elif path == '/x/vupre/web/archive/view':
            data = {'archive': creator}
        elif path == '/x/web-interface/view':
            assert 'Cookie' not in request.headers
            data = view
        elif path == '/x/v2/reply':
            data = reply
        elif path == '/x/vu/web/edit/visibility':
            assert request.method == 'POST'
            assert dict(request.url.params) == {'csrf': 'test-csrf'}
            assert request.headers['content-type'].split(';')[0] == 'application/x-www-form-urlencoded'
            assert parse_qs(request.content.decode()) == {
                'aid': [str(AID)], 'is_only_self': ['1'], 'csrf': ['test-csrf']}
            if write_error:
                raise write_error('SECRET-test-session', request=request)
            data = None
        else:
            pytest.fail('unexpected request: ' + str(request.url))
        return httpx.Response(200, json={'code': 0, 'data': data})
    return httpx.MockTransport(handle), calls


@pytest.mark.asyncio
async def test_snapshot_uses_later_published_time_and_checks_comments_and_anonymous_view(monkeypatch):
    monkeypatch.setattr('clipper.bili_publish.time.time', lambda: 1000)
    mock, calls = transport()
    async with BiliPublisher(COOKIE, transport=mock) as client:
        row = await client.retirement_snapshot(AID, UID)
    assert row == {'aid': AID, 'bvid': BVID, 'owner_uid': UID, 'state': 0,
                   'is_only_self': 0, 'title': 'a clip', 'observed_at': 1000,
                   'visibility': 'public', 'published_at': 100,
                   'creator_published_at': 100, 'public_pubdate': 90,
                   'views': 20, 'comments': 0, 'comments_total': 0,
                   'comments_present': False}
    request = next(r for r in calls if r.url.path == '/x/v2/reply')
    assert dict(request.url.params) == {'type': '1', 'oid': '123', 'pn': '1', 'ps': '1', 'sort': '0'}


@pytest.mark.asyncio
@pytest.mark.parametrize('creator,view', [
    (archive(ptime=0), public()), (archive(), public(pubdate=None)),
    (archive(ptime=1001), public()), (archive(), public(pubdate=1001)),
    (archive(ptime=True), public()),
])
async def test_missing_or_future_publication_dates_are_unknown(monkeypatch, creator, view):
    monkeypatch.setattr('clipper.bili_publish.time.time', lambda: 1000)
    mock, _ = transport(creator=creator, view=view)
    async with BiliPublisher(COOKIE, transport=mock) as client:
        assert (await client.retirement_snapshot(AID, UID))['published_at'] is None


@pytest.mark.asyncio
async def test_missing_counters_are_not_zero():
    mock, _ = transport(view=public(stat={}), reply=replies(page={}))
    async with BiliPublisher(COOKIE, transport=mock) as client:
        row = await client.retirement_snapshot(AID, UID)
    assert row['views'] is None and row['comments'] is None
    assert row['comments_total'] is None and row['comments_present'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', [
    replies(replies=[{'rcount': 2, 'replies': [{'rpid': 9}]}]),
    replies(top={'upper': {'rpid': 1}}), replies(upper={'top': {'rpid': 1}}),
    replies(page={'acount': 3, 'count': 0}), replies(hots=[{'rpid': 2}]),
    replies(top_replies=[{'rpid': 3, 'rcount': 2}]),
])
async def test_nested_pinned_or_counted_comments_block_retirement(reply):
    mock, _ = transport(reply=reply)
    async with BiliPublisher(COOKIE, transport=mock) as client:
        assert (await client.retirement_snapshot(AID, UID))['comments_present'] is True


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', [replies(control={'is_up_closed': True}),
                                  replies(config={'showreply': False}),
                                  replies(config={'read_only': True}),
                                  replies(control={'input_disable': True}),
                                  {'page': {'acount': 0}, 'replies': None}])
async def test_closed_or_incomplete_comment_data_is_unknown(reply):
    mock, _ = transport(reply=reply)
    async with BiliPublisher(COOKIE, transport=mock) as client:
        row = await client.retirement_snapshot(AID, UID)
    assert row['comments_present'] is None


@pytest.mark.asyncio
async def test_real_bilibili_empty_comments_shape_proves_zero_comments():
    # Exact empty-container shape observed read-only on aid 117522871355963.
    actual_empty = {
        'page': {'num': 1, 'size': 1, 'count': 0, 'acount': 0},
        'replies': None, 'top': None,
        'upper': {'mid': UID, 'top': None, 'vote': None},
        'config': {'showtopic': True, 'show_up_flag': True, 'read_only': False},
        'control': {'input_disable': False},
    }
    mock, _ = transport(reply=actual_empty)
    async with BiliPublisher(COOKIE, transport=mock) as client:
        row = await client.retirement_snapshot(AID, UID)
    assert row['comments_total'] == 0 and row['comments_present'] is False


@pytest.mark.asyncio
@pytest.mark.parametrize('missing', ['top', 'upper', 'replies', 'acount', 'upper_top'])
async def test_real_empty_shape_with_missing_proof_is_unknown(missing):
    reply = replies(top=None)
    if missing == 'acount':
        del reply['page']['acount']
    elif missing == 'upper_top':
        del reply['upper']['top']
    else:
        del reply[missing]
    mock, _ = transport(reply=reply)
    async with BiliPublisher(COOKIE, transport=mock) as client:
        row = await client.retirement_snapshot(AID, UID)
    assert row['comments_present'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('creator', [archive(is_only_self=1), archive(state=-50)])
async def test_private_verification_uses_owned_creator_state_without_public_failure_guess(creator):
    mock, calls = transport(creator=creator)
    async with BiliPublisher(COOKIE, transport=mock) as client:
        row = await client.retirement_snapshot(AID, UID)
    assert row['visibility'] == 'private' and row['owner_uid'] == UID
    assert [r.url.path for r in calls] == ['/x/web-interface/nav', '/x/vupre/web/archive/view']


@pytest.mark.asyncio
@pytest.mark.parametrize('creator,view', [
    (archive(mid=999), public()), (archive(aid=124), public()),
    (archive(), public(owner={'mid': 999})), (archive(), public(aid=124)),
    (archive(), public(bvid='BV0000000000')), (archive(is_only_self=None), public()),
    (archive(), public(owner='invalid')),
])
async def test_identity_or_visibility_mismatch_fails_closed(creator, view):
    mock, _ = transport(creator=creator, view=view)
    async with BiliPublisher(COOKIE, transport=mock) as client:
        with pytest.raises(PublishError):
            await client.retirement_snapshot(AID, UID)


@pytest.mark.asyncio
async def test_visibility_write_is_one_narrow_form_post_after_fresh_ownership_check():
    mock, calls = transport()
    async with BiliPublisher(COOKIE, transport=mock) as client:
        assert await client.set_only_self(AID, UID) == {'aid': AID, 'is_only_self': 1, 'accepted': True}
    assert [r.url.path for r in calls] == ['/x/web-interface/nav', '/x/vupre/web/archive/view',
                                        '/x/vu/web/edit/visibility']


@pytest.mark.asyncio
@pytest.mark.parametrize('wrong_account,wrong_owner', [(True, False), (False, True)])
async def test_visibility_write_never_runs_for_wrong_account_or_owner(wrong_account, wrong_owner):
    mock, calls = transport(account_uid=999 if wrong_account else UID,
                            creator=archive(mid=999 if wrong_owner else UID))
    async with BiliPublisher(COOKIE, transport=mock) as client:
        with pytest.raises(PublishError):
            await client.set_only_self(AID, UID)
    assert all(r.method == 'GET' for r in calls)


@pytest.mark.asyncio
async def test_ambiguous_visibility_write_is_not_retried_and_does_not_leak_credentials():
    mock, calls = transport(write_error=httpx.ReadTimeout)
    async with BiliPublisher(COOKIE, transport=mock) as client:
        with pytest.raises(PublishError) as error:
            await client.set_only_self(AID, UID)
    assert error.value.uncertain is True
    assert 'test-session' not in str(error.value)
    assert len([r for r in calls if r.method == 'POST']) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('status,code', [(412, -412), (429, 429)])
@pytest.mark.parametrize('stage', ['nav', 'owner', 'post'])
async def test_html_risk_control_preserves_code_and_distinguishes_preflight_from_write(status, code, stage):
    calls = []
    paths = {'nav': '/x/web-interface/nav', 'owner': '/x/vupre/web/archive/view',
             'post': '/x/vu/web/edit/visibility'}
    def handle(request):
        calls.append(request)
        if request.url.path == paths[stage]:
            return httpx.Response(status, text='<html>SECRET-test-session</html>',
                                  headers={'Content-Type': 'text/html'})
        if request.url.path == '/x/web-interface/nav':
            return httpx.Response(200, json={'code': 0, 'data': {'isLogin': True, 'mid': UID}})
        return httpx.Response(200, json={'code': 0, 'data': {'archive': archive()}})
    async with BiliPublisher(COOKIE, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PublishError) as error:
            await client.set_only_self(AID, UID)
    assert error.value.code == code
    assert error.value.uncertain is (stage == 'post')
    assert getattr(error.value, 'retirement_preflight', False) is (stage != 'post')
    assert 'SECRET' not in str(error.value) and 'test-session' not in str(error.value)
    assert len([r for r in calls if r.method == 'POST']) == (1 if stage == 'post' else 0)


@pytest.mark.asyncio
async def test_retirement_account_cache_expires_at_sixty_seconds(monkeypatch):
    now = [100.]
    monkeypatch.setattr('clipper.bili_publish.time.monotonic', lambda: now[0])
    mock, calls = transport()
    async with BiliPublisher(COOKIE, transport=mock) as client:
        assert await client._retirement_account(UID) == UID
        now[0] = 159.999
        assert await client._retirement_account(UID) == UID
        assert len(calls) == 1
        now[0] = 160.
        assert await client._retirement_account(UID) == UID
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_account_cache_does_not_cross_clients_or_target_identity():
    mock, calls = transport()
    async with BiliPublisher(COOKIE, transport=mock) as first:
        await first._retirement_account(UID)
        with pytest.raises(PublishError):
            await first._retirement_account(UID + 1)
        await first._retirement_account(UID)
    async with BiliPublisher('SESSDATA=other-session; bili_jct=other-csrf', transport=mock) as second:
        await second._retirement_account(UID)
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_account_read_rejection_is_preserved_and_failure_is_not_cached():
    calls = []
    def handle(request):
        calls.append(request)
        assert request.url.path == '/x/web-interface/nav'
        if len(calls) == 1:
            return httpx.Response(200, json={'code': -702, 'message': 'upstream only'})
        return httpx.Response(200, json={'code': 0, 'data': {'isLogin': True, 'mid': UID}})
    async with BiliPublisher(COOKIE, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PublishError) as error:
            await client._retirement_account(UID)
        assert error.value.code == -702
        assert await client._retirement_account(UID) == UID
        assert await client._retirement_account(UID) == UID
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_cached_identity_still_checks_owned_archive_for_every_write():
    mock, calls = transport()
    async with BiliPublisher(COOKIE, transport=mock) as client:
        await client.set_only_self(AID, UID)
        await client.set_only_self(AID, UID)
    assert len([r for r in calls if r.url.path == '/x/web-interface/nav']) == 1
    assert len([r for r in calls if r.url.path == '/x/vupre/web/archive/view']) == 2
    assert len([r for r in calls if r.method == 'POST']) == 2


def page_transport(pages):
    calls = []
    def handle(request):
        calls.append(request)
        if request.url.path == '/x/web-interface/nav':
            return httpx.Response(200, json={'code': 0, 'data': {'isLogin': True, 'mid': UID}})
        assert request.url.path == '/x/web/archives' and request.method == 'GET'
        assert request.url.params['status'] == 'pubed'
        page = int(request.url.params['pn'])
        return httpx.Response(200, json={'code': 0, 'data': pages(page)})
    return httpx.MockTransport(handle), calls


def list_item(aid, **changes):
    return {'Archive': archive(aid=aid, bvid=f'BV{aid:010d}', **changes), 'stat': {}}


@pytest.mark.asyncio
async def test_creator_list_pages_and_deduplicates_without_coercing_missing_metrics():
    def pages(pn):
        items = [list_item(i) for i in range(1, 11)] if pn == 1 else [list_item(10), list_item(11, ptime=None)]
        return {'page': {'pn': pn, 'ps': 10, 'count': 11}, 'arc_audits': items}
    mock, calls = page_transport(pages)
    async with BiliPublisher(COOKIE, transport=mock) as client:
        rows = await client.creator_archives(UID)
    assert len(rows) == 11 and rows[-1]['published_at'] is None
    assert rows[0]['views'] is None and rows[0]['comments'] is None
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_creator_list_waits_at_least_a_second_between_pages(monkeypatch):
    events = []
    async def sleep(seconds):
        events.append(('wait', seconds))
    monkeypatch.setattr('clipper.bili_publish.asyncio.sleep', sleep)
    def pages(pn):
        events.append(('page', pn))
        return {'page': {'pn': pn, 'ps': 10, 'count': 3}, 'arc_audits': [list_item(pn)]}
    mock, _ = page_transport(pages)
    async with BiliPublisher(COOKIE, transport=mock) as client:
        assert len(await client.creator_archives(UID)) == 3
    assert events == [('page', 1), ('wait', 1), ('page', 2), ('wait', 1), ('page', 3)]


@pytest.mark.asyncio
async def test_creator_page_rejection_does_not_retry_or_return_partial_results():
    calls = []
    def handle(request):
        calls.append(request)
        if request.url.path == '/x/web-interface/nav':
            return httpx.Response(200, json={'code': 0, 'data': {'isLogin': True, 'mid': UID}})
        pn = int(request.url.params['pn'])
        if pn == 2:
            return httpx.Response(200, json={'code': -702, 'message': 'upstream diagnostic only'})
        return httpx.Response(200, json={'code': 0, 'data': {
            'page': {'pn': pn, 'ps': 10, 'count': 3}, 'arc_audits': [list_item(pn)]}})
    async with BiliPublisher(COOKIE, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PublishError) as error:
            await client.creator_archives(UID)
    assert error.value.code == -702 and error.value.uncertain is False
    assert [r.url.params.get('pn') for r in calls[1:]] == ['1', '2']


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['owner', 'repeat', 'missing_page'])
async def test_creator_list_refuses_wrong_owner_repeated_or_incomplete_pages(kind):
    def pages(pn):
        if kind == 'missing_page':
            return {'arc_audits': []}
        return {'page': {'pn': pn, 'ps': 10, 'count': 2},
                'arc_audits': [list_item(1, mid=999 if kind == 'owner' else UID)]}
    mock, _ = page_transport(pages)
    async with BiliPublisher(COOKIE, transport=mock) as client:
        with pytest.raises(PublishError):
            await client.creator_archives(UID)


@pytest.mark.asyncio
async def test_creator_list_has_a_hard_page_bound():
    def pages(pn):
        return {'page': {'pn': pn, 'ps': 10, 'count': 5000}, 'arc_audits': [list_item(pn)]}
    mock, calls = page_transport(pages)
    async with BiliPublisher(COOKIE, transport=mock) as client:
        with pytest.raises(PublishError):
            await client.creator_archives(UID)
    assert len(calls) == 201
