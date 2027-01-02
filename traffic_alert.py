"""An email the moment the site gets heavy traffic.

Counts page loads, searches and eBird lookups over the last few minutes, in
memory only: totals, nothing about who made them. Passing a limit sends one
email, then no more for a while. It includes drafts to the owners of the
outside services the site leans on, to send or not. They are never sent from
here.

Uses the same DIGEST_TO and RESEND_API_KEY as the daily digest. Nothing is sent
if the server itself is down.

    python traffic_alert.py          # print an example alert
    python traffic_alert.py --send   # email it, to check that email works
"""

import argparse
import logging
import os
import threading
import time
from collections import Counter
from html import escape
from typing import Literal, NamedTuple
from urllib.parse import quote

from starlette.types import ASGIApp, Receive, Scope, Send

from search_log import EMAIL_HTML, Digest, send_email

logger = logging.getLogger(__name__)

WINDOW_MINUTES = 10
# Any one of these is heavy traffic. First guesses, to adjust to what the daily
# digest shows is normal.
MAX_PAGE_LOADS = 200  # in the window
MAX_SEARCHES = 60  # in the window
MAX_SEARCHES_AT_ONCE = 10

QUIET_SECONDS = 6 * 60 * 60  # after an alert
RETRY_SECONDS = 5 * 60  # after one that couldn't be sent

Kind = Literal["page loads", "searches", "eBird lookups"]


class Traffic(NamedTuple):
    """What happened in the last WINDOW_MINUTES."""

    page_loads: int
    searches: int
    ebird_lookups: int
    searches_at_once: int  # right now

    def is_heavy(self) -> bool:
        return (self.page_loads >= MAX_PAGE_LOADS or self.searches >= MAX_SEARCHES
                or self.searches_at_once >= MAX_SEARCHES_AT_ONCE)


class Draft(NamedTuple):
    service: str
    to: str | None  # None where the service only has a contact form
    form: str | None
    subject: str
    body: str


def _kind(method: str, path: str) -> Kind | None:
    if method == "GET" and path in ("/", "/index.html"):
        return "page loads"
    if method == "POST" and path == "/api/optimize":
        return "searches"
    if method == "GET" and path.startswith("/api/hotspots/") and path.endswith("/recent-species"):
        return "eBird lookups"
    return None


def owner_drafts(traffic: Traffic) -> list[Draft]:
    """Emails to the outside services that take requests and can be reached.

    Nominatim and OpenStreetMap's map tiles are used too, but their operators
    publish no address, only a policy.
    """
    minutes = f"the last {WINDOW_MINUTES} minutes"
    intro = ("Hi,\n\nI run Fledgling (https://fledgli.ng), a free tool that helps birders find "
             "hotspots and plan trips. It's getting much more traffic than usual right now, ")
    close = "\n\nThanks for providing it,\nNick\nhttps://fledgli.ng"
    return [
        Draft("eBird API (Cornell Lab of Ornithology)", None,
              "https://www.birds.cornell.edu/home/contact-us/",
              "Higher than usual eBird API use from fledgli.ng",
              f"{intro}so you may see more eBird API requests from my key.\n\nThe site asks for "
              "the last 30 days of sightings at each hotspot in a visitor's results. It made about "
              f"{traffic.ebird_lookups:,} of those requests in {minutes}.\n\nIf this is a problem, "
              "please tell me before suspending the key if you can, and I'll reduce or turn off "
              "these requests. I'd also like to know if there's a rate you'd like me to stay "
              f"under.{close}"),
        Draft("Trip routes, OSRM (FOSSGIS)", "fossgis-routing-server@openstreetmap.de", None,
              "Higher than usual routing requests from fledgli.ng",
              f"{intro}so you may see more requests to router.project-osrm.org with fledgli.ng as "
              "the referrer.\n\nVisitors' browsers ask for a driving route when they plan a trip. "
              f"The site had about {traffic.page_loads:,} page loads in {minutes}, and only some "
              "of those lead to a route.\n\nI know the server isn't meant for heavy use. If this "
              f"is a problem, please tell me and I'll turn the route line off.{close}"),
        Draft("Dark map background (CARTO)", "support-basemaps@carto.com", None,
              "Higher than usual basemap use from fledgli.ng",
              f"{intro}so you may see more tile requests on my basemap key.\n\nThe dark theme uses "
              f"your raster basemap. The site had about {traffic.page_loads:,} page loads in "
              f"{minutes}, in both themes.\n\nCould you tell me what happens if the key passes the "
              f"free monthly limit, and whether I'm close to it?{close}"),
    ]


def _reasons(traffic: Traffic) -> str:
    return (f"In the last {WINDOW_MINUTES} minutes: {traffic.page_loads:,} page loads, "
            f"{traffic.searches:,} searches and {traffic.ebird_lookups:,} eBird lookups. "
            f"{traffic.searches_at_once} searches are running right now.")


