#!/usr/bin/env python3
"""agenda api — calendar extras (birthdays + one-offs) for the dashboard.

why this exists (Dec 12, 2026): the dashboard's agenda standing
schedule is computed at request time, but calendar extras — birthdays,
one-off meetings like the Dec 15 Arza volunteer meeting — only ever
came from the morning snapshot, because vercel serverless has no
google credential and the muse connector token store is muse-managed
(not extractable, and shouldn't be). this service is the server-side
home for a dedicated google oauth refresh token: it lives on the ec2
box in a mode-600 env/token file, never in git or chat, and the
dashboard fetches extras from here server-side with a bearer token
that likewise never reaches a browser.

scope discipline: title + date/time only. no locations, descriptions,
attendees, or event ids leave this service — the same fields the
snapshot already put on the public /view, nothing wider. recurring
timed events are excluded (the dashboard computes the standing
schedule itself; IOP/counselor/alumni/Bouldin would otherwise
double). all-day events and non-recurring timed events are extras.

endpoints (mounted under /agenda on api.casuconsulto.click):
  GET /agenda/health        liveness + provisioning state, no data
  GET /agenda/extras.json   bearer AGENDA_READ_TOKEN; next-8-days
                            extras, or honest {live:false, stale:true,
                            extras:[]} until google oauth is provisioned
  GET /agenda/oauth/callback  one-shot consent landing: only works
                            while no refresh token is stored and a
                            fresh state file from provision.py exists

env: AGENDA_PORT (8012), AGENDA_READ_TOKEN, GOOGLE_CLIENT_ID,
GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN (optional; the token file
AGENDA_TOKEN_FILE, default ./data/google-refresh-token, is where the
oauth callback stores it and takes precedence).
"""

import hmac
import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

BASE = "/agenda"
CENTRAL = ZoneInfo("America/Chicago")
WINDOW_DAYS = 8  # extras: today + next 7
EVENTS_WINDOW_DAYS = 21  # events: today + next 20 (calendar canonical)
CACHE_TTL_S = 15 * 60
STATE_MAX_AGE_S = 30 * 60
REDIRECT_URI = "https://api.casuconsulto.click/agenda/oauth/callback"
SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
BIRTHDAY = re.compile(r"birthday", re.I)

_cache = {"at": 0.0, "extras": None, "events": None, "fetched_at": None}


def _data_dir():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def token_file():
    return os.environ.get("AGENDA_TOKEN_FILE",
                          os.path.join(_data_dir(), "google-refresh-token"))


def state_file():
    return os.environ.get("AGENDA_STATE_FILE",
                          os.path.join(_data_dir(), "oauth-state"))


def refresh_token():
    """Stored refresh token: token file (oauth callback) wins over env."""
    try:
        with open(token_file()) as f:
            tok = f.read().strip()
        if tok:
            return tok
    except OSError:
        pass
    return os.environ.get("GOOGLE_REFRESH_TOKEN", "").strip()


def client_configured():
    return bool(os.environ.get("GOOGLE_CLIENT_ID", "").strip()
                and os.environ.get("GOOGLE_CLIENT_SECRET", "").strip())


def provisioned():
    return client_configured() and bool(refresh_token())


# ---- shaping (pure; tests pin this) ---------------------------------------

