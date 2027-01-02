import asyncio
import threading
from html import unescape
from urllib.parse import unquote

import pytest

import api
import traffic_alert
from traffic_alert import Traffic, TrafficMonitor, build_alert

PAGE = ("GET", "/")
SEARCH = ("POST", "/api/optimize")
LOOKUP = ("GET", "/api/hotspots/5/recent-species")


@pytest.fixture(autouse=True)
def email_setup(monkeypatch):
    monkeypatch.setenv("DIGEST_TO", "someone@example.com")
    monkeypatch.setenv("RESEND_API_KEY", "key")


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(traffic_alert.time, "monotonic", lambda: now[0])
    return now


@pytest.fixture
def sent(monkeypatch):
    emails: list = []
    monkeypatch.setattr(traffic_alert, "send_email",
                        lambda to, key, digest: emails.append((to, digest)))
    return emails


async def _receive():
    return {}


async def _send(message):
    return None


async def _nothing(scope, receive, send):
    return None


def visit(monitor, request, times=1):
    method, path = request

    async def run():
        for _ in range(times):
            await monitor({"type": "http", "method": method, "path": path}, _receive, _send)

    asyncio.run(run())
    for thread in threading.enumerate():
        if thread.name == "traffic-alert":
            thread.join()


@pytest.mark.parametrize(("request_", "limit"), [
    (PAGE, traffic_alert.MAX_PAGE_LOADS), (SEARCH, traffic_alert.MAX_SEARCHES)])
def test_one_alert_at_the_limit_then_quiet(clock, sent, request_, limit):
    monitor = TrafficMonitor(_nothing)
    visit(monitor, request_, limit - 1)
    assert sent == []
    visit(monitor, request_)
    assert [to for to, _ in sent] == ["someone@example.com"]
    visit(monitor, request_, limit * 2)
    assert len(sent) == 1
    clock[0] += traffic_alert.QUIET_SECONDS + 1
    visit(monitor, request_, limit)
    assert len(sent) == 2


def test_the_same_visits_spread_out_are_not_heavy(clock, sent):
    monitor = TrafficMonitor(_nothing)
    for _ in range(traffic_alert.MAX_SEARCHES * 3):
        visit(monitor, SEARCH)
        clock[0] += 60
    assert sent == []
    assert monitor.traffic().searches == traffic_alert.WINDOW_MINUTES


def test_many_searches_at_once(clock, sent):
    release = asyncio.Event()

    async def slow(scope, receive, send):
        await release.wait()

    monitor = TrafficMonitor(slow)

    async def run():
        scope = {"type": "http", "method": "POST", "path": "/api/optimize"}
        tasks = [asyncio.create_task(monitor(scope, _receive, _send))
                 for _ in range(traffic_alert.MAX_SEARCHES_AT_ONCE)]
        await asyncio.sleep(0)
        assert monitor.traffic().searches_at_once == len(tasks)
        release.set()
        await asyncio.gather(*tasks)

    asyncio.run(run())
    visit(monitor, LOOKUP)
    assert len(sent) == 1
    assert monitor.traffic() == Traffic(0, traffic_alert.MAX_SEARCHES_AT_ONCE, 1, 0)


def test_a_failed_search_stops_counting_as_running(clock, sent):
    async def fail(scope, receive, send):
        raise RuntimeError("boom")

    monitor = TrafficMonitor(fail)
    with pytest.raises(RuntimeError, match="boom"):
        visit(monitor, SEARCH)
    assert monitor.traffic().searches_at_once == 0


def test_an_unsent_alert_is_tried_again(clock, sent, monkeypatch):
    monitor = TrafficMonitor(_nothing)
    with monkeypatch.context() as m:
        def refuse(*args):
            raise OSError("no network")

        m.setattr(traffic_alert, "send_email", refuse)
        visit(monitor, PAGE, traffic_alert.MAX_PAGE_LOADS)
    visit(monitor, PAGE)
    assert sent == []
    clock[0] += traffic_alert.RETRY_SECONDS + 1
    visit(monitor, PAGE)
    assert len(sent) == 1


def test_nothing_is_sent_without_the_email_setup(clock, sent, monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY")
    visit(TrafficMonitor(_nothing), PAGE, traffic_alert.MAX_PAGE_LOADS * 2)
    assert sent == []


def test_alert_has_the_numbers_and_ready_drafts():
    alert = build_alert(Traffic(1240, 75, 750, 4))
    assert "1,240 page loads, 75 searches and 750 eBird lookups" in alert.text
    for address in ("fossgis-routing-server@openstreetmap.de", "support-basemaps@carto.com"):
        assert f"To: {address}" in alert.text
        link = next(part for part in alert.html.split('"') if part.startswith(f"mailto:{address}"))
        assert "fledgli.ng" in unquote(unescape(link))
        assert "\nNick\n" in unquote(unescape(link))
    assert "about 750 of those requests" in alert.text
    assert len(alert.html) < 100_000  # Gmail cuts off longer ones


def test_the_app_counts_real_requests(sent):
    from fastapi.testclient import TestClient

    client = TestClient(api.app)
    assert client.get("/").status_code == 200
    layer = client.app.middleware_stack  # type: ignore[attr-defined]
    while not isinstance(layer, TrafficMonitor):
        layer = layer.app
    assert layer.traffic().page_loads >= 1