ADVICE = (
    "Real visitors: a server plan with more memory helps most. Keep the disk size when changing "
    "it, so you can go back.",
    "One person or a bot: turn on Under Attack mode in Cloudflare.",
)


def build_alert(traffic: Traffic) -> Digest:
    title = "Heavy traffic on Fledgling"
    quiet = f"You won't get another alert for {QUIET_SECONDS // 3600} hours."
    drafts_note = ("Drafts to the services this may affect. Nothing has been sent to them. Check "
                   "the numbers before sending, since they're from when this alert was made.")
    text = [_reasons(traffic), quiet, "", *(f"- {line}" for line in ADVICE), "", drafts_note]
    html = ["<ul>", *(f"<li>{escape(line)}" for line in ADVICE), "</ul>",
            f"<p>{escape(drafts_note)}</p>"]
    for d in owner_drafts(traffic):
        text += ["", f"--- {d.service}", f"To: {d.to or d.form}", f"Subject: {d.subject}", "",
                 d.body]
        if d.to:
            url = f"mailto:{d.to}?subject={quote(d.subject)}&body={quote(d.body)}"
            link = f'<a href="{escape(url)}">Open as an email to {escape(d.to)}</a>'
        else:
            link = f'<a href="{escape(d.form or "")}">Paste into their contact form</a>'
        body = escape(d.body).replace("\n", "<br>")
        html.append(f"<table><tr><th>{escape(d.service)}</tr><tr><td>{link}</tr>"
                    f"<tr><td><b>{escape(d.subject)}</b><br><br>{body}</tr></table><br>")
    summary = f"{escape(_reasons(traffic))} {quiet}"
    return Digest(title, "\n".join(text) + "\n",
                  EMAIL_HTML.format(title=title, summary=summary, table="\n".join(html)))


class TrafficMonitor:
    """ASGI middleware that counts requests and sends the alert.

    It counts before a request gets a worker thread, so it still works when
    slow searches hold all of them. It only runs in the event loop, apart from
    the thread that sends the email.
    """

    def __init__(self, app: ASGIApp):
        self.app = app
        self._minutes: dict[int, Counter[Kind]] = {}
        self._searches_at_once = 0
        self._quiet_until = 0.0

    def traffic(self) -> Traffic:
        total: Counter[Kind] = Counter()
        for counts in self._minutes.values():
            total += counts
        return Traffic(total["page loads"], total["searches"], total["eBird lookups"],
                       self._searches_at_once)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = _kind(scope["method"], scope["path"]) if scope["type"] == "http" else None
        if kind is None:
            await self.app(scope, receive, send)
            return
        searching = kind == "searches"
        self._searches_at_once += searching
        try:
            self._count(kind)
            await self.app(scope, receive, send)
        finally:
            self._searches_at_once -= searching

    def _count(self, kind: Kind) -> None:
        """Never raises: a visit matters more than its count."""
        try:
            now = time.monotonic()
            minute = int(now // 60)
            self._minutes = {m: c for m, c in self._minutes.items()
                             if m > minute - WINDOW_MINUTES}
            self._minutes.setdefault(minute, Counter())[kind] += 1
            to, api_key = os.environ.get("DIGEST_TO"), os.environ.get("RESEND_API_KEY")
            if not (to and api_key) or now < self._quiet_until:
                return
            traffic = self.traffic()
            if traffic.is_heavy():
                self._quiet_until = now + QUIET_SECONDS
                threading.Thread(target=self._send, args=(to, api_key, traffic), daemon=True,
                                 name="traffic-alert").start()
        except Exception:
            logger.exception("Couldn't check for heavy traffic")

    def _send(self, to: str, api_key: str, traffic: Traffic) -> None:
        try:
            send_email(to, api_key, build_alert(traffic))
        except Exception:
            logger.exception("Couldn't send the heavy traffic alert; trying again in 5 minutes")
            self._quiet_until = time.monotonic() + RETRY_SECONDS


def main() -> None:
    parser = argparse.ArgumentParser(description="Print an example heavy traffic alert.")
    parser.add_argument("--send", action="store_true", help="email it to DIGEST_TO")
    args = parser.parse_args()
    alert = build_alert(Traffic(page_loads=240, searches=75, ebird_lookups=750,
                                searches_at_once=4))
    alert = alert._replace(subject=f"{alert.subject} (example)")
    print(f"{alert.subject}\n\n{alert.text}")
    if args.send:
        to, api_key = os.environ.get("DIGEST_TO"), os.environ.get("RESEND_API_KEY")
        if not (to and api_key):
            parser.error("DIGEST_TO and RESEND_API_KEY must both be set")
        send_email(to, api_key, alert)
        print("Sent.")


if __name__ == "__main__":
    main()