def shape_events(calendars_events, now=None, days=EVENTS_WINDOW_DAYS):
    """Google events -> all events in window, recurring instances kept.

    Dec 13, 2026 (oz): calendar is canonical for events — standing
    schedule seeded as recurring events, dashboard renders from this.
    Emits only {date, time, endTime, title, location, kind, recurring}
    — no descriptions, attendees, or event ids. Location is included
    (bus-plan + /view title/time/location discipline).
    """
    now = now or datetime.now(CENTRAL)
    today = now.astimezone(CENTRAL).date()
    last = today + timedelta(days=days - 1)
    seen = set()
    out = []
    for items in calendars_events:
        for ev in items or []:
            if not isinstance(ev, dict) or ev.get("status") == "cancelled":
                continue
            title = (ev.get("summary") or "").strip()
            if not title:
                continue
            start = ev.get("start") or {}
            end = ev.get("end") or {}
            recurring = bool(ev.get("recurringEventId"))
            if start.get("date"):  # all-day
                try:
                    day = datetime.strptime(start["date"], "%Y-%m-%d").date()
                except ValueError:
                    continue
                when, end_when = "All day", ""
                kind = "birthday" if BIRTHDAY.search(title) else "allday"
            elif start.get("dateTime"):
                try:
                    dt = datetime.fromisoformat(
                        start["dateTime"].replace("Z", "+00:00"))
                except ValueError:
                    continue
                dt = dt.astimezone(CENTRAL)
                day, when = dt.date(), dt.strftime("%H:%M")
                end_when = ""
                if end.get("dateTime"):
                    try:
                        end_when = datetime.fromisoformat(
                            end["dateTime"].replace("Z", "+00:00")
                        ).astimezone(CENTRAL).strftime("%H:%M")
                    except ValueError:
                        pass
                kind = "birthday" if BIRTHDAY.search(title) else (
                    "recurring" if recurring else "oneoff")
            else:
                continue
            if not (today <= day <= last):
                continue
            key = (day.isoformat(), when, title.lower())
            if key in seen:
                continue
            seen.add(key)
            out.append({"date": day.isoformat(), "time": when,
                        "endTime": end_when, "title": title,
                        "location": (ev.get("location") or "").strip()[:200],
                        "kind": kind, "recurring": recurring})
    out.sort(key=lambda e: (e["date"], e["time"] != "All day", e["time"],
                            e["title"].lower()))
    return out[:200]


def shape_extras(calendars_events, now=None):
    """Back-compat extras: all-day + non-recurring timed, 8-day window,
    title/time only (location/endTime/recurring stripped)."""
    now = now or datetime.now(CENTRAL)
    today = now.astimezone(CENTRAL).date()
    last = today + timedelta(days=WINDOW_DAYS - 1)
    out = []
    for e in shape_events(calendars_events, now, days=WINDOW_DAYS):
        if e["kind"] == "recurring":
            continue
        if not (today.isoformat() <= e["date"] <= last.isoformat()):
            continue
        out.append({"date": e["date"], "time": e["time"],
                    "title": e["title"],
                    "detail": "Birthday" if e["kind"] == "birthday" else "",
                    "kind": e["kind"]})
    return out[:50]


# ---- google fetch ----------------------------------------------------------

