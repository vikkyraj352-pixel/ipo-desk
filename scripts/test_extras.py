"""Offline tests for extras.py. Feed layouts follow the public RSS/Atom/Yahoo formats; headlines are invented fixtures."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

import extras as X

NOW = dt.datetime(2026, 12, 9, 12, 0, tzinfo=X.IST)
RSS = b"""<?xml version="1.0"?><rss><channel>
<item><title>Encube Ethicals IPO subscription status day 3 - Moneycontrol</title><link>https://example.com/a</link><pubDate>Mon, 07 Dec 2026 08:30:00 GMT</pubDate><source url="https://moneycontrol.com">Moneycontrol</source></item>
<item><title>Encube Ethicals IPO subscription status day 3 - Mint</title><link>https://example.com/b</link><pubDate>Mon, 07 Dec 2026 09:00:00 GMT</pubDate><source url="https://livemint.com">Mint</source></item>
<item><title>SEBI tweaks IPO rules &amp; norms - Economic Times</title><link>https://example.com/c</link><pubDate>Tue, 08 Dec 2026 05:00:00 GMT</pubDate><source url="https://et.com">Economic Times</source></item>
<item><title>Ancient story - Old</title><link>https://example.com/d</link><pubDate>Mon, 01 Jun 2026 05:00:00 GMT</pubDate><source url="https://x.com">Old</source></item>
</channel></rss>"""
ATOM = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Is Mehta Hitech IPO worth a look?</title><link href="https://reddit.com/r/x/1"/><updated>2026-12-08T10:00:00+00:00</updated></entry></feed>"""
YAHOO = json.dumps({"chart": {"result": [{"timestamp": [1765929600 + 86400 * k for k in range(0, 120)],
    "indicators": {"quote": [{"open": [700 + k for k in range(120)], "close": [710 + k for k in range(120)]}]}}]}}).encode()


class News(unittest.TestCase):
    def test_parse_rss_and_atom(self):
        rows = X.parse_feed(RSS, "news")
        self.assertEqual(rows[0]["title"], "Encube Ethicals IPO subscription status day 3")
        self.assertEqual(rows[0]["source"], "Moneycontrol")
        self.assertTrue(rows[0]["date"].startswith("2026-12-07T14:00"))  # 08:30 GMT = 14:00 IST
        self.assertIn("rules & norms", rows[2]["title"])
        a = X.parse_feed(ATOM, "discussion")
        self.assertEqual((a[0]["source"], a[0]["kind"], a[0]["url"]), ("Reddit", "discussion", "https://reddit.com/r/x/1"))

    def test_merge_dedupes_tags_matches_and_ages(self):
        items = X.merge_news([], X.parse_feed(RSS, "news"), [("encubeethicals", "Encube Ethicals"), ("mehta", "Mehta Hitech Industries")], NOW)
        self.assertEqual(len(items), 2)  # duplicate headline and the 6-month-old item dropped
        enc = next(i for i in items if "Encube" in i["title"])
        self.assertEqual(enc["ids"], ["encubeethicals"])
        self.assertIn("Subscription", enc["tags"])
        sebi = next(i for i in items if "SEBI" in i["title"])
        self.assertEqual((sebi["ids"], "SEBI" in sebi["tags"]), ([], True))
        self.assertEqual(items[0]["title"], sebi["title"])  # newest first

    def test_match_ids_whole_word(self):
        self.assertEqual(X.match_ids("Tmc Transformers (India) IPO opens", [("t", "TMC Transformers (India)")]), ["t"])
        self.assertEqual(X.match_ids("Unrelated", [("t", "TMC Transformers (India)")]), [])
        self.assertEqual(X.match_ids("Oravel Stays IPO", [("o", "Oravel Stays (OYO)")]), ["o"])

    def test_refresh_skips_when_recent_and_keeps_on_total_failure(self):
        prev = {"fetchedAt": (NOW - dt.timedelta(minutes=5)).isoformat(), "items": [{"title": "x"}]}
        calls = []
        out, st = X.refresh_news(prev, [], NOW, fetch=lambda u: calls.append(u))
        self.assertEqual((out, st, calls), (prev, [], []))
        old = {"fetchedAt": (NOW - dt.timedelta(hours=2)).isoformat(), "items": [{"title": "kept", "date": NOW.isoformat(), "url": "u"}]}

        def boom(u):
            raise OSError("blocked")
        out, st = X.refresh_news(old, [], NOW, fetch=boom)
        self.assertEqual(out, old)
        self.assertTrue(st and not any(s["ok"] for s in st))

    def test_refresh_partial_failure(self):
        def fetch(u):
            if "reddit" in u:
                raise OSError("403")
            return RSS
        out, st = X.refresh_news({}, [{"id": "encubeethicals", "name": "Encube Ethicals", "list": "2026-12-10"}], NOW, fetch=fetch)
        self.assertEqual(len(out["items"]), 2)
        self.assertEqual(sum(1 for s in st if not s["ok"]), 2)

    def test_active_issues(self):
        recs = [{"id": "a", "name": "A", "list": "2026-12-10"}, {"id": "b", "name": "B", "list": "2026-10-01"}, {"id": "c", "name": "C"}]
        self.assertEqual([i for i, _ in X.active_issues(recs, NOW.date())], ["a", "c"])


