"""Offline tests for enrich.py. The HTML below is SYNTHETIC: it mirrors the table layouts seen on IPO Watch details pages
(label/value rows, periods across the top, ₹ crore) with invented numbers. Real pages are checked by the status line on each run."""
import datetime as dt
import unittest

import enrich as E

NOW = dt.datetime(2026, 12, 9, 12, 0, tzinfo=E.IST)
ISSUE = {"id": "acme", "name": "Acme Pharma Limited", "high": 600, "url": "https://ipowatch.in/acme-pharma-ipo-details/", "open": "2026-12-08", "close": "2026-12-10", "list": "2026-12-15"}
PAGE = """<html><body>
<table><tr><td>Registrar</td><td>MUFG Intime India Pvt Ltd Phone: 022-4918 6200 Email: acme@in.mpms.mufg.com</td></tr>
<tr><td>Lead Managers</td><td>Axis Capital Ltd, JM Financial Ltd</td></tr></table>
<table><tr><th>Category</th><th>Shares</th><th>Reservation</th></tr><tr><td>QIB</td><td>1</td><td>50%</td></tr><tr><td>NII</td><td>1</td><td>15%</td></tr><tr><td>Retail</td><td>1</td><td>35%</td></tr></table>
<table><tr><th>Period Ended</th><th>30 Sep 2026</th><th>31 March 2026</th><th>31 March 2025</th><th>31 March 2024</th></tr>
<tr><td>Assets</td><td>3,000</td><td>2,800</td><td>2,200</td><td>1,900</td></tr>
<tr><td>Total Income</td><td>1,000</td><td>1,912.5</td><td>1,500</td><td>1,098</td></tr>
<tr><td>Profit After Tax</td><td>200</td><td>437</td><td>(12.5)</td><td>156</td></tr>
<tr><td>EBITDA</td><td>300</td><td>610</td><td>400</td><td>-</td></tr>
<tr><td>NET Worth</td><td></td><td>1,200</td><td>900</td><td>700</td></tr>
<tr><td>Total Borrowing</td><td>500</td><td>480</td><td>450</td><td>420</td></tr></table>
<table><tr><th>KPI</th><th>31 March 2026</th><th>31 March 2025</th></tr><tr><td>EPS (Basic)</td><td>10.00</td><td>7.1</td></tr><tr><td>NAV</td><td>64.29</td><td>50</td></tr><tr><td>P/E</td><td>60.00x</td><td>-</td></tr><tr><td>RoNW</td><td>25.21%</td><td>20%</td></tr></table>
<table><tr><th>Peer Name</th><th>EPS</th><th>P/E</th><th>NAV</th><th>RoNW %</th></tr>
<tr><td>Peer One Ltd</td><td>20</td><td>35.5</td><td>150</td><td>14</td></tr><tr><td>Acme Pharma Limited (at upper band)</td><td>10</td><td>60</td><td>64</td><td>25</td></tr>
<tr><td>Peer Two Ltd</td><td>5</td><td>NA</td><td>40</td><td>-</td></tr><tr><td>Average</td><td></td><td>35.5</td><td></td><td></td></tr></table>
<table><tr><th>Day</th><th>QIB (x)</th><th>NII (x)</th><th>Retail (x)</th><th>Total (x)</th></tr><tr><td>Day 1</td><td>0.1</td><td>0.5</td><td>1.2</td><td>0.7</td></tr><tr><td>Day 2</td><td>5.5</td><td>20.25</td><td>8.4</td><td>9.9</td></tr></table>
</body></html>"""


class Parse(unittest.TestCase):
    def setUp(self):
        self.out = E.parse_issue_page(PAGE, ISSUE)

    def test_financials_full_years_only_in_order(self):
        f = self.out["financials"]
        self.assertEqual(f["years"], ["FY2024", "FY2025", "FY2026"])  # the Sep-2026 interim column is ignored
        self.assertEqual(f["revenue"], [1098, 1500, 1912.5])
        self.assertEqual(f["pat"], [156, -12.5, 437])
        self.assertEqual(f["ebitda"], [None, 400, 610])  # "-" is unknown, not zero
        self.assertEqual(f["netWorth"], [700, 900, 1200])
        self.assertEqual(f["totalDebt"], [420, 450, 480])

    def test_kpi_and_peers(self):
        v = self.out["valuation"]
        self.assertEqual((v["eps"], v["bookValuePerShare"], v["fy"]), (10.0, 64.29, "FY2026"))
        self.assertIn("matches the upper band", v["epsBasis"])  # 10 x 60 = 600
        self.assertEqual([p["name"] for p in v["peers"]], ["Peer One Ltd", "Peer Two Ltd"])  # own row and Average dropped
        self.assertEqual((v["peers"][0]["pe"], v["peers"][0]["ronw"], v["peers"][1]["pe"]), (35.5, 14, None))

    def test_registrar_offer_leads(self):
        self.assertEqual(self.out["registrar"], "MUFG Intime India Pvt Ltd")
        self.assertEqual(self.out["offer"], {"retailPercent": 35})
        self.assertEqual(self.out["leadManagers"], ["Axis Capital Ltd", "JM Financial Ltd"])

    def test_subscription_uses_latest_row(self):
        self.assertEqual(self.out["subs"], {"qib": 5.5, "nii": 20.25, "retail": 8.4, "total": 9.9})

    def test_subscription_category_down_the_side(self):
        html = "<table><tr><th>Category</th><th>Subscription (times)</th></tr><tr><td>QIB</td><td>2.5x</td></tr><tr><td>bNII</td><td>9</td></tr><tr><td>NII</td><td>7.5x</td></tr><tr><td>Retail</td><td>3.1x</td></tr><tr><td>Employee</td><td>1.1x</td></tr><tr><td>Total</td><td>4.2x</td></tr></table>"
        self.assertEqual(E.parse_issue_page(html, ISSUE)["subs"], {"qib": 2.5, "nii": 7.5, "retail": 3.1, "employee": 1.1, "total": 4.2})

    def test_transposed_financials(self):
        html = ("<table><tr><th>Period</th><th>Total Income</th><th>Profit After Tax</th><th>Net Worth</th></tr>"
                "<tr><td>31 March 2025</td><td>100</td><td>10</td><td>50</td></tr><tr><td>31 March 2026</td><td>130</td><td>15</td><td>60</td></tr></table>")
        f = E.parse_issue_page(html, ISSUE)["financials"]
        self.assertEqual((f["years"], f["revenue"], f["pat"]), (["FY2025", "FY2026"], [100, 130], [10, 15]))

    def test_unknown_layout_yields_nothing(self):
        self.assertEqual(E.parse_issue_page("<html><p>No tables</p><table><tr><td>x</td></tr></table></html>", ISSUE), {})

    def test_eps_basis_flagged_when_pe_disagrees(self):
        html = "<table><tr><th>KPI</th><th>31 March 2026</th></tr><tr><td>EPS</td><td>10</td></tr><tr><td>NAV</td><td>50</td></tr><tr><td>P/E</td><td>20x</td></tr></table>"
        self.assertIn("not confirmed", E.parse_issue_page(html, ISSUE)["valuation"]["epsBasis"])

    def test_numbers(self):
        self.assertEqual([E.to_num(x) for x in ("1,234.5", "(3)", "-", "12.5%", "₹ 600", "NA", "abc")], [1234.5, -3, None, 12.5, 600, None, None])


