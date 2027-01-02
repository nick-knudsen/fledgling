import json
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

import api
import search_log


@pytest.fixture
def folder(monkeypatch, tmp_path):
    path = tmp_path / "log"
    monkeypatch.setenv("SEARCH_LOG_DIR", str(path))
    return path


@pytest.fixture
def client(monkeypatch, sample_db_path):
    monkeypatch.setattr(api, "DB_PATH", sample_db_path)
    monkeypatch.setattr(api, "_db", None)
    monkeypatch.setattr(api, "fetch_recent_species", lambda locality_id: set())
    return TestClient(api.app)


@pytest.fixture
def clock(monkeypatch):
    def set_time(*args: int) -> None:
        now = datetime(*args).replace(tzinfo=search_log.TIME_ZONE)  # type: ignore[arg-type]
        monkeypatch.setattr(search_log, "_now", lambda: now)

    set_time(2027, 1, 2, 9, 41, 30)
    return set_time


@pytest.fixture
def sent(monkeypatch):
    emails: list[dict] = []
    monkeypatch.setattr(search_log, "send_email", lambda to, key, digest, once_key=None:
                        emails.append({"to": to, "subject": digest.subject}))
    return emails


SEARCH = {"start_date": "2023-04-10", "end_date": "2023-04-12"}


def entries(folder):
    return [json.loads(line) for path in sorted(folder.glob("*.jsonl"))
            for line in path.read_text().splitlines()]


def entry(params=None, **changes):
    return {"hour": "2027-01-02T09", "area": "county", "looking_for": "life list",
            "life_list_size": 400, "status": 200, "seconds": 0.5, "results": 10, "candidates": 80,
            "params": {"start_date": "2027-05-01", "end_date": "2027-05-07", "k": 10, "offset": 0,
                       "state_counties": [{"state": "Vermont", "county": "Addison"}],
                       "confidence": 90, "exclude_synthetic": False, **(params or {})},
            **changes}


def test_search_is_logged_with_every_setting_but_the_life_list(client, folder, clock):
    settings = {**SEARCH, "k": 2, "offset": 1, "confidence": 75, "exclude_synthetic": True,
                "state_counties": [{"state": "VT", "county": "County1"}],
                "exclude_locality_ids": [987654], "include_recent": False}
    resp = client.post("/api/optimize", json={**settings, "life_list": ["Blue Jay"]})
    assert resp.status_code == 200
    [logged] = entries(folder)
    assert logged.pop("seconds") >= 0
    assert logged == {
        "hour": "2027-01-02T09", "area": "county", "looking_for": "life list",
        "life_list_size": 1, "params": settings, "status": 200, "results": 1, "candidates": 2,
    }


def test_starting_point_is_rounded_in_the_log(client, folder, monkeypatch):
    monkeypatch.setattr(api, "drive_time_filter_hotspots",
                        lambda *args: {1: api.DriveInfo(5, None, False)})
    chosen = {"center_lat": 44.4759, "center_lon": -73.2121, "max_driving_minutes": 60,
              "target_species": ["Blue Jay"]}
    assert client.post("/api/optimize", json={**SEARCH, **chosen}).status_code == 200
    [logged] = entries(folder)
    assert logged["area"] == "60 min drive"
    rounded = {**chosen, "center_lat": 44.5, "center_lon": -73.2}
    assert logged["params"].items() >= rounded.items()
    text = "".join(p.read_text() for p in folder.glob("*"))
    assert "44.47" not in text and "73.21" not in text


