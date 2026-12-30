import gzip
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import top10arr  # noqa: E402

TSV = """country_name\tcountry_iso2\tweek\tcategory\tweekly_rank\tshow_title\tseason_title\tcumulative_weeks_in_top_10
Turkey\tTR\t2026-09-20\tFilms\t1\tNew Movie\tN/A\t1
Turkey\tTR\t2026-09-20\tFilms\t2\tOld Movie\tN/A\t3
Turkey\tTR\t2026-09-20\tTV\t1\tKızıl Goncalar\tKızıl Goncalar: Sezon 2\t2
Turkey\tTR\t2026-09-20\tTV\t2\tKızıl Goncalar\tKızıl Goncalar: Sezon 1\t2
Turkey\tTR\t2026-09-13\tTV\t1\tLast Week Show\tLast Week Show: Season 1\t1
Germany\tDE\t2026-09-20\tTV\t1\tGerman Show\tN/A\t1
"""


class ParseTests(unittest.TestCase):
    def test_latest_week_only(self):
        entries = top10arr.parse_top10(TSV, "TR", weeks=1, max_rank=10)
        self.assertEqual([(e.kind, e.title) for e in entries], [
            ("movie", "New Movie"), ("movie", "Old Movie"), ("tv", "Kızıl Goncalar")])
        self.assertEqual(entries[0].season_title, "")

    def test_multiple_weeks_and_rank(self):
        entries = top10arr.parse_top10(TSV, "TR", weeks=2, max_rank=1)
        self.assertEqual({e.title for e in entries},
                         {"New Movie", "Kızıl Goncalar", "Last Week Show"})

    def test_unknown_country(self):
        self.assertEqual(top10arr.parse_top10(TSV, "XX", 1, 10), [])

    def test_normalize(self):
        self.assertEqual(top10arr.normalize("Kızıl Goncalar"), "kizil goncalar")
        self.assertEqual(top10arr.normalize("The Crown!"), "crown")

    def test_best_match_prefers_exact_newest(self):
        results = [{"title": "Something Else", "year": 2024},
                   {"title": "Heat", "year": 1995},
                   {"title": "Heat", "year": 2025}]
        self.assertEqual(top10arr.best_match("Heat", results)["year"], 2025)
        self.assertEqual(top10arr.best_match("Nope", results)["title"], "Something Else")
        self.assertIsNone(top10arr.best_match("x", []))


class CronTests(unittest.TestCase):
    TZ = ZoneInfo("Europe/Istanbul")

    def at(self, *args):
        return datetime(*args, tzinfo=self.TZ)

    def test_daily(self):
        c = top10arr.CronSchedule("17 10 * * *")
        self.assertEqual(c.next_after(self.at(2026, 9, 25, 9, 0)), self.at(2026, 9, 25, 10, 17))
        self.assertEqual(c.next_after(self.at(2026, 9, 25, 10, 17)), self.at(2026, 9, 26, 10, 17))

    def test_steps_ranges_lists(self):
        c = top10arr.CronSchedule("0 */6 * * *")
        self.assertEqual(c.next_after(self.at(2026, 9, 25, 6, 30)), self.at(2026, 9, 25, 12, 0))
        c = top10arr.CronSchedule("30 9,21 * * 1-5")
        # 2026-09-26 is a Saturday -> next is Monday 09:30
        self.assertEqual(c.next_after(self.at(2026, 9, 25, 22, 0)), self.at(2026, 9, 28, 9, 30))

    def test_weekday_seven_is_sunday(self):
        c = top10arr.CronSchedule("0 12 * * 7")
        self.assertEqual(c.next_after(self.at(2026, 9, 25, 0, 0)), self.at(2026, 9, 27, 12, 0))

    def test_day_or_weekday(self):
        c = top10arr.CronSchedule("0 0 1 * 3")  # 1st of month OR Wednesday
        self.assertEqual(c.next_after(self.at(2026, 9, 25, 0, 0)), self.at(2026, 9, 30, 0, 0))
        self.assertEqual(c.next_after(self.at(2026, 9, 30, 0, 0)), self.at(2026, 10, 1, 0, 0))

    def test_invalid(self):
        for expr in ("* * * *", "60 * * * *", "* * * * 8", "*/0 * * * *", "a * * * *"):
            with self.assertRaises(ValueError):
                top10arr.CronSchedule(expr)


