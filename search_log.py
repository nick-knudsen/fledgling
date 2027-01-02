"""A small log of searches, and a daily email that sums it up.

An entry holds every search setting, including places and chosen species, and
how the search went. A driving search's starting point is rounded to about
10 km, since it can be someone's home. The entry leaves out who ran it: no IP
address, and no life list, only its length. Its time is only the hour, so it
can't be matched to a line in the web server's log.

Each day has its own file of JSON lines in SEARCH_LOG_DIR. Without that
variable nothing is logged. The email also needs DIGEST_TO and RESEND_API_KEY.

    python search_log.py          # print today's digest so far
    python search_log.py --send   # email it, to check that email works
"""

import argparse
import functools
import json
import logging
import os
import statistics
import threading
import time
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from fastapi import HTTPException

logger = logging.getLogger(__name__)

TIME_ZONE = ZoneInfo("America/New_York")  # for days and hours, in the log and the digest
KEEP_DAYS = 90
COORDINATE_DECIMALS = 1  # steps of 11 km north-south, and 8 km east-west in Vermont
# A typical entry is under 1 KB. This stops a flood of requests from filling the disk.
MAX_FILE_BYTES = 2_000_000

DIGEST_HOUR = 7
DIGEST_MAX_DAYS_LATE = 7  # older digests that couldn't be sent are skipped
# Resend's shared sender, which only delivers to the Resend account's own address.
DIGEST_FROM = "Fledgling <onboarding@resend.dev>"
CHECK_SECONDS = 5 * 60
RETRY_SECONDS = 60 * 60

_write_lock = threading.Lock()


def log_dir() -> Path | None:
    configured = os.environ.get("SEARCH_LOG_DIR")
    return Path(configured) if configured else None


def _now() -> datetime:
    return datetime.now(TIME_ZONE)


def _file_for(folder: Path, day: date) -> Path:
    return folder / f"searches-{day.isoformat()}.jsonl"


def _delete_old(folder: Path, today: date) -> None:
    oldest_kept = _file_for(folder, today - timedelta(days=KEEP_DAYS - 1)).name
    for path in folder.glob("searches-*.jsonl"):
        if path.name < oldest_kept:  # ISO dates sort by name
            path.unlink(missing_ok=True)