class Prices(unittest.TestCase):
    def test_metrics(self):
        rows = X.parse_yahoo(YAHOO)
        first = rows[0][0]
        m = X.price_metrics(rows, first, 700)
        self.assertEqual(m["listPrice"], 700)  # open of the listing day
        self.assertEqual(m["cmp"], 829)
        self.assertEqual(m["perf"]["w1"], round((717 / 700 - 1) * 100, 2))  # close on day +7
        self.assertEqual(sorted(m["perf"]), ["m1", "m3", "w1"])  # no 1-year figure: only 120 days of rows

    def test_no_rows_near_listing_date(self):
        rows = X.parse_yahoo(YAHOO)
        self.assertEqual(X.price_metrics(rows, rows[0][0] - dt.timedelta(days=30), 700), {})

    def test_refresh_only_with_symbol_and_reports_failure(self):
        rows = X.parse_yahoo(YAHOO)
        recs = [{"id": "a", "list": rows[0][0].isoformat(), "high": 700, "symbol": "AAA.NS"}, {"id": "b", "list": rows[0][0].isoformat(), "high": 700}]
        now = dt.datetime.combine(rows[-1][0], dt.time(18), X.IST)
        changed, st = X.refresh_prices(recs, now, fetch=lambda u: YAHOO)
        self.assertTrue(changed)
        self.assertIn("listPrice", recs[0])
        self.assertNotIn("listPrice", recs[1])
        self.assertEqual(len(st), 1)
        changed, st = X.refresh_prices(recs, now, fetch=lambda u: YAHOO)  # up to date: no request
        self.assertEqual((changed, st), (False, []))
        bad = [{"id": "z", "list": "2026-01-01", "high": 1, "symbol": "ZZZ.NS"}]
        _, st = X.refresh_prices(bad, now, fetch=lambda u: (_ for _ in ()).throw(OSError("x")))
        self.assertFalse(st[0]["ok"])

    def test_last_trading_day(self):
        sat = dt.datetime(2026, 12, 12, 12, 0, tzinfo=X.IST)
        self.assertEqual(X.last_trading_day(sat), dt.date(2026, 12, 11))
        self.assertEqual(X.last_trading_day(NOW), dt.date(2026, 12, 8))  # Wed before 16:00 -> Tuesday


class Archive(unittest.TestCase):
    def test_archive_after_listing_day_only(self):
        arch = {}
        recs = [{"id": "a", "name": "A", "list": "2026-12-08", "gmp": 12}, {"id": "b", "name": "B", "list": "2026-12-09", "gmp": 3}, {"id": "c", "name": "C"}]
        self.assertTrue(X.archive_listed(arch, recs, NOW.date()))
        self.assertEqual(list(arch), ["a"])
        self.assertEqual(arch["a"]["gmpPreList"], 12)
        recs[0]["gmp"] = 99  # later quote must not overwrite the pre-listing value
        X.archive_listed(arch, recs, NOW.date())
        self.assertEqual((arch["a"]["gmpPreList"], arch["a"]["gmp"]), (12, 99))
        self.assertFalse(X.archive_listed(arch, recs, NOW.date()))


class Details(unittest.TestCase):
    GOOD = {"financials": {"years": ["FY24", "FY25"], "revenue": [100, 120], "pat": [None, 9]},
            "valuation": {"eps": 5, "peers": [{"name": "P", "pe": 20}]}, "sources": [{"label": "RHP", "url": "https://x"}],
            "prosCons": {"disclosed": {"risks": ["a"]}}, "scorecard": {"fundamentals": {"score": 6, "note": "n"}}}

    def test_valid_and_invalid(self):
        self.assertEqual(X.validate_details(self.GOOD), [])
        bad = json.loads(json.dumps(self.GOOD))
        bad["financials"]["revenue"] = [1]
        bad["valuation"]["eps"] = "5"
        bad["sources"] = [{"label": "x", "url": "ftp://y"}]
        bad["scorecard"]["fundamentals"]["score"] = 11
        self.assertEqual(len(X.validate_details(bad)), 4)

    def test_every_details_file_in_repo_is_valid(self):
        for p in (Path(__file__).resolve().parent.parent / "details").glob("*.json"):
            if p.stem == "index":
                continue
            self.assertEqual(X.validate_details(json.loads(p.read_text(encoding="utf-8"))), [], p.name)

    def test_index(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "details").mkdir()
            (Path(d) / "details" / "abc.json").write_text("{}")
            (Path(d) / "details" / "_template.json").write_text("{}")
            self.assertTrue(X.write_details_index(d))
            self.assertEqual(json.loads((Path(d) / "details" / "index.json").read_text()), {"ids": ["abc"]})
            self.assertFalse(X.write_details_index(d))


if __name__ == "__main__":
    unittest.main()
