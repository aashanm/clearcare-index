from __future__ import annotations

import csv
import hashlib
import io

import httpx
import pytest

from clearcare.http import FetchError, PoliteClient, parse_robots

from .conftest import UA


def robots_ok(body: str = "User-agent: *\nAllow: /\n"):
    return httpx.Response(200, text=body)


def test_user_agent_must_identify_project():
    with pytest.raises(ValueError):
        PoliteClient("python-httpx/0.27")


def test_sends_user_agent_and_hashes_body(make_client):
    seen = {}
    body = b"a,b\n1,2\n" * 1000

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return robots_ok()
        seen["ua"] = req.headers["user-agent"]
        return httpx.Response(200, content=body, headers={"content-type": "text/csv"})

    c = make_client(handler)
    data, rec = c.get_bytes("https://h.example/file.csv")
    assert data == body
    assert seen["ua"] == UA
    assert rec.sha256 == hashlib.sha256(body).hexdigest()
    assert rec.n_bytes == len(body)
    assert rec.complete and rec.status_code == 200
    assert rec.fetched_at.endswith("Z")


def test_stream_reader_feeds_csv_and_record_completes_after_drain(make_client):
    body = b"x,y\n1,2\n3,4\n"

    def handler(req):
        return robots_ok() if req.url.path == "/robots.txt" else httpx.Response(200, content=body)

    c = make_client(handler)
    with c.stream("https://h.example/f.csv") as dl:
        rows = list(csv.reader(io.TextIOWrapper(dl.reader(), encoding="utf-8")))
        rec = dl.drain()
    assert rows == [["x", "y"], ["1", "2"], ["3", "4"]]
    assert rec.complete and rec.sha256 == hashlib.sha256(body).hexdigest()


def test_record_incomplete_until_fully_read(make_client):
    def handler(req):
        return robots_ok() if req.url.path == "/robots.txt" else httpx.Response(200, content=b"abc")

    c = make_client(handler)
    with c.stream("https://h.example/f") as dl:
        assert dl.record.complete is False
        assert dl.record.sha256 is None
        dl.drain()
        assert dl.record.complete is True


def test_robots_disallow_blocks(make_client):
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path == "/robots.txt":
            return robots_ok("User-agent: *\nDisallow: /private/\n")
        return httpx.Response(200, content=b"ok")

    c = make_client(handler)
    with pytest.raises(FetchError) as ei:
        c.get_bytes("https://h.example/private/x.csv")
    assert ei.value.kind == "robots_disallowed"
    assert "/private/x.csv" not in calls
    # allowed path still works, robots fetched once
    c.get_bytes("https://h.example/public/x.csv")
    assert calls.count("/robots.txt") == 1


def test_robots_specific_to_our_token(make_client):
    def handler(req):
        if req.url.path == "/robots.txt":
            return robots_ok("User-agent: ClearCareIndex\nDisallow: /\n\nUser-agent: *\nAllow: /\n")
        return httpx.Response(200, content=b"ok")

    c = make_client(handler)
    with pytest.raises(FetchError) as ei:
        c.get_bytes("https://h.example/cms-hpt.txt")
    assert ei.value.kind == "robots_disallowed"


def test_robots_4xx_means_no_restrictions(make_client):
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, content=b"ok")

    c = make_client(handler)
    data, _ = c.get_bytes("https://h.example/cms-hpt.txt")
    assert data == b"ok"
    assert c.robots_for("https://h.example/").status == "unavailable"


def test_robots_5xx_means_disallow_all(make_client):
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(503)
        return httpx.Response(200, content=b"ok")

    c = make_client(handler, max_retries=1)
    with pytest.raises(FetchError) as ei:
        c.get_bytes("https://h.example/cms-hpt.txt")
    assert ei.value.kind == "robots_unreachable"


def test_global_crawl_delay_outside_group_is_honored(make_client, fake_clock):
    # Mirrors data.cms.gov, which writes Crawl-delay before any User-agent line.
    robots = "# comment\ncrawl-delay: 10\n\nUser-agent: *\nAllow: /\n"

    def handler(req):
        return (
            robots_ok(robots)
            if req.url.path == "/robots.txt"
            else httpx.Response(200, content=b"x")
        )

    c = make_client(handler, min_interval_s=1.0)
    c.get_bytes("https://data.example/a")
    fake_clock.sleeps.clear()
    c.get_bytes("https://data.example/b")
    assert sum(fake_clock.sleeps) >= 10.0


def test_parse_robots_group_crawl_delay():
    info = parse_robots("User-agent: *\nCrawl-delay: 5\nDisallow: /x\n")
    assert info.crawl_delay == 5.0
    assert info.allows("https://h/y") and not info.allows("https://h/x/1")


