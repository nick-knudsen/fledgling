"""A small log of searches, and a daily email that sums it up.

An entry holds every search setting, including places and chosen species, and
how the search went. A driving search's starting point, and both ends of a
route, are rounded to about 10 km, since they can be someone's home. The entry
leaves out who ran it: no IP address, and no life list, only its length. Its
time is only the hour, so it can't be matched to a line in the web server's
log.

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
from collections.abc import Callable
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from hotspot_optimizer import DEFAULT_CONFIDENCE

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
                        if getattr(req, "major_region", None):  # only its code is in params
                            entry["region_name"] = response["geographic_filter"]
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


def _is_load_more(e: dict[str, Any]) -> bool:
    return e["params"].get("offset", 0) > 0


def _clean(name: str) -> str:
    """Names come from the request, so keep a made-up one from filling the email."""
    return " ".join(name.split())[:60]


def _first_few(names: list[str], separator: str = ", ") -> str:
    more = f" +{len(names) - 3} more" if len(names) > 3 else ""
    return separator.join(_clean(name) for name in names[:3]) + more


def _start(e: dict[str, Any]) -> str | None:
    """A driving search's starting point, which is already rounded in the log."""
    p = e["params"]
    return f"{p['center_lat']}, {p['center_lon']}" if "center_lat" in p else None


def _route(e: dict[str, Any]) -> tuple[str, str] | None:
    """The ends of a search along a route, already rounded too."""
    p = e["params"]
    if "origin_lat" not in p:
        return None
    return (f"{p['origin_lat']}, {p['origin_lon']}",
            f"{p['destination_lat']}, {p['destination_lon']}")


def _where(e: dict[str, Any]) -> str:
    p = e["params"]
    if ends := _route(e):
        return f"Route from {ends[0]} to {ends[1]}, {e['area']}"
    if start := _start(e):
        return f"{e['area']} from {start}"
    if p.get("state_counties"):
        return _first_few([f"{c['county']}, {c['state']}" for c in p["state_counties"]], "; ")
    if names := p.get("states") or p.get("countries"):
        return _first_few(names)
    return _clean(p.get("country") or e.get("region_name") or p.get("major_region")
                  or "Everywhere")


def _looking_for(e: dict[str, Any]) -> str:
    if species := e["params"].get("target_species"):
        return _first_few(species)
    if size := e["life_list_size"]:
        return f"Life list ({size} species)"
    return "All species"


def _trip_dates(e: dict[str, Any]) -> str:
    """Without the year: the site sends the same one (2024) for every search."""
    start, end = (date.fromisoformat(e["params"][key]) for key in ("start_date", "end_date"))
    first, last = f"{start:%b} {start.day}", f"{end:%b} {end.day}"
    return first if first == last else f"{first} to {last}"


def _changed_settings(e: dict[str, Any]) -> str:
    """The settings that aren't the site's defaults."""
    p = e["params"]
    changed = []
    if p["confidence"] != DEFAULT_CONFIDENCE:
        changed.append(f"{p['confidence']}% confidence")
    if years := p.get("recent_years"):
        changed.append(f"last {years} years")
    if p["exclude_synthetic"]:
        changed.append("no unofficial hotspots")
    if removed := p.get("exclude_locality_ids"):
        changed.append(f"{len(removed)} removed")
    return ", ".join(changed)


def _outcome(e: dict[str, Any]) -> str:
    if e["status"] != 200:
        return f"Error {e['status']}"
    return str(e["results"] or "None")


def _hour(e: dict[str, Any]) -> str:
    hour = int(e["hour"][-2:])
    return f"{hour % 12 or 12} {'AM' if hour < 12 else 'PM'}"


def _text_row(e: dict[str, Any]) -> str:
    settings = _changed_settings(e)
    return " | ".join([
        _hour(e), _where(e) + (f" ({settings})" if settings else ""), _looking_for(e),
        _trip_dates(e), _outcome(e), f"{e['seconds']:.1f} s"])


