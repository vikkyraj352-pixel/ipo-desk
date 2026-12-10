"""Offline tests. Fixtures reproduce the rendered tables seen on 8 Dec 2026 (rows copied from the
public pages); the subscription table is synthetic in layout. Run: python -m unittest discover scripts"""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

import update as U

TODAY = dt.date(2026, 12, 8)


def table(headers, rows):
    def cell(c):
        text, href = c if isinstance(c, tuple) else (c, None)
        return f'<td><a href="{href}">{text}</a></td>' if href else f"<td>{text}</td>"
    head = "".join(f"<th>{h}</th>" for h in headers)
    body = "".join("<tr>" + "".join(cell(c) for c in r) + "</tr>" for r in rows)
    return f"<html><body><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></body></html>"


NIFTY = table(
    ["#", "Company", "Status", "GMP⇅", "Est. Listing", "Issue Price", "Lot Size", "Open", "Close", "Allotment", "Listing"],
    [
        ["1", "Social Worth Technologies IPO", "Upcoming", "0", "—", "₹1,418.81 Cr", "83", "10 Dec 2026", "14 Dec 2026", "15 Dec 2026", "17 Dec 2026"],
        ["2", "Mehta Hitech Industries IPO", "Live", "+28.5", "₹268.5 (11.88%)", "₹153.50 Cr", "60", "08 Dec 2026", "10 Dec 2026", "11 Dec 2026", "15 Dec 2026"],
        ["3", "Tmc Transformers (India) IPO", "Live", "+28", "₹670 (4.36%)", "₹550.00 Cr", "23", "04 Dec 2026", "08 Dec 2026", "09 Dec 2026", "11 Dec 2026"],
        ["4", "Encube Ethicals IPO", "Closed", "+225", "₹882 (34.25%)", "₹2,830.79 Cr", "22", "03 Dec 2026", "07 Dec 2026", "08 Dec 2026", "10 Dec 2026"],
    ],
)
IPOWATCH = table(
    ["IPO NAME", "IPO GMP", "TREND", "PRICE BAND", "% CHANGE", "DATE", "TYPE", "STATUS", "LAST UPDATED"],
    [
        [("A J Packaging", "/a-j-packaging-ipo-details/"), "+₹10", "↑", "₹175 - ₹180", "+5.56%", "1 Dec - 3 Dec", "NSE Emerge", "Closed", "7 Dec 2026"],
        [("Tmc Transformers", "https://ipowatch.in/tmc-transformers-ipo-details/"), "+₹14", "↓", "₹611 - ₹642", "+2.18%", "4 Dec - 8 Dec", "Mainboard", "Open", "8 Dec 2026"],
        [("Encube Ethicals", "/encube-ethicals-ipo-details/"), "+₹239", "↑", "₹625 - ₹657", "+36.38%", "3 Dec - 7 Dec", "Mainboard", "Closed", "8 Dec 2026"],
        [("Mehta Hitech", "/mehta-hitech-ipo-details/"), "₹0", "→", "₹225 - ₹240", "0%", "8 Dec - 10 Dec", "Mainboard", "Open", "8 Dec 2026"],
    ],
)
SUBS = table(
    ["IPO Name", "QIB", "NII", "bNII", "sNII", "Retail", "Employee", "Total"],
    [
        ["Encube Ethicals", "27.41x", "50.76x", "61.20x", "29.88x", "5.66x", "2.10x", "21.46x"],
        ["Tmc Transformers (India)", "—", "0.44x", "—", "—", "1.50x", "—", "0.40x"],
        ["Unknown Co", "1x", "1x", "1x", "1x", "1x", "1x", "1x"],
    ],
)


class Helpers(unittest.TestCase):
    def test_gmp(self):
        self.assertEqual(U.parse_gmp("+₹10"), 10)
        self.assertEqual(U.parse_gmp("+28.5"), 28.5)
        self.assertEqual(U.parse_gmp("-₹5"), -5)
        self.assertEqual(U.parse_gmp("0"), 0)
        self.assertIsNone(U.parse_gmp("—"))

    def test_band_and_dates(self):
        self.assertEqual(U.parse_band("₹166.00 - ₹175.00"), (166, 175))
        self.assertEqual(U.parse_band("₹240"), (240, 240))
        self.assertEqual(U.parse_full_date("09 Dec 2026"), "2026-12-09")
        self.assertEqual(U.parse_short_range("1 Dec - 3 Dec", TODAY), ("2026-12-01", "2026-12-03"))
        self.assertEqual(U.parse_short_range("30 Dec – 2 Jan", dt.date(2026, 12, 31)), ("2026-12-30", "2027-01-02"))

    def test_keys(self):
        self.assertEqual(U.norm_key("Tmc Transformers (India) IPO"), U.norm_key("TMC Transformers (India)"))
        self.assertEqual(U.norm_key("Oravel Stays Ltd. (Oravel Stays (OYO) IPO)"), "oravelstays")
        self.assertEqual(U.match_key("mehtahitech", ["mehtahitechindustries"]), "mehtahitechindustries")
        self.assertIsNone(U.match_key("zzzzzzzzzz", ["mehtahitechindustries"]))


