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
    monkeypatch.setattr(search_log, "send_email", lambda to, key, subject, text, once_key=None:
                        emails.append({"to": to, "subject": subject, "text": text}))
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


def test_digest_text():
    subject, text = search_log.build_digest(date(2027, 1, 2), [
        entry(), entry({"offset": 10}),
        entry({"state_counties": None, "states": ["Maine\n  (x)"], "target_species": ["Blue Jay"]},
              area="state", looking_for="chosen species", seconds=4.25, results=0),
        entry(status=500, seconds=61.0, results=None),
    ])
    assert subject == "Fledgling: 3 searches on Sat, Jan 2"
    assert "Load more: 1\nFound nothing: 1\nFailed: 1, error 500 (1)\n" in text
    assert "Time: 0.5 s typical, 4.2 s slowest" in text
    assert "Area: county (2), state (1)" in text
    assert "Trip month: May (3)" in text
    assert "Found nothing:\n- 4.2 s, Maine (x), chosen species, 2027-05-01 to" in text
    assert "Top places:\n- Addison, Vermont (2)\n- Maine (x) (1)\n" in text
    assert "Top chosen species:\n- Blue Jay (1)\n" in text


def test_digest_shows_starting_points():
    driving = entry({"state_counties": None, "center_lat": 44.5, "center_lon": -73.2},
                    area="60 min drive")
    _, text = search_log.build_digest(date(2027, 1, 2), [driving])
    assert "Top starting points (rounded to about 10 km):\n- 44.5, -73.2 (1)\n" in text
    assert "- 0.5 s, 60 min drive from 44.5, -73.2, life list, 2027-05-01" in text


def test_digest_for_a_quiet_day():
    assert search_log.build_digest(date(2027, 1, 2), []) == (
        "Fledgling: 0 searches on Sat, Jan 2", "Nobody searched.\n")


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
    search_log.send_email("someone@example.com", "re_key", "Hi", "Text", once_key="day")
    [request] = requests
    assert request.get_method() == "POST"
    assert json.loads(request.data)["to"] == ["someone@example.com"]
    assert dict(request.header_items()) | {"Authorization": "Bearer re_key",
                                           "Idempotency-key": "day",
                                           "User-agent": "fledgling"} == dict(
                                               request.header_items())


def test_major_region_search():
    request = api.OptimizeRequest(start_date=date(2027, 5, 1), end_date=date(2027, 5, 7),
                                  major_region="L48")
    assert api._area_type(request) == "major region"
    _, text = search_log.build_digest(
        date(2027, 1, 2), [entry({"state_counties": None, "major_region": "L48"})])
    assert "Top places:\n- L48 (1)\n" in text