def test_min_interval_per_host_not_across_hosts(make_client, fake_clock):
    def handler(req):
        return robots_ok() if req.url.path == "/robots.txt" else httpx.Response(200, content=b"x")

    c = make_client(handler, min_interval_s=2.0)
    c.get_bytes("https://a.example/1")
    fake_clock.sleeps.clear()
    c.get_bytes("https://a.example/2")  # same host, back to back: waits the interval
    assert fake_clock.sleeps == [2.0]
    fake_clock.sleeps.clear()
    c.robots_for("https://b.example/")  # first contact with another host: no wait
    assert fake_clock.sleeps == []


def test_retries_503_then_succeeds_and_honors_retry_after(make_client, fake_clock):
    n = {"file": 0}

    def handler(req):
        if req.url.path == "/robots.txt":
            return robots_ok()
        n["file"] += 1
        if n["file"] == 1:
            return httpx.Response(503, headers={"retry-after": "7"})
        return httpx.Response(200, content=b"ok")

    c = make_client(handler)
    data, rec = c.get_bytes("https://h.example/f")
    assert data == b"ok"
    assert rec.attempts == 2
    assert 7.0 in fake_clock.sleeps


def test_retries_exhausted_raises_http_status(make_client):
    def handler(req):
        return robots_ok() if req.url.path == "/robots.txt" else httpx.Response(502)

    c = make_client(handler, max_retries=2)
    with pytest.raises(FetchError) as ei:
        c.get_bytes("https://h.example/f")
    assert ei.value.kind == "http_status" and ei.value.status_code == 502
    assert ei.value.attempts == 3


def test_404_is_not_retried(make_client):
    n = {"file": 0}

    def handler(req):
        if req.url.path == "/robots.txt":
            return robots_ok()
        n["file"] += 1
        return httpx.Response(404)

    c = make_client(handler)
    with pytest.raises(FetchError) as ei:
        c.get_bytes("https://h.example/cms-hpt.txt")
    assert ei.value.status_code == 404 and n["file"] == 1


def test_transport_error_retried(make_client):
    n = {"file": 0}

    def handler(req):
        if req.url.path == "/robots.txt":
            return robots_ok()
        n["file"] += 1
        if n["file"] < 3:
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, content=b"ok")

    c = make_client(handler)
    data, rec = c.get_bytes("https://h.example/f")
    assert data == b"ok" and rec.attempts == 3


def test_too_large_by_content_length(make_client):
    def handler(req):
        if req.url.path == "/robots.txt":
            return robots_ok()
        return httpx.Response(200, content=b"x" * 100)

    c = make_client(handler, large_download_bytes=50)
    with pytest.raises(FetchError) as ei, c.stream("https://h.example/big"):
        pass
    assert ei.value.kind == "too_large"
    # explicit approval lifts the guard
    with c.stream("https://h.example/big", allow_large=True) as dl:
        assert dl.drain().n_bytes == 100


def test_too_large_mid_stream_without_content_length(make_client):
    def gen():
        for _ in range(10):
            yield b"x" * 20

    def handler(req):
        if req.url.path == "/robots.txt":
            return robots_ok()
        return httpx.Response(200, content=gen())

    c = make_client(handler, large_download_bytes=50)
    with pytest.raises(FetchError) as ei, c.stream("https://h.example/big") as dl:
        dl.drain()
    assert ei.value.kind == "too_large"


def test_redirect_followed_and_robots_checked_on_new_host(make_client):
    def handler(req):
        host, path = req.url.host, req.url.path
        if path == "/robots.txt":
            if host == "cdn.example":
                return robots_ok("User-agent: *\nDisallow: /blocked/\n")
            return robots_ok()
        if host == "h.example" and path == "/a":
            return httpx.Response(302, headers={"location": "https://cdn.example/ok/file.csv"})
        if host == "h.example" and path == "/b":
            return httpx.Response(301, headers={"location": "https://cdn.example/blocked/file.csv"})
        return httpx.Response(200, content=b"data")

    c = make_client(handler)
    data, rec = c.get_bytes("https://h.example/a")
    assert data == b"data"
    assert rec.final_url == "https://cdn.example/ok/file.csv"
    assert rec.redirects == ("https://h.example/a",)
    with pytest.raises(FetchError) as ei:
        c.get_bytes("https://h.example/b")
    assert ei.value.kind == "robots_disallowed"


def test_redirect_loop(make_client):
    def handler(req):
        if req.url.path == "/robots.txt":
            return robots_ok()
        return httpx.Response(302, headers={"location": "/loop"})

    c = make_client(handler)
    with pytest.raises(FetchError) as ei:
        c.get_bytes("https://h.example/loop")
    assert ei.value.kind == "too_many_redirects"


def test_invalid_url():
    c = PoliteClient(UA, transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    with pytest.raises(FetchError) as ei:
        c.get_bytes("ftp://h.example/x")
    assert ei.value.kind == "invalid_url"
    c.close()