class Parsers(unittest.TestCase):
    def test_nifty(self):
        rows = U.parse_nifty([NIFTY], TODAY)
        enc = next(r for r in rows if r["key"] == "encubeethicals")
        self.assertEqual((enc["lot"], enc["size"], enc["open"], enc["list"]), (22, 2830.79, "2026-12-03", "2026-12-10"))
        self.assertEqual(enc["gmpSource"], ("Nifty Trader", 225))
        self.assertEqual(len(rows), 4)

    def test_ipowatch_skips_sme(self):
        rows = U.parse_ipowatch([IPOWATCH], TODAY)
        self.assertEqual([r["key"] for r in rows], ["tmctransformers", "encubeethicals", "mehtahitech"])
        self.assertEqual(rows[1]["url"], "https://ipowatch.in/encube-ethicals-ipo-details/")
        self.assertEqual((rows[1]["low"], rows[1]["high"], rows[1]["open"]), (625, 657, "2026-12-03"))
        self.assertEqual(rows[2]["gmpSource"], ("IPO Watch", 0))

    def test_sme_guard(self):
        self.assertTrue(U.is_sme("Foo Ltd SME IPO"))
        self.assertTrue(U.is_sme("x", "NSE Emerge"))
        self.assertTrue(U.is_sme("BSE SME"))
        self.assertFalse(U.is_sme("Emergent Industries", "Mainboard"))
        html = table(["#", "Company", "GMP", "Lot Size", "Open", "Close", "Issue Price"],
                     [["1", "Tiny Co SME IPO", "+5", "1000", "08 Dec 2026", "10 Dec 2026", "₹20 Cr"],
                      ["2", "Big Co IPO", "+5", "50", "08 Dec 2026", "10 Dec 2026", "₹900 Cr"]])
        self.assertEqual([r["key"] for r in U.parse_nifty([html], TODAY)], ["bigco"])

    def test_subs(self):
        rows = U.parse_subs([SUBS], TODAY)
        enc = rows[0]
        self.assertEqual(
            (enc["sub"], enc["subs"]),
            (21.46, {"qib": 27.41, "nii": 50.76, "bnii": 61.2, "snii": 29.88, "retail": 5.66, "employee": 2.1}),
        )
        self.assertEqual(rows[1]["subs"], {"nii": 0.44, "retail": 1.5})


class Merge(unittest.TestCase):
    def batches(self):
        return [("Nifty Trader", U.parse_nifty([NIFTY], TODAY), True), ("IPO Watch", U.parse_ipowatch([IPOWATCH], TODAY), True),
                ("IPO Watch subscription", U.parse_subs([SUBS], TODAY), False)]

    def test_merge_from_scratch(self):
        recs = {r["id"]: r for r in U.merge([], self.batches(), TODAY)}
        enc = recs["encubeethicals"]
        self.assertEqual((enc["low"], enc["high"], enc["lot"], enc["size"]), (625, 657, 22, 2830.79))
        self.assertEqual(enc["gmpSources"], {"Nifty Trader": 225, "IPO Watch": 239})
        self.assertEqual(enc["gmp"], 239)  # IPO Watch has priority
        self.assertEqual(enc["sub"], 21.46)
        self.assertNotIn("unknownco", recs)  # subscription rows never create issues
        self.assertEqual(len([k for k in recs if k.startswith("mehta")]), 1)  # name variants merged
        self.assertEqual(recs["socialworthtechnologies"]["gmp"], 0)

    def test_failed_source_keeps_previous(self):
        first = U.merge([], self.batches(), TODAY)
        second = U.merge(first, self.batches()[:1], TODAY)  # only Nifty this time
        enc = next(r for r in second if r["id"] == "encubeethicals")
        self.assertEqual(enc["gmpSources"]["IPO Watch"], 239)
        self.assertEqual(enc["low"], 625)

    def test_dropped_quote_removed(self):
        first = U.merge([], self.batches(), TODAY)
        blank = [{"name": "Encube Ethicals", "key": "encubeethicals", "gmpSource": ("IPO Watch", None)}]
        out = U.merge(first, [("IPO Watch", blank, True)], TODAY)
        self.assertEqual(next(r for r in out if r["id"] == "encubeethicals")["gmp"], 225)

    def test_prune(self):
        old = {"id": "a", "name": "Old", "list": "2026-10-01"}
        new = {"id": "b", "name": "New", "list": "2026-12-01"}
        self.assertEqual([r["id"] for r in U.prune([old, new], TODAY)], ["b"])

    def test_overrides(self):
        recs = U.apply_overrides([{"id": "encubeethicals", "name": "Encube Ethicals", "lot": 22}], {"encubeethicals": {"lot": 23}})
        self.assertEqual(recs[0]["lot"], 23)


