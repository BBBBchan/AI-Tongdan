import httpx
import pytest

from clipper.observer.bilibili import BilibiliClient


async def test_browser_json_cookie_keeps_later_auth_and_device_pairs_exactly():
    expected = {
        "before": "first",
        "bmg_af_sc": '{"none":{"on":1,"def":"i0.hdslb.com"}}',
        "SESSDATA": "synthetic%2Cencoded%2Avalue==",
        "bili_jct": "csrf-fixture",
        "buvid3": "browser-device-id",
        "rpdid": "|(u~)|)example'quoted",
        "empty": "",
    }
    cookie = "; ".join(f"{name}={value}" for name, value in expected.items()) + ";"
    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(200, json={"code": 0, "data": {"isLogin": True}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        bili = BilibiliClient(cookie=cookie, client=client)
        await bili._json("https://api.bilibili.com/x/web-interface/nav")
        await bili._json("/room/v1/Room/get_info", {"room_id": 1})
        for request in sent:
            pairs = dict(part.strip().split("=", 1) for part in request.headers["Cookie"].split(";"))
            assert pairs == expected
        assert all(item.domain == ".bilibili.com" and item.path == "/"
                   for item in client.cookies.jar)


async def test_browser_cookie_jar_never_sends_auth_to_unrelated_domains():
    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(200, json={"code": 0, "data": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        bili = BilibiliClient(cookie='preferences={"x":1}; SESSDATA=synthetic-login', client=client)
        await bili._json("https://bilibili.com.evil.test/path")
        await bili._json("https://video.example.test/path")
        assert all("Cookie" not in request.headers for request in sent)


@pytest.mark.parametrize("cookie", [
    "SESSDATA=value\r\nX-Injected: yes",
    "SESSDATA=value\nCookie: leaked",
    "SESSDATA=tab\tvalue",
    "SESSDATA=null\x00value",
    "SESSDATA=delete\x7fvalue",
    "SESSDATA=未编码",
    "=no-name",
    "bad name=value",
    "missing-equals",
])
def test_malformed_cookie_is_rejected_before_allocating_an_http_client(monkeypatch, cookie):
    def forbidden(*args, **kwargs):
        pytest.fail("malformed Cookie must fail before constructing a client")

    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    with pytest.raises(ValueError, match="BILIBILI_COOKIE") as caught:
        BilibiliClient(cookie=cookie)
    assert cookie not in str(caught.value)