def write(entry: dict[str, Any]) -> None:
    """Add an entry to today's file. Never raises: a search matters more than its log."""
    folder = log_dir()
    if folder is None:
        return
    try:
        now = _now()
        path = _file_for(folder, now.date())
        line = json.dumps({"hour": now.strftime("%Y-%m-%dT%H"), **entry}) + "\n"
        if len(line) > MAX_FILE_BYTES:
            return
        with _write_lock:
            if not path.exists():
                folder.mkdir(parents=True, exist_ok=True)
                _delete_old(folder, now.date())
            elif path.stat().st_size + len(line) > MAX_FILE_BYTES:
                return
            with path.open("a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        logger.exception("Couldn't log a search")


def logged(results_key: str, area_type: Callable[[Any], str]):
    """Log each call of a search endpoint that takes one request model.

    ``results_key`` is the response field listing what was found. ``area_type``
    names the kind of area searched, such as "county".
    """

    def decorate(endpoint):
        @functools.wraps(endpoint)
        def wrapper(req):
            started = time.monotonic()
            status, response = 500, None
            try:
                response = endpoint(req)
                status = 200
                return response
            except HTTPException as e:
                status = e.status_code
                raise
            finally:
                seconds = time.monotonic() - started
                try:
                    entry = _describe(req, area_type(req))
                    entry |= {"status": status, "seconds": round(seconds, 2)}
                    if response is not None:
                        entry["results"] = len(response[results_key])
                        entry["candidates"] = response["num_candidate_hotspots"]
                except Exception:
                    logger.exception("Couldn't describe a search for the log")
                else:
                    write(entry)

        return wrapper

    return decorate


def _describe(req: Any, area: str) -> dict[str, Any]:
    """Every search setting, with coordinates rounded. Of the life list, only
    its length, since the site promises uploaded data isn't stored."""
    if req.target_species:
        looking_for = "chosen species"
    elif req.life_list:
        looking_for = "life list"
    else:
        looking_for = "all species"
    params = req.model_dump(mode="json", exclude={"life_list"}, exclude_none=True)
    for name in params:
        if name.endswith(("_lat", "_lon")):
            params[name] = round(params[name], COORDINATE_DECIMALS)
    return {
        "area": area,
        "looking_for": looking_for,
        "life_list_size": len(req.life_list),
        "params": params,
    }


def read_day(folder: Path, day: date) -> list[dict[str, Any]]:
    path = _file_for(folder, day)
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entries.append(json.loads(line))
        except ValueError:  # cut short by a crash or a full disk
            continue
    return entries


def _tally(values: list[str]) -> str:
    return ", ".join(f"{value} ({count})" for value, count in Counter(values).most_common())


def _month(e: dict[str, Any]) -> str:
    return f"{date.fromisoformat(e['params']['start_date']):%b}"


def _is_load_more(e: dict[str, Any]) -> bool:
    return e["params"].get("offset", 0) > 0


def _places(e: dict[str, Any]) -> list[str]:
    """The regions searched. Empty for a driving search or the whole world."""
    p = e["params"]
    if "center_lat" in p:
        return []
    if p.get("state_counties"):
        names = [f"{c['county']}, {c['state']}" for c in p["state_counties"]]
    else:
        one = p.get("country") or p.get("major_region")  # a major region's code, like "ABA"
        names = p.get("states") or p.get("countries") or ([one] if one else [])
    return [_clean(name) for name in names]


def _start(e: dict[str, Any]) -> str | None:
    """A driving search's starting point, which is already rounded in the log."""
    p = e["params"]
    return f"{p['center_lat']}, {p['center_lon']}" if "center_lat" in p else None


def _clean(name: str) -> str:
    """Names come from the request, so keep a made-up one from filling the email."""
    return " ".join(name.split())[:60]


def _top(names: list[str], limit: int = 10) -> list[str]:
    return [f"- {name} ({count})" for name, count in Counter(names).most_common(limit)]


def _one_line(e: dict[str, Any]) -> str:
    p, places = e["params"], _places(e)
    where = "; ".join(places[:3]) + (f" and {len(places) - 3} more" if len(places) > 3 else "")
    if start := _start(e):
        where = f"{e['area']} from {start}"
    return (f"{e['seconds']:.1f} s, {where or e['area']}, {e['looking_for']}, "
            f"{p['start_date']} to {p['end_date']}")


def build_digest(day: date, entries: list[dict[str, Any]]) -> tuple[str, str]:
    """The digest's subject and plain text."""
    searches = [e for e in entries if not _is_load_more(e)]
    count = f"{len(searches)} search{'' if len(searches) == 1 else 'es'}"
    subject = f"Fledgling: {count} on {day:%a, %b} {day.day}"
    if not entries:
        return subject, "Nobody searched.\n"

    failed = [e for e in entries if e["status"] != 200]
    worked = [e for e in entries if e["status"] == 200]
    empty = [e for e in worked if not e["results"] and not _is_load_more(e)]
    lines = [f"Searches: {len(searches)}"]
    if more := len(entries) - len(searches):
        lines.append(f"Load more: {more}")
    lines.append(f"Found nothing: {len(empty)}")
    lines.append(f"Failed: {len(failed)}" + (
        f", {_tally([f'error {e["status"]}' for e in failed])}" if failed else ""))
    if worked:
        seconds = [e["seconds"] for e in worked]
        lines.append(f"Time: {statistics.median(seconds):.1f} s typical, "
                     f"{max(seconds):.1f} s slowest")

    if searches:
        lines += [
            "",
            f"Area: {_tally([e['area'] for e in searches])}",
            f"Looking for: {_tally([e['looking_for'] for e in searches])}",
            f"Trip month: {_tally([_month(e) for e in searches])}",
            f"Confidence: {_tally([f'{e["params"]["confidence"]}%' for e in searches])}",
            "Years of data: " + _tally(
                [f"last {years}" if (years := e["params"].get("recent_years")) else "all"
                 for e in searches]),
            "Left out unofficial hotspots: "
            f"{sum(e['params']['exclude_synthetic'] for e in searches)}",
        ]
        if places := _top([name for e in searches for name in _places(e)]):
            lines += ["", "Top places:", *places]
        if starts := _top([start for e in searches if (start := _start(e))]):
            lines += ["", "Top starting points (rounded to about 10 km):", *starts]
        if species := _top([_clean(name) for e in searches
                            for name in e["params"].get("target_species", [])]):
            lines += ["", "Top chosen species:", *species]

    slowest = sorted(worked, key=lambda e: e["seconds"], reverse=True)[:5]
    for title, listed in (("Slowest", slowest), ("Found nothing", empty[:5]),
                          ("Failed", failed[:5])):
        if listed:
            lines += ["", f"{title}:", *(f"- {_one_line(e)}" for e in listed)]
    return subject, "\n".join(lines) + "\n"


def send_email(to: str, api_key: str, subject: str, text: str, once_key: str | None = None) -> None:
    """Send through Resend's web API, which works where mail ports are blocked.

    Resend sends only one email per ``once_key`` within a day, so a retry after
    a lost answer doesn't arrive twice.
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "fledgling",  # Resend refuses requests with urllib's default
    }
    if once_key:
        headers["Idempotency-Key"] = once_key
    body = {"from": DIGEST_FROM, "to": [to], "subject": subject, "text": text}
    request = Request("https://api.resend.com/emails", json.dumps(body).encode(), headers)
    with urlopen(request, timeout=30):
        pass


def send_due_digests(folder: Path, to: str, api_key: str) -> None:
    """Email a digest for each finished day that hasn't had one.

    The last day sent is kept in a file, so a restart neither repeats nor
    skips one. The first day logged is the first to get a digest.
    """
    now = _now()
    yesterday = now.date() - timedelta(days=1)
    marker = folder / "last-digest"
    if not marker.exists():
        folder.mkdir(parents=True, exist_ok=True)
        marker.write_text(yesterday.isoformat(), encoding="utf-8")
        return
    if now.hour < DIGEST_HOUR:
        return
    _delete_old(folder, now.date())
    last_sent = date.fromisoformat(marker.read_text(encoding="utf-8").strip())
    day = max(last_sent + timedelta(days=1),
              yesterday - timedelta(days=DIGEST_MAX_DAYS_LATE - 1))
    while day <= yesterday:
        subject, text = build_digest(day, read_day(folder, day))
        send_email(to, api_key, subject, text, once_key=f"fledgling-digest-{day}")
        marker.write_text(day.isoformat(), encoding="utf-8")
        day += timedelta(days=1)


def _digest_loop(folder: Path, to: str, api_key: str) -> None:
    while True:
        try:
            send_due_digests(folder, to, api_key)
            time.sleep(CHECK_SECONDS)
        except Exception:
            logger.exception("Couldn't send the search digest; trying again in an hour")
            time.sleep(RETRY_SECONDS)


def start_digests() -> None:
    """Send the daily digest from a background thread, if it's set up."""
    folder, to, api_key = log_dir(), os.environ.get("DIGEST_TO"), os.environ.get("RESEND_API_KEY")
    if folder and to and api_key:
        threading.Thread(target=_digest_loop, args=(folder, to, api_key), daemon=True,
                         name="search-digest").start()


def main() -> None:
    parser = argparse.ArgumentParser(description="Print today's search digest so far.")
    parser.add_argument("--send", action="store_true", help="email it to DIGEST_TO")
    args = parser.parse_args()
    folder = log_dir()
    if folder is None:
        parser.error("SEARCH_LOG_DIR is not set")
    today = _now().date()
    subject, text = build_digest(today, read_day(folder, today))
    print(f"{subject}\n\n{text}")
    if args.send:
        to, api_key = os.environ.get("DIGEST_TO"), os.environ.get("RESEND_API_KEY")
        if not (to and api_key):
            parser.error("DIGEST_TO and RESEND_API_KEY must both be set")
        send_email(to, api_key, f"{subject} (so far)", text)
        print("Sent.")


if __name__ == "__main__":
    main()