class FlakyFile(BaseHTTPRequestHandler):
    """Serves PAYLOAD; the first response is cut off halfway through."""
    payload = b""
    gzip = False
    requests = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = self.payload
        use_gzip = self.gzip and "gzip" in (self.headers.get("Accept-Encoding") or "")
        if use_gzip:
            body = gzip.compress(body, mtime=0)
        rng = self.headers.get("Range")
        FlakyFile.requests.append(rng)
        if rng:
            start = int(rng.split("=")[1].rstrip("-"))
            self.send_response(206)
            part = body[start:]
            self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
        else:
            self.send_response(200)
            part = body
        self.send_header("Content-Length", str(len(part)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        if len(FlakyFile.requests) == 1:
            self.wfile.write(part[: len(part) // 2])  # drop the connection early
        else:
            self.wfile.write(part)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        FlakyFile.requests = []
        FlakyFile.payload = TSV.encode() * 200
        self.server = HTTPServer(("127.0.0.1", 0), FlakyFile)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/top10.tsv"
        self.sleep = top10arr.time.sleep
        top10arr.time.sleep = lambda s: None

    def tearDown(self):
        top10arr.time.sleep = self.sleep
        self.server.shutdown()
        self.server.server_close()

    def test_resumes_after_cut(self):
        FlakyFile.gzip = False
        self.assertEqual(top10arr.download(self.url), FlakyFile.payload)
        self.assertEqual(len(FlakyFile.requests), 2)
        self.assertEqual(FlakyFile.requests[1], f"bytes={len(FlakyFile.payload) // 2}-")

    def test_gzip_resume(self):
        FlakyFile.gzip = True
        self.assertEqual(top10arr.download(self.url), FlakyFile.payload)
        self.assertEqual(len(FlakyFile.requests), 2)
        self.assertIsNotNone(FlakyFile.requests[1])

    def test_gives_up(self):
        FlakyFile.gzip = False
        orig = FlakyFile.do_GET

        def always_cut(handler):
            FlakyFile.requests.clear()
            orig(handler)
        FlakyFile.do_GET = always_cut
        try:
            with self.assertRaises(Exception):
                top10arr.download(self.url, attempts=2)
        finally:
            FlakyFile.do_GET = orig


class FakeArr(BaseHTTPRequestHandler):
    posted = []
    library = {"Old Movie"}

    def log_message(self, *args):
        pass

    def _send(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        assert self.headers["X-Api-Key"] == "key"
        url = urlparse(self.path)
        path = url.path.removeprefix("/api/v3/")
        if path == "qualityprofile":
            return self._send([{"id": 4, "name": "HD-1080p"}])
        if path == "rootfolder":
            return self._send([{"id": 1, "path": "/media/"}])
        if path == "tag":
            return self._send([])
        if path == "languageprofile":
            return self._send([], 404)
        if path in ("series/lookup", "movie/lookup"):
            term = parse_qs(url.query)["term"][0]
            if term.startswith(("tvdb:", "tmdb:")):
                term = "Looked Up By Id"
            item = {"title": term, "year": 2026, "tvdbId": 1, "tmdbId": 2}
            if term in self.library:
                item["id"] = 99
            return self._send([item])
        self._send({}, 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeArr.posted.append((self.path, body))
        if self.path == "/api/v3/tag":
            return self._send({"id": 7, "label": body["label"]}, 201)
        self._send(body, 201)


class SyncTests(unittest.TestCase):
    def setUp(self):
        FakeArr.posted = []
        self.server = HTTPServer(("127.0.0.1", 0), FakeArr)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        base = f"http://127.0.0.1:{self.server.server_port}"
        self.tsv = os.path.join(self.tmp.name, "top10.tsv")
        with open(self.tsv, "w", encoding="utf-8") as f:
            f.write(TSV)
        self.cfg = top10arr.Config(
            country="TR", top10_url="file://" + self.tsv, weeks=1, max_rank=10,
            exclude=[], state_file=os.path.join(self.tmp.name, "state.json"),
            dry_run=False, interval_hours=0, cron_schedule=None,
            timezone="Europe/Istanbul", run_on_start=True,
            sonarr=top10arr.ArrConfig(base, "key", None, None, ["netflix-tr"], True, monitor="all"),
            radarr=top10arr.ArrConfig(base, "key", "HD-1080p", "/media", [], False,
                                      minimum_availability="released"),
            require_approval=False)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_sync_and_state(self):
        stats = top10arr.run_once(self.cfg)
        self.assertEqual(stats, {"added": 2, "exists": 1})
        adds = [(p, b) for p, b in FakeArr.posted if p in ("/api/v3/series", "/api/v3/movie")]
        self.assertEqual(sorted(p for p, _ in adds), ["/api/v3/movie", "/api/v3/series"])
        series = next(b for p, b in adds if p == "/api/v3/series")
        self.assertEqual(series["qualityProfileId"], 4)
        self.assertEqual(series["rootFolderPath"], "/media/")
        self.assertEqual(series["tags"], [7])
        self.assertNotIn("languageProfileId", series)
        movie = next(b for p, b in adds if p == "/api/v3/movie")
        self.assertEqual(movie["addOptions"], {"searchForMovie": False})

        FakeArr.posted = []
        stats = top10arr.run_once(self.cfg)
        self.assertEqual(stats, {"already_handled": 3})
        self.assertFalse([p for p, _ in FakeArr.posted if p != "/api/v3/tag"])

    def test_dry_run_and_exclude(self):
        self.cfg.dry_run = True
        self.cfg.exclude = [top10arr.normalize("New Movie")]
        stats = top10arr.run_once(self.cfg)
        self.assertEqual(stats, {"dry_run": 1, "excluded": 1, "exists": 1})
        self.assertFalse(os.path.exists(self.cfg.state_file))


class FakeTelegram(BaseHTTPRequestHandler):
    calls = []
    updates = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = self.path.rsplit("/", 1)[1]
        FakeTelegram.calls.append((method, body))
        if method == "getUpdates":
            result, FakeTelegram.updates = FakeTelegram.updates, []
        elif method == "sendMessage":
            result = {"message_id": 100 + len(FakeTelegram.calls)}
        else:
            result = True
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True, "result": result}).encode())


class ApprovalTests(SyncTests):
    def setUp(self):
        super().setUp()
        FakeTelegram.calls, FakeTelegram.updates = [], []
        self.tg = HTTPServer(("127.0.0.1", 0), FakeTelegram)
        threading.Thread(target=self.tg.serve_forever, daemon=True).start()
        self.cfg.require_approval = True
        self.cfg.telegram_token = "t"
        self.cfg.telegram_chat_id = "42"
        self.cfg.telegram_api_url = f"http://127.0.0.1:{self.tg.server_port}"

    def tearDown(self):
        self.tg.shutdown()
        self.tg.server_close()
        super().tearDown()

    # inherited tests describe the no-approval flow
    test_sync_and_state = None
    test_dry_run_and_exclude = None

    def adds(self):
        return [p for p, _ in FakeArr.posted if p in ("/api/v3/series", "/api/v3/movie")]

    def pending(self):
        state = top10arr.load_state(self.cfg.state_file)
        return {r["title"]: r for k, r in state.items()
                if k != top10arr.OFFSET_KEY and r["status"] == "pending"}

    def click(self, record, action, chat=42, update_id=1):
        FakeTelegram.updates = [{"update_id": update_id, "callback_query": {
            "id": "c", "data": f"{action}:{record['token']}",
            "message": {"chat": {"id": chat}, "message_id": record["message_id"]}}}]
        top10arr.poll_telegram(self.cfg, 0)

    def say(self, text, reply_to=None, update_id=1):
        message = {"chat": {"id": 42}, "text": text}
        if reply_to:
            message["reply_to_message"] = {"message_id": reply_to}
        FakeTelegram.updates = [{"update_id": update_id, "message": message}]
        top10arr.poll_telegram(self.cfg, 0)

    def test_asks_once_and_adds_nothing(self):
        self.assertEqual(top10arr.run_once(self.cfg), {"asked": 2, "exists": 1})
        self.assertEqual(top10arr.run_once(self.cfg), {"waiting": 2, "already_handled": 1})
        self.assertEqual(self.adds(), [])
        self.assertEqual(len([m for m, _ in FakeTelegram.calls if m == "sendMessage"]), 2)

    def test_buttons(self):
        top10arr.run_once(self.cfg)
        records = self.pending()
        self.click(records["New Movie"], "y")
        self.assertEqual(self.adds(), ["/api/v3/movie"])
        self.click(records["Kızıl Goncalar"], "n", update_id=2)
        self.assertEqual(self.adds(), ["/api/v3/movie"])
        self.assertEqual(self.pending(), {})
        self.assertEqual(top10arr.run_once(self.cfg), {"already_handled": 3})
        state = top10arr.load_state(self.cfg.state_file)
        self.assertEqual(state[top10arr.OFFSET_KEY], 3)

    def test_other_chat_ignored(self):
        top10arr.run_once(self.cfg)
        self.click(self.pending()["New Movie"], "y", chat=7)
        self.assertEqual(self.adds(), [])
        self.assertEqual(len(self.pending()), 2)

    def test_text_answers(self):
        top10arr.run_once(self.cfg)
        self.say("ok")  # two questions waiting: ambiguous
        self.assertEqual(self.adds(), [])
        self.say("Ok", reply_to=self.pending()["Kızıl Goncalar"]["message_id"], update_id=2)
        self.assertEqual(self.adds(), ["/api/v3/series"])
        self.say("hayır", update_id=3)  # only one left
        self.assertEqual(self.pending(), {})
        self.assertEqual(self.adds(), ["/api/v3/series"])

    def test_failed_add_is_retried(self):
        top10arr.run_once(self.cfg)
        record = self.pending()["New Movie"]
        url = self.cfg.radarr.url
        self.cfg.radarr.url = "http://127.0.0.1:1"
        self.click(record, "y")
        self.assertEqual(self.adds(), [])
        self.cfg.radarr.url = url
        self.assertEqual(top10arr.run_once(self.cfg)["added"], 1)
        self.assertEqual(self.adds(), ["/api/v3/movie"])

    def test_without_telegram_adds_nothing(self):
        self.cfg.telegram_token = None
        self.assertEqual(top10arr.run_once(self.cfg), {"not_asked": 2, "exists": 1})
        self.assertEqual(self.adds(), [])


if __name__ == "__main__":
    unittest.main()
