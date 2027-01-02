"""Tests against a small stand-in for ORF. Run: python3 -m unittest"""
import http.client
import io
import json
import re
import subprocess
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import drs_downloader as drs

FRAME = b"\xff\xfb\xb0\x00" + bytes(622)        # 192 kbit/s, 44.1 kHz, 1152 samples


def audio(seconds):
    return b"ID3\3\0\0\0\0\0\x05hello" + FRAME * round(seconds * 44100 / 1152)


def show(number, start, seconds=60, **more):
    end = start + timedelta(seconds=seconds)
    return {"id": number, "href": f"http://127.0.0.1:{FakeOrf.port}/show/{number}", "programTitle": None,
            "title": f"Show {number}", "subtitle": None, "isOnDemand": True, "start": start.isoformat(),
            "scheduledStart": start.isoformat(), "end": end.isoformat(), **more}


class FakeOrf(BaseHTTPRequestHandler):
    port = 0
    shows = []
    short = {}          # show id -> how many times to send half of it
    slow = set()
    hits = {}
    others = {}         # day -> shows outside the main feed
    broken = set()
    deleted = set()

    def log_message(self, *args):
        pass

    def reply(self, data, kind):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        number = int((re.search(r"/(?:show|audio)/(\d+)", self.path) or [0, 0])[1])
        if self.path.startswith("/live"):
            return self.live()
        day = re.match(r"/feed/(\d{8})", self.path)
        if day:
            if int(day[1]) in self.broken:
                return self.send_error(500)
            if int(day[1]) in self.deleted:
                return self.send_error(410)
            self.reply(json.dumps({"payload": self.others.get(int(day[1]), [])}).encode(), "application/json")
        elif self.path.startswith("/feed"):
            self.reply(json.dumps({"payload": [{"day": 20261230, "broadcasts": self.shows}]}).encode(), "application/json")
        elif self.path.startswith("/show"):
            url = f"http://127.0.0.1:{self.port}/audio/{number}{{&offset}}{{&player}}"
            self.reply(json.dumps({"payload": {"streams": [{"duration": 60000, "urls": {"progressive": url}}]}}).encode(),
                       "application/json")
        elif self.path.startswith("/audio"):
            assert "{" not in self.path
            self.hits[number] = self.hits.get(number, 0) + 1
            if number == 404:
                return self.send_error(404)
            data = audio(60)
            if self.short.get(number, 0) > 0:
                self.short[number] -= 1
                data = data[:len(data) // 2]
            if number in self.slow:
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.end_headers()
                try:
                    for i in range(0, len(data), 20000):
                        self.wfile.write(data[i:i + 20000])
                        time.sleep(0.1)
                except OSError:
                    pass
                return
            self.reply(data, "audio/mpeg")

    drops = 0           # how many times the live stream breaks off after a moment
    on_air = True

    def live(self):
        """Runs in real time."""
        if not FakeOrf.on_air:
            return self.send_error(503)
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.end_headers()
        short, FakeOrf.drops = FakeOrf.drops > 0, max(0, FakeOrf.drops - 1)
        try:
            for i in range(10 if short else 2000):
                self.wfile.write(FRAME * 2)
                time.sleep(2 * 1152 / 44100)
        except OSError:
            pass


class Downloading(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.orf = ThreadingHTTPServer(("127.0.0.1", 0), FakeOrf)
        FakeOrf.port = cls.orf.server_port
        threading.Thread(target=cls.orf.serve_forever, daemon=True).start()
        drs.FEED = f"http://127.0.0.1:{FakeOrf.port}/feed"
        drs.LIVE = f"http://127.0.0.1:{FakeOrf.port}/live"
        drs.LEAD, drs.TAIL, drs.RECONNECT, drs.STALL, drs.SHORTEST = 1, 1, 0.2, 2, 0.5
        drs.DAY_FEED = drs.FEED + "/{day}"
        drs.ALLOWED_HOSTS, drs.REQUIRE_HTTPS, drs.RETRY_WAIT = ("127.0.0.1",), False, 0.1

    @classmethod
    def tearDownClass(cls):
        cls.orf.shutdown()
        cls.orf.server_close()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        noon = datetime(2026, 12, 30, 10, 5, tzinfo=timezone.utc)
        FakeOrf.short, FakeOrf.slow, FakeOrf.hits = {}, set(), {}
        FakeOrf.drops, FakeOrf.on_air = 0, True
        FakeOrf.others, FakeOrf.broken = {}, set()
        FakeOrf.deleted = set()
        FakeOrf.shows = [show(1, noon, programTitle="Radiogeschichten", title="Größe & Maß", subtitle="<p>Von A.<br/>Es liest B.</p>"),
                         show(2, noon + timedelta(hours=1), title="Nachrichten"),
                         show(3, noon + timedelta(hours=2), title="Nachrichten"),
                         show(4, noon + timedelta(hours=13), title="Nachtmusik"),
                         show(404, noon + timedelta(hours=3)),
                         show(6, datetime.now(timezone.utc) + timedelta(hours=1), title="Future")]
        self.app = drs.App(self.root)
        self.app.programme.load()

    def wait(self):
        for _ in range(200):
            states = {k: j["state"] for k, j in self.app.downloads.view().items()}
            if not set(states.values()) & {"waiting", "loading"}:
                return states
            time.sleep(0.05)
        self.fail("downloads did not finish")

    def files(self):
        return sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file() and p.suffix not in (".json", ".txt"))

    def test_names_dates_and_tag(self):
        self.app.download({"ids": [1, 2, 3, 4], "area": "years"})
        self.assertEqual(set(self.wait().values()), {"saved"})
        files = self.files()
        self.assertIn("2026/12/30-Radiogeschichten_ Groesse und Mass.mp3", files)
        self.assertIn("2026/12/31-Nachtmusik.mp3", files)          # after midnight in Vienna
        news = [f for f in files if "Nachrichten" in f]
        self.assertEqual(len(news), 2)                             # second one got its time
        self.assertTrue(any(re.search(r"30-1[23]05-Nachrichten", f) for f in news))
        path = self.root / "2026/12/30-Radiogeschichten_ Groesse und Mass.mp3"
        data = path.read_bytes()
        self.assertEqual(data.count(b"ID3"), 1)
        self.assertIn("Größe & Maß".encode("utf-16-le"), data)
        self.assertAlmostEqual(drs.mp3_seconds(path), 60, delta=0.1)
        self.assertEqual(path.stat().st_mtime, datetime(2026, 12, 30, 10, 5, tzinfo=timezone.utc).timestamp())

    def test_clone_and_no_second_download(self):
        self.assertEqual(self.app.download({"ids": [2, 6], "area": "clone"})["added"], 1)     # 6 is not over yet
        self.wait()
        self.assertEqual(self.files(), ["CLONE/2026/12/30-1205-Nachrichten.mp3"])
        self.assertEqual(self.app.download({"ids": [2], "area": "clone"})["added"], 0)
        again = drs.App(self.root)
        self.assertIn("clone:2", again.status()["saved"])

    def test_incomplete_is_retried_and_never_kept(self):
        FakeOrf.short = {2: 1, 3: 99}
        self.app.download({"ids": [2, 3, 404]})
        states = self.wait()
        self.assertEqual(states, {"years:2": "saved", "years:3": "failed", "years:404": "failed"})
        self.assertEqual(FakeOrf.hits, {2: 2, 3: 3, 404: 1})
        factor, attempts = self.app.status()["speed"]["years:2"]            # TEMPORARY speed factor
        self.assertEqual((factor > 1, attempts), (True, 2))
        self.assertIn("incomplete", self.app.downloads.view()["years:3"]["error"])
        self.assertEqual(len(self.files()), 1)

    def test_cancel_leaves_nothing_behind(self):
        FakeOrf.slow = {1, 2, 3}
        self.app.download({"ids": [1, 2, 3]})
        time.sleep(0.5)
        self.app.downloads.cancel()
        self.assertEqual(set(self.wait().values()), {"cancelled"})
        self.assertEqual(self.files(), [])
        FakeOrf.slow = set()
        self.assertEqual(self.app.download({"ids": [1]})["added"], 1)
        self.assertEqual(self.wait()["years:1"], "saved")

    def test_page_is_closed_to_other_sites(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        server.RequestHandlerClass = drs.handler_for(self.app, server.server_port)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def code(path, body=None, **headers):
            request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}", body, headers)
            try:
                with urllib.request.urlopen(request) as answer:
                    return answer.status
            except urllib.error.HTTPError as error:
                error.close()
                return error.code
        good = {"X-DRS-Token": self.app.token}
        self.assertEqual(code("/"), 200)
        self.assertEqual(code("/", Host="evil.example"), 403)
        self.assertEqual(code("/api/status"), 403)
        self.assertEqual(code("/api/status", **good), 200)
        self.assertEqual(code("/api/cancel", b"{}"), 403)
        self.assertEqual(code("/api/cancel", b"{}", **good), 200)


class Following(Downloading):
    """The feed is served as one day, 20261230; the clock is the real one."""
    test_names_dates_and_tag = test_clone_and_no_second_download = None
    test_incomplete_is_retried_and_never_kept = test_cancel_leaves_nothing_behind = None
    test_page_is_closed_to_other_sites = None

    def setUp(self):
        super().setUp()
        self.now = datetime.now(timezone.utc)
        self.f = self.app.follows
        FakeOrf.shows = []

    def at(self, number, hours, **more):
        """A 60-second show that ended `hours` ago (negative: still to come)."""
        return show(number, self.now - timedelta(hours=hours, seconds=60), state="C" if hours > 0 else "S",
                    programKey=f"k{number}", program="7", **more)

    def check(self):
        self.app.programme.loaded = 0
        self.app.programme.others, self.app.programme.tried = {}, {}
        self.f.check()
        return self.wait()

    def follow(self, kind, number):
        self.app.programme.load(True)
        self.app.programme.load_others(force=True)
        self.app.follow({"kind": kind, "id": str(number)})

    def past(self, hours=2):
        self.f.series[0]["since"] = (self.now - timedelta(hours=hours)).isoformat()

    def test_series(self):
        FakeOrf.shows = [self.at(1, 5, title="Moment"), self.at(2, 1, programTitle="Moment", title="Brot"),
                         self.at(3, 1, title="Momente"), self.at(4, 1, title="Moment - Kulinarium"),
                         self.at(5, -3, title="Moment"), self.at(6, 0.05, title="Moment"),
                         {**self.at(7, 1, title="Moment extra"), "program": "8"}]
        self.follow("series", 5)
        self.assertEqual(self.check(), {})                                  # nothing from before following
        self.past()
        self.assertEqual(self.check(), {"years:2": "saved", "years:4": "saved"})
        for path in self.root.rglob("*.mp3"):
            path.unlink()                                                   # deleted by hand: not fetched again
        again = drs.App(self.root)
        again.follows.check()
        self.assertEqual(again.downloads.view(), {})
        self.assertEqual([s["name"] for s in again.follows.series], ["Moment"])

    def test_tick_box(self):
        FakeOrf.shows = [self.at(1, -1, title="Moment"), self.at(2, -2, title="Moment")]
        self.app.programme.load(True)
        one, two = self.app.programme.shows["1"], self.app.programme.shows["2"]

        def ticked():
            return [self.f.mark(s)["auto"] for s in (one, two)]
        self.app.pick({"id": 1, "on": True})
        self.assertEqual((ticked(), len(self.f.episodes)), ([True, False], 1))
        self.app.pick({"id": 1, "on": False})
        self.assertEqual((ticked(), self.f.episodes, self.f.skipped), ([False, False], [], []))
        self.f.add("series", one)
        self.app.pick({"id": 2, "on": False})
        self.assertEqual((ticked(), self.f.view()["series"][0]["count"]), ([True, False], 1))
        self.assertEqual([s.id for s in self.f.wanted([one, two])], ["1"])
        self.app.pick({"id": 2, "on": True})
        self.assertEqual((ticked(), self.f.episodes, self.f.skipped), ([True, True], [], []))

    def test_slot_switched_off(self):
        FakeOrf.shows = [self.at(1, 1, title="Radiokolleg"), self.at(2, 1.5, title="Radiokolleg")]
        self.follow("series", 1)
        self.past()
        slot = drs.vienna(self.now - timedelta(hours=1.5, seconds=60)).strftime("%H:%M")
        self.f.set_slot("Radiokolleg", slot, False)
        self.assertEqual(self.check(), {"years:1": "saved"})
        self.f.set_slot("Radiokolleg", slot, True)
        self.assertEqual(set(self.check()), {"years:1", "years:2"})

    def test_episode_followed_through_changes(self):
        FakeOrf.others = {20270107: [self.at(1, -100, title="Diagonal"), self.at(9, -99, title="Diagonal")]}
        self.follow("episode", 1)
        self.assertEqual(self.check(), {})
        self.assertEqual(self.f.view()["episodes"][0]["note"], "")
        FakeOrf.others = {20270107: [{**self.at(20, 1, programTitle="Diagonal", title="Wien"), "programKey": "k1"}]}
        self.assertEqual(self.check(), {"years:20": "saved"})               # new number, aired, title filled in
        self.assertIn("Announced as", self.f.view()["episodes"][0]["note"])

    def test_vanished_episode_and_failed_day(self):
        FakeOrf.others = {20270107: [show(1, datetime(2027, 1, 7, 9, tzinfo=timezone.utc), title="Diagonal"),
                                     show(2, datetime(2027, 1, 7, 12, tzinfo=timezone.utc))]}
        self.follow("episode", 1)
        FakeOrf.broken = {20270107}
        self.check()
        self.assertFalse(self.f.view()["episodes"][0]["bad"])               # not loaded is not the same as gone
        self.assertIn("error 500", self.app.programme.problem)
        FakeOrf.broken = set()
        del FakeOrf.others[20270107][0]
        self.check()
        self.assertTrue(self.f.view()["episodes"][0]["bad"])
        self.assertEqual(self.app.programme.problem and "empty" in self.app.programme.problem, True)

    def test_live_only_is_shown(self):
        FakeOrf.shows = [self.at(1, 1, title="Hörspiel", isOnDemand=False), self.at(2, -5, title="Hörspiel", isOnDemand=False)]
        self.follow("series", 2)
        self.past()
        self.follow("episode", 2)
        self.assertEqual(self.check(), {})
        view = self.f.view()
        self.assertEqual([x["over"] for x in view["series"][0]["live"]], [True, False])
        self.assertTrue(view["episodes"][0]["live"])

    def test_cancelled_stays_cancelled_and_failed_waits(self):
        FakeOrf.shows = [self.at(1, 1, title="A"), self.at(404, 1, title="A")]
        FakeOrf.slow = {1}
        self.follow("series", 1)
        self.past()
        self.f.check()
        while self.app.downloads.view()["years:404"]["state"] != "failed":
            time.sleep(0.02)
        self.app.downloads.cancel()
        self.assertEqual(self.wait()["years:1"], "cancelled")
        self.check()
        self.assertEqual(self.check(), {"years:1": "cancelled", "years:404": "failed"})
        self.assertEqual(FakeOrf.hits, {1: 1, 404: 1})
        self.app.downloads.jobs["years:404"]["ended"] -= 3600
        self.check()
        self.assertEqual(FakeOrf.hits[404], 2)

    def test_far_days_only_bring_live_only_shows(self):
        far = datetime(2026, 12, 30) + timedelta(days=45)
        FakeOrf.others = {int((datetime(2026, 12, 30) + timedelta(days=n)).strftime("%Y%m%d")): [show(100 + n, self.now + timedelta(days=n))]
                          for n in range(1, 29)}
        FakeOrf.others[int(far.strftime("%Y%m%d"))] = [show(1, self.now + timedelta(days=45)),
                                                       show(2, self.now + timedelta(days=45), isOnDemand=False)]
        FakeOrf.shows = [self.at(3, -1)]
        self.app.programme.load(True)
        self.app.programme.load_others()
        self.assertEqual(self.app.programme.problem, "")                    # empty days that far ahead are normal
        listing = self.app.listing(False)
        self.assertEqual([(d["day"], [s["id"] for s in d["shows"]]) for d in listing["days"] if d["far"]], [("20270213", ["2"])])
        self.assertEqual((len(listing["days"]), listing["lastDay"]), (30, "20270213"))
        self.app.pick({"id": 2, "on": True})
        self.assertEqual(self.f.view()["episodes"][0]["live"], True)

    def test_deleted_and_expired(self):
        soon, over = ((self.now + timedelta(hours=h)).isoformat() for h in (1, -1))
        FakeOrf.others = {20261201: [show(1, self.now - timedelta(days=30), title="A", expiry=over),
                                    show(2, self.now - timedelta(days=29), title="A", expiry=soon)]}
        FakeOrf.others.update({int((datetime(2026, 12, 30) + timedelta(days=n)).strftime("%Y%m%d")): [show(100 + n, self.now + timedelta(days=n))]
                               for n in range(1, 29)})
        FakeOrf.deleted = {20261130}
        FakeOrf.shows = [self.at(3, -5, title="A")]
        self.follow("series", 3)
        self.assertEqual(self.app.programme.problem, "")                    # a deleted past day is no fault
        first = self.app.listing(False)["days"][0]
        self.assertEqual((first["day"], [s["id"] for s in first["shows"]]), ("20261201", ["2"]))
        self.past(24 * 40)
        self.assertEqual(self.check(), {"years:2": "saved"})

    def test_catches_up_on_older_days(self):
        old = self.now - timedelta(days=12)
        day = int((datetime(2026, 12, 30) - timedelta(days=12)).strftime("%Y%m%d"))
        FakeOrf.shows = [self.at(2, -5, title="A")]
        FakeOrf.others = {day: [show(1, old, title="A")]}
        self.follow("series", 2)
        self.f.series[0]["since"] = (datetime(2026, 12, 30, tzinfo=timezone.utc) - timedelta(days=20)).isoformat()
        self.assertEqual(self.check(), {"years:1": "saved"})


class Recording(Following):
    """Live-only shows of a few seconds, recorded from a stand-in stream in real time."""
    test_series = test_tick_box = test_slot_switched_off = test_episode_followed_through_changes = None
    test_vanished_episode_and_failed_day = test_live_only_is_shown = None
    test_cancelled_stays_cancelled_and_failed_waits = test_catches_up_on_older_days = test_deleted_and_expired = None
    test_far_days_only_bring_live_only_shows = None

    def live_show(self, begins, lasts, number=1):
        start = datetime.now(timezone.utc) + timedelta(seconds=begins)
        FakeOrf.shows = [show(number, start, lasts, title="Hörspiel", isOnDemand=False, state="S")]
        self.follow("episode", number)
        self.f.check()

    def record(self, app=None, seconds=12):
        app = app or self.app
        until = time.time() + seconds
        while time.time() < until:
            app.recorder.check()
            time.sleep(0.1)
            if "years:1" in app.library.saved:
                return app.library.saved["years:1"]
        return None

    def test_records(self):
        self.live_show(3, 3)
        self.app.recorder.check()
        self.assertEqual(self.app.downloads.view(), {})                     # too early
        saved = self.record()
        self.assertEqual((saved["recorded"], saved["missing_seconds"]), (True, 0))
        self.assertAlmostEqual(saved["file_seconds"], 5, delta=0.8)         # 1 before, 3, 1 after
        path = self.root / saved["file"]
        self.assertTrue(path.name.endswith("-Hoerspiel.mp3"))
        self.assertEqual(path.read_bytes().count(b"ID3"), 1)
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(self.f.open, {})

    def test_live_test_next_to_the_download(self):
        start = datetime.now(timezone.utc) + timedelta(seconds=2)
        FakeOrf.shows = [show(1, start, 3, title="Moment", state="S")]
        self.app.programme.load(True)
        self.app.follow({"kind": "test", "id": 1})
        self.assertEqual([len(self.f.tests), len(self.f.episodes)], [1, 1])
        old, drs.SETTLE = drs.SETTLE, 0
        self.addCleanup(setattr, drs, "SETTLE", old)
        until = time.time() + 14
        while time.time() < until and len(self.app.library.saved) < 2:
            self.app.recorder.check()
            if time.time() > start.timestamp() + 4:
                self.app.programme.loaded = 0
                FakeOrf.shows[0]["state"] = "C"
                self.f.check()
            time.sleep(0.1)
        self.wait()
        self.assertEqual(set(self.app.library.saved), {"live:1", "years:1"})
        self.assertEqual(sorted(f[11:] for f in self.files()), ["Moment (live).mp3", "Moment.mp3"])
        view = self.f.view()["tests"][0]
        self.assertAlmostEqual(view["live"], 5, delta=0.8)
        self.assertAlmostEqual(view["download"], 60, delta=0.1)

    def test_stream_breaks_off_and_is_reopened(self):
        FakeOrf.drops = 2
        self.live_show(1.5, 4)
        saved = self.record()
        self.assertLessEqual(saved["missing_seconds"], 1)
        self.assertGreater(saved["file_seconds"], 4)

    def test_late_start_is_reported(self):
        self.live_show(-4, 6)
        self.assertAlmostEqual(self.record()["missing_seconds"], 4, delta=1)

    def test_no_stream_fails_and_leaves_nothing(self):
        FakeOrf.on_air = False
        self.live_show(0, 3)
        self.record(seconds=5.5)
        self.assertIn("nothing could be recorded: ORF answered with error 503", self.app.downloads.view()["years:1"]["error"])
        self.assertEqual(self.files(), [])

    def test_restart_goes_on_and_old_one_is_finished(self):
        self.live_show(0.5, 5)
        self.record(seconds=2)
        self.app.downloads.stopping = True
        time.sleep(0.5)
        self.assertEqual(len(self.files()), 1)                              # the unfinished part stays
        again = drs.App(self.root)
        again.programme.load()
        saved = self.record(again)
        self.assertLessEqual(saved["missing_seconds"], 2)
        self.assertGreater(saved["file_seconds"], 4)

    def test_finished_after_the_show(self):
        self.live_show(0.5, 3)
        self.record(seconds=1.5)
        self.app.downloads.stopping = True
        time.sleep(4)
        again = drs.App(self.root)
        again.programme.load()
        saved = self.record(again)
        self.assertAlmostEqual(saved["missing_seconds"], 2, delta=1)
        self.assertEqual(len(self.files()), 1)

    def test_stopped_by_hand(self):
        self.live_show(0.5, 5)
        self.record(seconds=1)
        self.app.recorder.cancel("1")
        self.record(seconds=1)
        self.assertEqual(self.app.downloads.view()["years:1"]["state"], "cancelled")
        self.assertEqual(self.files(), [])
        self.assertEqual(self.f.skipped, ["1"])

    def test_the_test_button(self):
        self.app.recorder.run_test(1.5)
        self.assertEqual(self.app.recorder.test["state"], "ok")
        FakeOrf.on_air = False
        self.app.recorder.run_test(1)
        self.assertEqual(self.app.recorder.test["state"], "failed")

    def test_overlap(self):
        self.assertEqual(drs.overlap([[0, 5], [3, 8], [20, 30]], 2, 25), 11)


class NetworkAccess(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.app = drs.App(self.root)
        self.handler = drs.handler_for(self.app, 8020)

    def ask(self, address, host="127.0.0.1:8020", path="/", body=None, token=True, **headers):
        """Run one request as if it came from this address; returns the status code."""
        handler = self.handler.__new__(self.handler)
        handler.client_address, handler.path = (address, 5), path
        handler.headers = Message()
        for name, value in {"Host": host, **({"X-DRS-Token": self.app.token} if token else {}), **headers}.items():
            handler.headers[name.replace("_", "-")] = value
        data = json.dumps(body or {}).encode()
        handler.headers["Content-Length"] = str(len(data))
        handler.rfile, seen = io.BytesIO(data), []
        handler.server = types.SimpleNamespace(shutdown=lambda: None)
        handler.send = lambda code, *rest: seen.append(code)
        (handler.do_GET if body is None else handler.do_POST)()
        return seen[0]

    def test_who_gets_in(self):
        self.assertEqual(self.ask("127.0.0.1"), 200)
        self.assertEqual(self.ask("192.168.1.20"), 403)                             # off
        self.app.network.set(True, ["192.168.1.20", "10.0.0.0/24"])
        self.assertEqual(self.ask("192.168.1.20", "drs.example.com"), 200)          # the tunnel, with its public name
        self.assertEqual(self.ask("192.168.1.21"), 403)
        self.assertEqual(self.ask("10.0.0.7", "192.168.1.5:8020"), 200)
        self.assertEqual(self.ask("10.0.0.7", "evil.example"), 403)                 # any browser in a range
        self.assertEqual(self.ask("127.0.0.1", "evil.example"), 403)
        self.assertEqual(self.ask("192.168.1.20", path="/api/status", token=False), 403)
        self.assertEqual(self.app.network.view(8020)["refused"], ["192.168.1.21"])

    def test_only_the_own_computer_changes_it(self):
        change = {"on": True, "allow": ["192.168.1.20"]}
        self.assertEqual(self.ask("127.0.0.1", path="/api/network", body=change), 200)
        self.assertTrue(self.app.network.on and self.app.network.changed)
        for sender in ({"address": "192.168.1.20"}, {"address": "127.0.0.1", "Cf_Ray": "x"}):
            self.assertEqual(self.ask(path="/api/network", body={"on": True, "allow": ["10.0.0.0/8"]}, **sender), 400)
        self.assertEqual(drs.Network(self.root).view(1)["allow"], ["192.168.1.20"])     # kept after a restart

    def test_addresses(self):
        for bad in ("0.0.0.0/0", "8.8.8.8", "192.168.0.0/8", "mm", "::1"):
            self.assertRaises(ValueError, drs.Network.parse, bad)
        self.assertRaises(ValueError, self.app.network.set, True, [" "])
        self.app.network.file.write_text('{"on": true, "allow": ["0.0.0.0/0"]}', encoding="utf-8")
        self.assertFalse(drs.Network(self.root).on)


class Playing(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "target"
        self.app = drs.App(self.root)
        self.sound = bytes(range(256)) * 1000
        (self.root / "2026").mkdir()
        (self.root / "2026/30-Größe.mp3").write_bytes(self.sound)
        (self.root.parent / "secret.mp3").write_bytes(b"secret")
        (self.root / "link.mp3").symlink_to(self.root.parent / "secret.mp3")
        more = {"show": "Größe", "aired": "2026-12-30T10:05:00+01:00", "file_seconds": 60, "bytes": 256000}
        self.app.library.saved = {"years:1": {"file": "2026/30-Größe.mp3", **more}, "years:2": {"file": "../secret.mp3", **more},
                                  "years:3": {"file": "drs-follows.json", **more}, "years:4": {"file": "link.mp3", **more},
                                  "years:5": {"file": "gone.mp3", **more}}
        (self.root / "drs-follows.json").write_text("{}")
        self.server = drs.ThreadingHTTPServer(("127.0.0.1", 0), None)
        self.port = self.server.server_address[1]
        self.server.RequestHandlerClass = drs.handler_for(self.app, self.port)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, key, more="", **headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/file?key=" + key + more, headers=headers)
        answer = connection.getresponse()
        return answer.status, answer.read(), answer.headers

    def test_whole_file_and_parts(self):
        code, body, headers = self.get("years:1", "&save=1")
        self.assertEqual((code, body, headers["Accept-Ranges"]), (200, self.sound, "bytes"))
        self.assertEqual(headers["Content-Disposition"], "attachment; filename*=UTF-8''30-Gr%C3%B6%C3%9Fe.mp3")
        for asked, first, last in (("bytes=0-", 0, 255999), ("bytes=1000-1999", 1000, 1999), ("bytes=-10", 255990, 255999),
                                   ("bytes=255000-999999", 255000, 255999)):
            code, body, headers = self.get("years:1", Range=asked)
            self.assertEqual((code, body), (206, self.sound[first:last + 1]))
            self.assertEqual(headers["Content-Range"], f"bytes {first}-{last}/256000")
        self.assertEqual(self.get("years:1", Range="bytes=256000-")[0], 416)
        self.assertEqual(self.app.sending, [])

    def test_delete(self):
        self.app.library.delete(["years:2", "years:3", "years:4", "years:9", "test"])
        self.assertTrue((self.root.parent / "secret.mp3").exists() and (self.root / "drs-follows.json").exists())
        self.app.library.delete(["years:9", "years:1"])        # one that is gone does not stop the others
        self.assertFalse((self.root / "2026/30-Größe.mp3").exists())
        self.assertEqual(self.app.library.listing(), {"saved": []})
        self.assertIn("years:1", self.app.library.saved)            # so a followed show is not fetched again
        self.assertIn("years:1", self.app.status()["deleted"])

    def test_nothing_else_is_sent(self):
        for key in ("years:2", "years:3", "years:4", "years:5", "years:9", "test", "", "../secret.mp3"):
            self.assertEqual(self.get(key)[0], 404, key)
        self.assertEqual(self.get("years:1", Host="evil.example")[0], 403)


class FakeShare(drs.Share):
    """Stands in for smbclient: does the same commands on a folder."""
    disk, answer = None, ""         # answer: what a server with a problem says

    def smb(self, *commands):
        if self.answer:
            return self.answer
        output = ""
        for command in commands:
            words = [(a or b).replace("\\", "/") for a, b in re.findall(r'"([^"]*)"|(\S+)', command)]
            path = self.disk / words[1]
            if words[0] == "mkdir":
                path.mkdir(exist_ok=True)
            elif words[0] == "put":
                (self.disk / words[2]).write_bytes((self.library.root / words[1]).read_bytes())
            elif words[0] == "rename" and not (self.disk / words[2]).exists():
                path.rename(self.disk / words[2])
            elif words[0] == "ls" and not words[1].endswith("*"):
                output += (f"  {path.name}      A   {path.stat().st_size}  Sat Jan  2 11:00:00 2027\n" if path.exists()
                           else f"NT_STATUS_NO_SUCH_FILE listing {words[1]}\n")
        return output + "\n\t\t100 blocks of size 1024. 50 blocks available\n"


class Sharing(Downloading):
    def setUp(self):
        super().setUp()
        self.disk = self.root / "server"
        (self.disk / "Test").mkdir(parents=True)
        self.share = self.app.library.share = FakeShare(self.app.library, "//192.168.1.5/DRS/Test/", "login")
        self.share.disk = self.disk

    def there(self):
        return sorted(p.relative_to(self.disk / "Test").as_posix() for p in self.disk.rglob("*") if p.is_file())

    def fetch(self, number):
        self.app.downloads.add(self.app.programme.shows[str(number)], "years")
        self.assertEqual(self.wait()[f"years:{number}"], "saved")

    def test_copied_once_and_kept_here(self):
        self.app.library.share = None
        self.fetch(1)                   # saved before the share was switched on
        self.app.library.share = self.share
        self.fetch(2)
        self.assertEqual(self.app.status()["shared"], {"years:2": ""})
        self.assertEqual(self.share.check(), "")
        self.assertEqual(self.there(), ["2026/12/30-Nachrichten.mp3"])
        self.assertEqual(self.app.status()["shared"], {"years:2": "2026/12/30-Nachrichten.mp3"})
        self.assertTrue(self.app.library.path_of("years:2"))
        self.assertEqual(self.share.waiting(), [])

    def test_never_overwrites(self):
        folder = self.disk / "Test/2026/12"
        folder.mkdir(parents=True)
        (folder / "30-Nachrichten.mp3").write_bytes(b"from the old DRS")
        self.fetch(2)
        self.assertEqual(self.share.check(), "")
        self.assertEqual((folder / "30-Nachrichten.mp3").read_bytes(), b"from the old DRS")
        self.assertEqual(self.there(), ["2026/12/30-1205-Nachrichten.mp3", "2026/12/30-Nachrichten.mp3"])
        self.app.library.saved["years:2"]["share"] = ""     # stopped before the copy was noted
        self.assertEqual(self.share.check(), "")
        self.assertEqual(len(self.there()), 2)

    def test_waits_for_the_server(self):
        self.share.answer = "session setup failed: NT_STATUS_LOGON_FAILURE\n"
        self.fetch(2)
        self.assertEqual(self.share.check(), "the server refused the user name or password")
        again = drs.App(self.root)      # also after a restart
        again.library.share = self.share
        self.share.library, self.share.answer = again.library, ""
        self.assertEqual(self.share.check(), "")
        self.assertEqual(self.there(), ["2026/12/30-Nachrichten.mp3"])

    def test_addresses_of_shares(self):
        for bad in ("", "192.168.1.5/DRS", "//192.168.1.5", "//a/b/../c", '//a/b"; del *', "//a/b;c"):
            self.assertRaises(ValueError, drs.Share, self.app.library, bad, "")


class Small(unittest.TestCase):
    def test_vienna_summer_time(self):
        def hour(*when):
            return drs.vienna(datetime(*when, tzinfo=timezone.utc)).hour
        self.assertEqual(hour(2027, 3, 28, 0, 59), 1)
        self.assertEqual(hour(2027, 3, 28, 1, 0), 3)
        self.assertEqual(hour(2027, 10, 31, 0, 59), 2)
        self.assertEqual(hour(2027, 10, 31, 1, 0), 2)
        self.assertEqual(hour(2026, 7, 1, 12), 14)

    def test_foreign_addresses_are_refused(self):
        old = drs.ALLOWED_HOSTS, drs.REQUIRE_HTTPS
        drs.ALLOWED_HOSTS, drs.REQUIRE_HTTPS = ("orf.at", "apa.at"), True
        try:
            drs.check_url("https://loopstream01.apa.at?id=1")
            for bad in ("https://evilorf.at/x", "file:///etc/passwd", "http://audioapi.orf.at/x"):
                self.assertRaises(ValueError, drs.check_url, bad)
        finally:
            drs.ALLOWED_HOSTS, drs.REQUIRE_HTTPS = old

    def test_pull(self):
        def git(folder, *command):
            subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.com", *command],
                           check=True, capture_output=True)
        with tempfile.TemporaryDirectory() as folder:
            source, clone = Path(folder) / "source", Path(folder) / "clone"
            source.mkdir()
            git(source, "init", "-q", "-b", drs.BRANCH)
            for text in ("one", "two"):
                (source / "page.html").write_text(text)
                git(source, "add", ".")
                git(source, "commit", "-q", "-m", text)
                if text == "one":
                    git(folder, "clone", "-q", str(source), str(clone))
            old, drs.HERE = drs.HERE, clone
            try:
                self.assertEqual((drs.pull(), (clone / "page.html").read_text()), ("", "two"))
                (clone / "page.html").write_text("mine")
                self.assertIn("changed by hand", drs.pull())
                git(clone, "checkout", "-q", "-b", "other")
                self.assertEqual((drs.pull(), (clone / "page.html").read_text()), ("", "mine"))
                drs.HERE = source / "nothing"
                self.assertEqual(drs.pull(), "")
            finally:
                drs.HERE = old

    def test_only_a_downloader_is_recognised(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOrf)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.assertIsNone(drs.running_status(server.server_port))
        self.assertEqual(drs.stop_old(server.server_port), "")

    def test_a_running_downloader_is_recognised(self):
        with tempfile.TemporaryDirectory() as folder:
            server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            server.RequestHandlerClass = drs.handler_for(drs.App(Path(folder)), server.server_port)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.assertEqual((drs.running_status(server.server_port) or {}).get("build"), drs.BUILD)
            self.assertEqual(drs.stop_old(server.server_port), "same")

    def test_titles(self):
        self.assertEqual(drs.file_title('Best of "Vorgestellt"?'), "Best of Vorgestellt")
        self.assertEqual(drs.file_title("../../x"), "-..-x")
        self.assertEqual(drs.file_title("Café: Ö1 1/2"), "Cafe_ Oe1 1-2")

    def test_excludes(self):
        with tempfile.TemporaryDirectory() as folder:
            ex = drs.Excludes(Path(folder) / "e.txt")
            ex.path.write_text("# note\nNachrichten", encoding="utf-8")
            ex.add("Ö1  heute")
            ex.add("ö1 heute")
            self.assertEqual(ex.entries(), ["Nachrichten", "Ö1 heute"])
            ex.remove("nachrichten")
            self.assertEqual(ex.path.read_text(encoding="utf-8"), "# note\nÖ1 heute\n")


if __name__ == "__main__":
    unittest.main()
