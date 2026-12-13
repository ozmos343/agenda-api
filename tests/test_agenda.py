"""agenda-api contract tests: shaping, auth, honest-empty, oauth guards."""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app

CENTRAL = ZoneInfo("America/Chicago")
SAT = datetime(2026, 12, 12, 12, 0, tzinfo=CENTRAL)


class ShapeTest(unittest.TestCase):
    def test_birthday_oneoff_recurring_cancelled(self):
        events = [[
            {"summary": "Arza volunteer meeting", "status": "confirmed",
             "start": {"dateTime": "2026-12-15T13:30:00-06:00"},
             "location": "secret place", "description": "nope",
             "attendees": [{"email": "x@y.z"}]},
            {"summary": "IOP", "recurringEventId": "abc",
             "start": {"dateTime": "2026-12-14T18:00:00-06:00"}},
            {"summary": "Someone's birthday", "start": {"date": "2026-12-13"}},
            {"summary": "Cancelled thing", "status": "cancelled",
             "start": {"date": "2026-12-13"}},
            {"summary": "Too far", "start": {"date": "2026-12-25"}},
            {"summary": "Hanukkah", "start": {"date": "2026-12-14"}},
        ], [  # duplicate birthday on a second calendar
            {"summary": "Someone's birthday", "start": {"date": "2026-12-13"}},
        ]]
        out = app.shape_extras(events, SAT)
        self.assertEqual([e["title"] for e in out],
                         ["Someone's birthday", "Hanukkah",
                          "Arza volunteer meeting"])
        arza = out[-1]
        self.assertEqual((arza["date"], arza["time"], arza["kind"], arza["detail"]),
                         ("2026-12-15", "13:30", "oneoff", ""))
        self.assertEqual(out[0]["detail"], "Birthday")
        for e in out:  # title/time only — nothing wider leaves the service
            self.assertEqual(set(e), {"date", "time", "title", "detail", "kind"})


class PayloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["AGENDA_TOKEN_FILE"] = os.path.join(self.tmp.name, "tok")
        os.environ["AGENDA_STATE_FILE"] = os.path.join(self.tmp.name, "state")
        for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
                  "GOOGLE_REFRESH_TOKEN"):
            os.environ.pop(k, None)
        app._cache.update(at=0.0, extras=None, fetched_at=None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_unprovisioned_is_honest_empty(self):
        p = app.extras_payload(SAT)
        self.assertFalse(p["live"])
        self.assertTrue(p["stale"])
        self.assertEqual(p["extras"], [])
        self.assertIn("not provisioned", p["reason"])

    def test_provisioned_fetch_and_stale_on_error(self):
        os.environ.update(GOOGLE_CLIENT_ID="cid", GOOGLE_CLIENT_SECRET="cs",
                          GOOGLE_REFRESH_TOKEN="rt")
        good = lambda now: [{"date": "2026-12-15", "time": "13:30",
                             "title": "Arza", "detail": "", "kind": "oneoff"}]
        p = app.extras_payload(SAT, fetch=good)
        self.assertTrue(p["live"])
        self.assertEqual(p["extras"][0]["title"], "Arza")
        app._cache["at"] = 0.0  # expire cache; next fetch fails
        def boom(now):
            raise RuntimeError("down")
        p2 = app.extras_payload(SAT, fetch=boom)
        self.assertFalse(p2["live"])
        self.assertTrue(p2["stale"])
        self.assertEqual(p2["extras"][0]["title"], "Arza")  # last good


class CallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["AGENDA_TOKEN_FILE"] = os.path.join(self.tmp.name, "tok")
        os.environ["AGENDA_STATE_FILE"] = os.path.join(self.tmp.name, "state")
        os.environ.update(GOOGLE_CLIENT_ID="cid", GOOGLE_CLIENT_SECRET="cs")
        os.environ.pop("GOOGLE_REFRESH_TOKEN", None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_closed_without_state(self):
        status, _ = app.handle_callback({"code": ["x"], "state": ["y"]},
                                        exchange=lambda c: {"refresh_token": "r"})
        self.assertEqual(status, 410)

    def test_state_mismatch_and_success(self):
        with open(os.environ["AGENDA_STATE_FILE"], "w") as f:
            f.write("s3cret-state\n")
        status, _ = app.handle_callback({"code": ["x"], "state": ["wrong"]},
                                        exchange=lambda c: {"refresh_token": "r"})
        self.assertEqual(status, 410)
        status, _ = app.handle_callback(
            {"code": ["x"], "state": ["s3cret-state"]},
            exchange=lambda c: {"refresh_token": "rt-value"})
        self.assertEqual(status, 200)
        mode = os.stat(os.environ["AGENDA_TOKEN_FILE"]).st_mode & 0o777
        self.assertEqual(mode, 0o600)
        self.assertEqual(app.refresh_token(), "rt-value")
        # window closed now that a token exists
        status, _ = app.handle_callback({"code": ["x"], "state": ["s3cret-state"]},
                                        exchange=lambda c: {"refresh_token": "r2"})
        self.assertEqual(status, 410)


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["AGENDA_TOKEN_FILE"] = os.path.join(cls.tmp.name, "tok")
        os.environ["AGENDA_READ_TOKEN"] = "test-read-token"
        for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
                  "GOOGLE_REFRESH_TOKEN"):
            os.environ.pop(k, None)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.tmp.cleanup()

    def get(self, path, token=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_auth(self):
        self.assertEqual(self.get("/agenda/extras.json")[0], 401)
        self.assertEqual(self.get("/agenda/extras.json", "wrong")[0], 401)
        status, body = self.get("/agenda/extras.json", "test-read-token")
        self.assertEqual(status, 200)
        self.assertFalse(body["live"])  # unprovisioned: honest, not fake-live
        self.assertEqual(body["extras"], [])
        status, body = self.get("/agenda/health")
        self.assertEqual(status, 200)
        self.assertFalse(body["googleProvisioned"])


if __name__ == "__main__":
    unittest.main()


class EventsTest(unittest.TestCase):
    def test_recurring_location_end_kept_private_fields_dropped(self):
        events = [[
            {"summary": "IOP", "recurringEventId": "abc",
             "start": {"dateTime": "2026-12-14T18:00:00-06:00"},
             "end": {"dateTime": "2026-12-14T21:00:00-06:00"},
             "location": "Recovery Unplugged, 5419 S Congress Ave",
             "description": "nope", "attendees": [{"email": "x@y.z"}],
             "id": "evt1"},
            {"summary": "Bridge Clinic", "status": "confirmed",
             "start": {"dateTime": "2026-12-28T11:00:00-06:00"},
             "end": {"dateTime": "2026-12-28T12:00:00-06:00"}},
            {"summary": "Too far", "start": {"date": "2027-01-20"}},
        ]]
        out = app.shape_events(events, SAT)
        self.assertEqual([e["title"] for e in out], ["IOP", "Bridge Clinic"])
        iop = out[0]
        self.assertEqual((iop["time"], iop["endTime"], iop["kind"],
                          iop["recurring"]),
                         ("18:00", "21:00", "recurring", True))
        self.assertIn("5419 S Congress", iop["location"])
        for e in out:
            self.assertEqual(set(e), {"date", "time", "endTime", "title",
                                      "location", "kind", "recurring"})

    def test_events_payload_honest_unprovisioned(self):
        import tempfile as tf
        with tf.TemporaryDirectory() as tmp:
            os.environ["AGENDA_TOKEN_FILE"] = os.path.join(tmp, "tok")
            for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
                      "GOOGLE_REFRESH_TOKEN"):
                os.environ.pop(k, None)
            app._cache.update(at=0.0, extras=None, events=None,
                              fetched_at=None)
            body = app.events_payload(SAT)
            self.assertEqual((body["live"], body["stale"], body["events"]),
                             (False, True, []))