def _http_json(url, data=None, headers=None, timeout=10):
    req = urllib.request.Request(
        url, data=data, headers=headers or {},
        method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def exchange_code(code):
    """Authorization code -> token response (refresh_token inside)."""
    body = urllib.parse.urlencode({
        "code": code,
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
        "redirect_uri": REDIRECT_URI,
        "grant_type": "authorization_code",
    }).encode()
    return _http_json("https://oauth2.googleapis.com/token", data=body,
                      headers={"Content-Type":
                               "application/x-www-form-urlencoded"})


def fetch_google_events(now=None):
    """Refresh -> calendarList -> events per calendar -> shaped events."""
    now = now or datetime.now(CENTRAL)
    body = urllib.parse.urlencode({
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
        "refresh_token": refresh_token(),
        "grant_type": "refresh_token",
    }).encode()
    tok = _http_json("https://oauth2.googleapis.com/token", data=body,
                     headers={"Content-Type":
                              "application/x-www-form-urlencoded"})
    auth = {"Authorization": f"Bearer {tok['access_token']}"}
    cals = _http_json(
        "https://www.googleapis.com/calendar/v3/users/me/calendarList"
        "?maxResults=50", headers=auth)
    start = datetime(now.year, now.month, now.day, tzinfo=CENTRAL)
    params_base = {
        "timeMin": start.astimezone(timezone.utc).isoformat(),
        "timeMax": (start + timedelta(days=EVENTS_WINDOW_DAYS))
                   .astimezone(timezone.utc).isoformat(),
        "singleEvents": "true", "orderBy": "startTime", "maxResults": "100",
    }
    per_calendar = []
    for cal in cals.get("items", []):
        cid = cal.get("id")
        if not cid or cal.get("selected") is False:
            continue
        q = urllib.parse.urlencode(params_base)
        url = ("https://www.googleapis.com/calendar/v3/calendars/"
               f"{urllib.parse.quote(cid, safe='')}/events?{q}")
        try:
            per_calendar.append(_http_json(url, headers=auth).get("items", []))
        except Exception:
            continue  # one unreadable calendar must not sink the rest
    return shape_events(per_calendar, now)


def _extras_from_events(events, now):
    today = now.astimezone(CENTRAL).date()
    last = (today + timedelta(days=WINDOW_DAYS - 1)).isoformat()
    return [{"date": e["date"], "time": e["time"], "title": e["title"],
             "detail": "Birthday" if e["kind"] == "birthday" else "",
             "kind": e["kind"]}
            for e in events
            if e["kind"] != "recurring" and e["date"] <= last][:50]


def events_payload(now=None, fetch=None):
    """The /events.json body. Honest stale/empty until provisioned."""
    now = now or datetime.now(CENTRAL)
    fetched_at = datetime.now(timezone.utc).isoformat()
    base = {"windowDays": EVENTS_WINDOW_DAYS}
    if not provisioned():
        return {"live": False, "stale": True,
                "reason": "google oauth not provisioned",
                "fetchedAt": fetched_at, **base, "events": []}
    if _cache["events"] is not None and time.time() - _cache["at"] < CACHE_TTL_S:
        return {"live": True, "stale": False,
                "fetchedAt": _cache["fetched_at"], **base,
                "events": _cache["events"]}
    try:
        events = (fetch or fetch_google_events)(now)
    except Exception as e:  # class only in reason; never upstream body
        if _cache["events"] is not None:
            return {"live": False, "stale": True,
                    "reason": f"google fetch failed ({type(e).__name__}); "
                              "serving last good",
                    "fetchedAt": _cache["fetched_at"], **base,
                    "events": _cache["events"]}
        return {"live": False, "stale": True,
                "reason": f"google fetch failed ({type(e).__name__})",
                "fetchedAt": fetched_at, **base, "events": []}
    _cache.update(at=time.time(), events=events,
                  extras=_extras_from_events(events, now),
                  fetched_at=fetched_at)
    return {"live": True, "stale": False, "fetchedAt": fetched_at,
            **base, "events": events}


def extras_payload(now=None, fetch=None):
    """The /extras.json body (back-compat subset of events)."""
    now = now or datetime.now(CENTRAL)
    if fetch is not None:  # tests inject an extras-shaped fetch
        fetched_at = datetime.now(timezone.utc).isoformat()
        if not provisioned():
            return {"live": False, "stale": True,
                    "reason": "google oauth not provisioned",
                    "fetchedAt": fetched_at, "windowDays": WINDOW_DAYS,
                    "extras": []}
        try:
            extras = fetch(now)
        except Exception as e:
            if _cache["extras"] is not None:
                return {"live": False, "stale": True,
                        "reason": f"google fetch failed ({type(e).__name__}); "
                                  "serving last good",
                        "fetchedAt": _cache["fetched_at"],
                        "windowDays": WINDOW_DAYS,
                        "extras": _cache["extras"]}
            return {"live": False, "stale": True,
                    "reason": f"google fetch failed ({type(e).__name__})",
                    "fetchedAt": fetched_at, "windowDays": WINDOW_DAYS,
                    "extras": []}
        _cache.update(at=time.time(), extras=extras, fetched_at=fetched_at)
        return {"live": True, "stale": False, "fetchedAt": fetched_at,
                "windowDays": WINDOW_DAYS, "extras": extras}
    body = events_payload(now)
    extras = _extras_from_events(body["events"], now) if body["events"] \
        else (_cache["extras"] or [])
    return {"live": body["live"], "stale": body["stale"],
            **({"reason": body["reason"]} if "reason" in body else {}),
            "fetchedAt": body["fetchedAt"], "windowDays": WINDOW_DAYS,
            "extras": extras}


# ---- oauth callback (one-shot) ---------------------------------------------

def handle_callback(query, exchange=None):
    """Returns (status, message). Stores refresh token mode 600.

    Guards: client configured, no refresh token stored yet, state file
    from provision.py present, fresh, and matching. Any guard failing
    is a 410 — the endpoint is inert outside a provisioning window.
    """
    if not client_configured() or refresh_token():
        return 410, "oauth provisioning is not open"
    try:
        with open(state_file()) as f:
            expected = f.read().strip()
        age = time.time() - os.path.getmtime(state_file())
    except OSError:
        return 410, "oauth provisioning is not open"
    state = (query.get("state") or [""])[0]
    code = (query.get("code") or [""])[0]
    if age > STATE_MAX_AGE_S or not expected or not hmac.compare_digest(
            state, expected) or not code:
        return 410, "oauth state invalid or expired; rerun provision.py"
    try:
        resp = (exchange or exchange_code)(code)
    except Exception as e:
        return 502, f"token exchange failed ({type(e).__name__})"
    tok = (resp or {}).get("refresh_token", "")
    if not tok:
        return 502, "google returned no refresh token (consent prompt?)"
    os.makedirs(os.path.dirname(token_file()), exist_ok=True)
    fd = os.open(token_file(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    os.chmod(token_file(), 0o600)
    try:
        os.unlink(state_file())
    except OSError:
        pass
    _cache.update(at=0.0, extras=None, events=None, fetched_at=None)
    return 200, "agenda oauth provisioned. you can close this tab."


# ---- http ------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # no query strings in logs (codes!)
        path = urllib.parse.urlparse(self.path).path
        print(f"{self.command} {path}", flush=True)

    def _send(self, status, body, ctype="application/json"):
        raw = body if isinstance(body, bytes) else (
            json.dumps(body).encode() if ctype == "application/json"
            else body.encode())
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def _authorized(self):
        token = os.environ.get("AGENDA_READ_TOKEN", "")
        auth = self.headers.get("Authorization", "")
        supplied = auth[7:] if auth.startswith("Bearer ") else ""
        return bool(token) and hmac.compare_digest(supplied, token)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == f"{BASE}/health":
            return self._send(200, {
                "ok": True, "service": "agenda",
                "oauthClientConfigured": client_configured(),
                "googleProvisioned": provisioned()})
        if path == f"{BASE}/events.json":
            if not self._authorized():
                return self._send(401, {"ok": False, "error": "unauthorized"})
            return self._send(200, {"ok": True, **events_payload()})
        if path == f"{BASE}/extras.json":
            if not self._authorized():
                return self._send(401, {"ok": False, "error": "unauthorized"})
            return self._send(200, {"ok": True, **extras_payload()})
        if path == f"{BASE}/oauth/callback":
            status, msg = handle_callback(urllib.parse.parse_qs(parsed.query))
            return self._send(status, f"<p>{msg}</p>",
                              "text/html; charset=utf-8")
        if path == f"{BASE}/.deploy-token":
            # driver-minted proof-of-deployment nonce (public by design)
            token_path = os.environ.get(
                "DEPLOY_TOKEN_FILE",
                os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             ".deploy-token"))
            try:
                with open(token_path, "rb") as f:
                    return self._send(200, f.read(), "text/plain")
            except OSError:
                return self._send(404, {"ok": False, "error": "no token"})
        if path == BASE:
            return self._send(200, {
                "service": "agenda",
                "endpoints": ["GET /agenda/health",
                              "GET /agenda/events.json (bearer)",
                              "GET /agenda/extras.json (bearer)"],
                "googleProvisioned": provisioned()})
        return self._send(404, {"ok": False, "error": "not found"})

    do_HEAD = do_GET


def main():
    port = int(os.environ.get("AGENDA_PORT", "8012"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"agenda api on 127.0.0.1:{port} "
          f"(provisioned={provisioned()})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