def _html_row(e: dict[str, Any]) -> str:
    where = escape(_where(e))
    if ends := _route(e):
        origin, destination = (quote(end.replace(" ", "")) for end in ends)
        where = f'<a href="https://www.google.com/maps/dir/{origin}/{destination}">{where}</a>'
    elif start := _start(e):
        query = quote(start.replace(" ", ""))
        where = f'<a href="https://www.google.com/maps?q={query}">{where}</a>'
    if settings := _changed_settings(e):
        where += f"<small>{escape(settings)}</small>"
    css = "" if e["status"] == 200 and e["results"] else " class=bad"
    return (f"<tr><td class=n>{_hour(e)}<td>{where}<td>{escape(_looking_for(e))}"
            f"<td>{_trip_dates(e)}<td class=n><b{css}>{_outcome(e)}</b>"
            f"<small>{e['seconds']:.1f} s</small></tr>\n")


# Gmail cuts off an email over about 100 KB, and a row takes up to about 700 bytes.
MAX_ROWS = 120

_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<style>
body {{ margin: 0; padding: 16px; background: #f8f8f8; color: #1a1a1a;
  font: 14px/1.4 -apple-system, "Segoe UI", Roboto, Arial, sans-serif; }}
h1 {{ margin: 0 0 4px; font-size: 20px; }}
p {{ margin: 0 0 14px; color: #666; }}
a {{ color: #1a73e8; text-decoration: none; }}
table {{ width: 100%; max-width: 860px; border-collapse: collapse; background: #fff;
  border: 1px solid #e0e0e0; }}
th {{ padding: 8px 10px; background: #2e7d32; color: #fff; font-size: 12px; text-align: left; }}
td {{ padding: 8px 10px; border-top: 1px solid #e8e8e8; vertical-align: top; }}
small {{ display: block; color: #666; font-size: 12px; }}
.n {{ white-space: nowrap; }}
.bad {{ color: #c62828; }}
@media (max-width: 500px) {{
  body {{ padding: 8px; font-size: 12px; }}
  th, td {{ padding: 6px 5px; }}
  small {{ font-size: 11px; }}
}}
</style></head><body>
<h1>{title}</h1>
<p>{summary}</p>
{table}</body></html>
"""


class Digest(NamedTuple):
    subject: str
    text: str  # for mail apps that don't show HTML, and for printing
    html: str


def build_digest(day: date, entries: list[dict[str, Any]]) -> Digest:
    """The digest email: a summary line, then a row per search. Presses of Load
    more repeat a search, so they're only counted."""
    searches = [e for e in entries if not _is_load_more(e)]
    title = (f"{len(searches)} search{'' if len(searches) == 1 else 'es'} "
             f"on {day:%a, %b} {day.day}")
    summary = []
    if empty := sum(e["status"] == 200 and not e["results"] for e in searches):
        summary.append(f"{empty} found nothing")
    if failed := sum(e["status"] != 200 for e in entries):
        summary.append(f"{failed} failed")
    if more := len(entries) - len(searches):
        summary.append(f"Load more pressed {more} time{'' if more == 1 else 's'}")
    if seconds := [e["seconds"] for e in entries if e["status"] == 200]:
        summary.append(f"typically {statistics.median(seconds):.1f} s")
    summary_line = ", ".join(summary) or "Nobody searched."

    shown = searches[:MAX_ROWS]
    left_out = len(searches) - len(shown)
    note = f"{left_out} more in the log on the server." if left_out else ""
    text = "\n".join([summary_line, "", *map(_text_row, shown), note]).rstrip() + "\n"
    table = ""
    if shown:
        table = ("<table><tr><th>Time<th>Where<th>Looking for<th>Trip dates<th>Results</tr>\n"
                 + "".join(map(_html_row, shown)) + "</table>\n")
    if note:
        table += f"<p>{note}</p>\n"
    html = _HTML.format(title=title, summary=summary_line, table=table)
    return Digest(f"Fledgling: {title}", text, html)


def send_email(to: str, api_key: str, digest: Digest, once_key: str | None = None) -> None:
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
    body = {"from": DIGEST_FROM, "to": [to], **digest._asdict()}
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
        digest = build_digest(day, read_day(folder, day))
        send_email(to, api_key, digest, once_key=f"fledgling-digest-{day}")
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
    digest = build_digest(today, read_day(folder, today))
    print(f"{digest.subject}\n\n{digest.text}")
    if args.send:
        to, api_key = os.environ.get("DIGEST_TO"), os.environ.get("RESEND_API_KEY")
        if not (to and api_key):
            parser.error("DIGEST_TO and RESEND_API_KEY must both be set")
        send_email(to, api_key, digest._replace(subject=f"{digest.subject} (so far)"))
        print("Sent.")


if __name__ == "__main__":
    main()