def test_failed_search_is_logged_with_its_status(client, folder, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(api, "optimize_hotspots", fail)
    assert client.post("/api/optimize", json=SEARCH).status_code == 500
    [logged] = entries(folder)
    assert logged["status"] == 500
    assert "results" not in logged


def test_search_works_when_logging_fails(client, monkeypatch, tmp_path):
    blocked = tmp_path / "a-file"
    blocked.write_text("")
    monkeypatch.setenv("SEARCH_LOG_DIR", str(blocked / "log"))
    assert client.post("/api/optimize", json=SEARCH).status_code == 200


def test_nothing_is_logged_without_a_folder(client, monkeypatch, tmp_path):
    monkeypatch.delenv("SEARCH_LOG_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.iterdir())
    assert client.post("/api/optimize", json=SEARCH).status_code == 200
    assert set(tmp_path.iterdir()) == before


def test_old_days_are_deleted(folder, clock):
    folder.mkdir()
    for name in ("searches-2026-10-04.jsonl", "searches-2026-10-05.jsonl"):
        (folder / name).write_text("{}\n")
    search_log.write({})
    assert sorted(p.name for p in folder.iterdir()) == [
        "searches-2026-10-05.jsonl", "searches-2027-01-02.jsonl"]


def test_a_day_stops_at_the_size_limit(folder, clock, monkeypatch):
    monkeypatch.setattr(search_log, "MAX_FILE_BYTES", 100)
    for _ in range(50):
        search_log.write({"area": "county"})
    assert 0 < len(entries(folder)) < 10


def test_digest_has_a_row_per_search():
    digest = search_log.build_digest(date(2027, 1, 2), [
        entry(), entry({"offset": 10}),
        entry({"state_counties": None, "states": ["Maine", "Ohio", "Utah", "Iowa", "Texas"],
               "target_species": ["Blue Jay"], "confidence": 75, "recent_years": 5,
               "end_date": "2027-05-01"},
              hour="2027-01-02T00", seconds=4.25, results=0),
        entry(status=500, seconds=61.0, results=None, hour="2027-01-02T15"),
    ])
    assert digest.subject == "Fledgling: 3 searches on Sat, Jan 2"
    assert digest.text.splitlines() == [
        "1 found nothing, 1 failed, Load more pressed 1 time, typically 0.5 s",
        "",
        "9 AM | Addison, Vermont | Life list (400 species) | May 1 to May 7 | 10 | 0.5 s",
        "12 AM | Maine, Ohio, Utah +2 more (75% confidence, last 5 years) | Blue Jay | May 1"
        " | None | 4.2 s",
        "3 PM | Addison, Vermont | Life list (400 species) | May 1 to May 7 | Error 500"
        " | 61.0 s",
    ]
    assert digest.html.count("<tr><td") == 3
    assert "Maine, Ohio, Utah +2 more<small>75% confidence, last 5 years</small>" in digest.html


def test_digest_links_starting_points_to_a_map():
    driving = entry({"state_counties": None, "center_lat": 44.5, "center_lon": -73.2},
                    area="60 min drive")
    html = search_log.build_digest(date(2027, 1, 2), [driving]).html
    assert ('<a href="https://www.google.com/maps?q=44.5%2C-73.2">'
            "60 min drive from 44.5, -73.2</a>") in html


def test_digest_escapes_names_from_requests():
    made_up = entry({"state_counties": None, "states": ["<img src=x>"],
                     "target_species": ["<script>\n" + "x" * 500]})
    html = search_log.build_digest(date(2027, 1, 2), [made_up]).html
    assert "<img" not in html and "<script" not in html
    assert "&lt;img src=x&gt;" in html
    assert "x" * 60 not in html


def test_digest_stays_under_gmails_size_limit():
    digest = search_log.build_digest(date(2027, 1, 2), [entry()] * 500)
    assert digest.subject.startswith("Fledgling: 500 searches")
    assert "380 more in the log on the server." in digest.html
    assert digest.text.endswith("380 more in the log on the server.\n")
    assert len(digest.html) < 100_000


def test_digest_for_a_quiet_day():
    digest = search_log.build_digest(date(2027, 1, 2), [])
    assert (digest.subject, digest.text) == (
        "Fledgling: 0 searches on Sat, Jan 2", "Nobody searched.\n")
    assert "<table>" not in digest.html


def test_digest_is_sent_once_after_the_hour(folder, clock, sent):
    def check():
        search_log.send_due_digests(folder, "someone@example.com", "key")

    check()  # first start: nothing finished yet
    search_log.write(entry())
    clock(2027, 1, 3, 6, 59)
    check()
    assert sent == []
    clock(2027, 1, 3, 7, 1)
    check()
    check()
    assert [e["subject"] for e in sent] == ["Fledgling: 1 search on Sat, Jan 2"]


def test_missed_digests_are_sent_later_up_to_a_week(folder, clock, sent, monkeypatch):
    def check():
        search_log.send_due_digests(folder, "someone@example.com", "key")

    check()
    clock(2027, 1, 4, 8)
    with monkeypatch.context() as m:
        def refuse(*args, **kwargs):
            raise OSError("no network")

        m.setattr(search_log, "send_email", refuse)
        with pytest.raises(OSError, match="no network"):
            check()
    check()
    assert [e["subject"][-6:] for e in sent] == [" Jan 2", " Jan 3"]
    sent.clear()
    clock(2027, 2, 1, 8)
    check()
    assert len(sent) == search_log.DIGEST_MAX_DAYS_LATE
    assert sent[-1]["subject"].endswith("Jan 31")


def test_email_request(monkeypatch):
    requests = []

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    def fake_urlopen(request, timeout):
        requests.append(request)
        return Answer()

    monkeypatch.setattr(search_log, "urlopen", fake_urlopen)
    search_log.send_email(
        "someone@example.com", "re_key", search_log.Digest("Hi", "Text", "<p>Text"), once_key="day")
    [request] = requests
    assert request.get_method() == "POST"
    assert json.loads(request.data) == {
        "from": search_log.DIGEST_FROM, "to": ["someone@example.com"],
        "subject": "Hi", "text": "Text", "html": "<p>Text"}
    assert dict(request.header_items()) | {"Authorization": "Bearer re_key",
                                           "Idempotency-key": "day",
                                           "User-agent": "fledgling"} == dict(
                                               request.header_items())


def test_major_region_search(client, folder, monkeypatch):
    monkeypatch.setattr(api, "find_major_region", lambda con, code: {
        "code": code, "name": "Lower 48", "members": ["US"]})
    monkeypatch.setattr("hotspot_optimizer.major_region_filter", lambda members: ("true", []))
    resp = client.post("/api/optimize", json={**SEARCH, "major_region": "L48"})
    assert resp.status_code == 200
    [logged] = entries(folder)
    assert (logged["area"], logged["region_name"]) == ("major region", "Lower 48")
    assert " | Lower 48 | " in search_log.build_digest(date(2027, 1, 2), [logged]).text


ROUTE = {**SEARCH, "origin_lat": 44.4759, "origin_lon": -73.2121, "destination_lat": 40.7128,
         "destination_lon": -74.006, "extra_minutes": 90}


def test_route_search_is_logged_with_rounded_ends(client, folder, monkeypatch):
    drive = api.RouteCandidate(1000.0, 2600.0), api.DriveInfo(17, None, False)
    monkeypatch.setattr(api, "route_detour_hotspots",
                        lambda o, d, m: api.RouteDetours(3600.0, {1: drive, 2: drive}))
    resp = client.post("/api/route-plan", json={**ROUTE, "life_list": ["Cedar Waxwing"],
                                                "include_recent": False})
    assert resp.status_code == 200
    [logged] = entries(folder)
    assert logged["params"].items() >= {
        "origin_lat": 44.5, "origin_lon": -73.2, "destination_lat": 40.7,
        "destination_lon": -74.0, "extra_minutes": 90}.items()
    assert logged["results"] == len(resp.json()["stops"]) > 0
    assert logged["life_list_size"] == 1
    text = "".join(path.read_text() for path in folder.glob("*"))
    for private in ("44.4759", "73.2121", "40.7128", "74.006", "Cedar Waxwing"):
        assert private not in text
    digest = search_log.build_digest(date(2027, 1, 2), [logged])
    assert "Route from 44.5, -73.2 to 40.7, -74.0, 90 min extra" in digest.text


def test_failed_route_search_is_logged(client, folder, monkeypatch):
    monkeypatch.setattr(api, "route_detour_hotspots", lambda o, d, m: None)
    assert client.post("/api/route-plan", json=ROUTE).status_code == 422
    [logged] = entries(folder)
    assert (logged["status"], logged["params"]["origin_lat"]) == (422, 44.5)


def test_digest_links_a_route_to_directions():
    route = entry({"state_counties": None, "origin_lat": 44.5, "origin_lon": -73.2,
                   "destination_lat": 40.7, "destination_lon": -74.0}, area="90 min extra")
    html = search_log.build_digest(date(2027, 1, 2), [route]).html
    assert 'href="https://www.google.com/maps/dir/44.5%2C-73.2/40.7%2C-74.0"' in html