class History(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 8, 10, 0, tzinfo=U.IST)

    def rec(self, gmp, q=None):
        return [{"id": "a", "gmp": gmp, "gmpSources": q or {"IPO Watch": gmp}}, {"id": "b", "gmp": None}]

    def test_append_only_on_change(self):
        h = {}
        self.assertTrue(U.update_history(h, self.rec(10), self.NOW))
        self.assertFalse(U.update_history(h, self.rec(10), self.NOW))
        self.assertTrue(U.update_history(h, self.rec(12), self.NOW))
        self.assertEqual([p[1] for p in h["gmp"]["a"]], [10, 12])
        self.assertNotIn("b", h["gmp"])  # no quote, no point: nothing is invented
        self.assertEqual(h["gmp"]["a"][0][0], "2026-12-08T10:00+05:30")

    def test_tracker_change_counts(self):
        h = {}
        U.update_history(h, self.rec(10, {"IPO Watch": 10, "Nifty Trader": 8}), self.NOW)
        self.assertTrue(U.update_history(h, self.rec(10, {"IPO Watch": 10, "Nifty Trader": 9}), self.NOW))

    def test_subscription_history(self):
        h = {}
        r = [{"id": "a", "gmp": None, "sub": 2.5, "subs": {"retail": 3}}]
        self.assertTrue(U.update_history(h, r, self.NOW))
        self.assertFalse(U.update_history(h, r, self.NOW))
        r[0]["sub"] = 4.0
        self.assertTrue(U.update_history(h, r, self.NOW))
        self.assertEqual([p[1] for p in h["sub"]["a"]], [2.5, 4.0])

    def test_cap(self):
        h = {}
        for v in range(U.HISTORY_CAP + 20):
            U.update_history(h, self.rec(v), self.NOW)
        self.assertEqual(len(h["gmp"]["a"]), U.HISTORY_CAP)
        self.assertEqual(h["gmp"]["a"][-1][1], U.HISTORY_CAP + 19)


class Cli(unittest.TestCase):
    def test_end_to_end_and_failure(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            for name, html in (("nifty", NIFTY), ("ipowatch", IPOWATCH), ("subs", SUBS)):
                (d / f"{name}.html").write_text(html, encoding="utf-8")
            args = ["--from-dir", str(d), "--data", str(d / "data.json"), "--status-out", str(d / "status.json"), "--overrides", str(d / "none.json"), "--history", str(d / "history.json"),
                    "--archive", str(d / "archive.json"), "--news", str(d / "news.json"), "--enriched", str(d / "enriched.json"), "--root", str(d)]
            self.assertEqual(U.main(args), 0)
            self.assertTrue((d / "details" / "index.json").exists())
            data = json.loads((d / "data.json").read_text())
            self.assertEqual(len(data["ipos"]), 4)
            hist = json.loads((d / "history.json").read_text())
            self.assertIn("encubeethicals", hist["gmp"])
            hbefore = (d / "history.json").read_text()
            status = json.loads((d / "status.json").read_text())
            self.assertTrue(all(s["ok"] for s in status["sources"]))
            before = (d / "data.json").read_text()
            self.assertEqual(U.main(args), 0)
            self.assertEqual((d / "data.json").read_text(), before)  # unchanged run writes nothing
            self.assertEqual((d / "history.json").read_text(), hbefore)  # and adds no history point
            empty = d / "empty"
            empty.mkdir()
            bad = ["--from-dir", str(empty), "--data", str(d / "data.json"), "--status-out", str(d / "status2.json")]
            self.assertEqual(U.main(bad), 1)
            self.assertEqual((d / "data.json").read_text(), before)  # data kept when every source fails


if __name__ == "__main__":
    unittest.main()