class Refresh(unittest.TestCase):
    def test_fetch_patch_and_cadence(self):
        calls = []
        def fetch(u):
            calls.append(u)
            return PAGE
        enr, st, patches = E.refresh_enrichment({}, [dict(ISSUE)], NOW, fetch=fetch, pause=0)
        self.assertTrue(st[0]["ok"] and "financials" in st[0]["parsed"])
        self.assertEqual(patches["acme"]["registrar"], "MUFG Intime India Pvt Ltd")
        self.assertEqual(patches["acme"]["sub"], 9.9)
        self.assertEqual(patches["acme"]["subs"], {"qib": 5.5, "nii": 20.25, "retail": 8.4})
        # a second run 10 minutes later does not re-read an open issue
        later = NOW + dt.timedelta(minutes=10)
        E.refresh_enrichment(enr, [dict(ISSUE)], later, fetch=fetch, pause=0)
        self.assertEqual(len(calls), 1)
        # an hour later it does
        E.refresh_enrichment(enr, [dict(ISSUE)], NOW + dt.timedelta(minutes=60), fetch=fetch, pause=0)
        self.assertEqual(len(calls), 2)

    def test_existing_values_are_never_overwritten(self):
        rec = dict(ISSUE, registrar="KFin Technologies", sub=3.3, subs={"retail": 2.0})
        _, _, patches = E.refresh_enrichment({}, [rec], NOW, fetch=lambda u: PAGE, pause=0)
        p = patches["acme"]
        self.assertNotIn("registrar", p)
        self.assertNotIn("sub", p)
        self.assertEqual(p["subs"], {"retail": 2.0, "qib": 5.5, "nii": 20.25})

    def test_failures_keep_old_data_and_are_reported(self):
        old = {"acme": {"registrar": "X Ltd", "source": "IPO Watch", "url": ISSUE["url"], "fetchedAt": (NOW - dt.timedelta(days=2)).isoformat()}}
        def boom(u):
            raise OSError("blocked")
        enr, st, _ = E.refresh_enrichment(old, [dict(ISSUE)], NOW, fetch=boom, pause=0)
        self.assertFalse(st[0]["ok"])
        self.assertEqual(enr["acme"]["registrar"], "X Ltd")
        _, st, _ = E.refresh_enrichment({}, [dict(ISSUE)], NOW, fetch=lambda u: "<p>nothing</p>", pause=0)
        self.assertIn("no known table layout", st[0]["error"])

    def test_robots_and_host_limits(self):
        _, st, _ = E.refresh_enrichment({}, [dict(ISSUE)], NOW, fetch=lambda u: PAGE, allowed=lambda u: False, pause=0)
        self.assertIn("robots", st[0]["error"])
        other = dict(ISSUE, url="https://example.com/x")
        _, st, _ = E.refresh_enrichment({}, [other], NOW, fetch=lambda u: PAGE, pause=0)
        self.assertEqual(st, [])

    def test_page_cap_and_listed_skip(self):
        recs = [dict(ISSUE, id=f"i{k}", url=f"https://ipowatch.in/i{k}/") for k in range(10)]
        calls = []
        E.refresh_enrichment({}, recs, NOW, fetch=lambda u: (calls.append(u), PAGE)[1], pause=0)
        self.assertEqual(len(calls), E.MAX_PAGES_PER_RUN)
        listed = dict(ISSUE, open="2026-11-01", close="2026-11-04", list="2026-11-09")
        _, st, _ = E.refresh_enrichment({}, [listed], NOW, fetch=lambda u: PAGE, pause=0)
        self.assertEqual(st, [])


if __name__ == "__main__":
    unittest.main()
