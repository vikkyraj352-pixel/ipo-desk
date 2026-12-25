#!/usr/bin/env python3
"""Refresh data.json with mainboard IPO details and GMP strictly from IPOGyani.

Run locally:   python scripts/update.py
Offline test:  python scripts/update.py --from-dir DIR --data /tmp/data.json --status-out /tmp/status.json
               (DIR holds ipogyani.html, nifty.html, ipowatch.html, subs.html saved from the rendered pages)

Design rules:
- GMP is taken EXCLUSIVELY from IPOGyani. Any other source's GMP is ignored and stripped.
- Every source is optional. A failing source is reported in status.json and the
  previous values are kept; nothing is overwritten with blanks.
- robots.txt is checked before each page is loaded. A disallowed page is skipped.
- The script exits 1 only when no source could be read at all.
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from pathlib import Path

from bs4 import BeautifulSoup

import enrich as E
import extras as X

ROOT = Path(__file__).resolve().parent.parent
UA = "IPODeskBot/1.0 (personal IPO tracker; low-frequency, respects robots.txt)"
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# Order matters: sources that create records come first, subscription last.
SOURCES = [
    {"name": "IPOGyani", "kind": "ipogyani", "url": "https://ipogyani.com/", "pages": 1, "optional": True},
    {"name": "Nifty Trader", "kind": "nifty", "url": "https://www.niftytrader.in/ipo/gmp/mainboard", "pages": 2},
    {"name": "IPO Watch", "kind": "ipowatch", "url": "https://ipowatch.in/ipo-grey-market-premium-latest-ipo-gmp/", "pages": 2},
    {"name": "IPO Watch subscription", "kind": "subs", "url": "https://ipowatch.in/ipo-subscription-status-today/", "pages": 1, "optional": True},
    {"name": "Chittorgarh subscription", "kind": "subs", "url": "https://www.chittorgarh.com/report/ipo-subscription-status-live-bidding-data-bse-nse/21/", "pages": 1, "optional": True},
    {"name": "InvestorGain subscription", "kind": "subs", "url": "https://www.investorgain.com/report/ipo-subscription-live/333/all/", "pages": 1, "optional": True},
]
GMP_PRIORITY = ["IPOGyani"]
DETAIL_FIELDS = ("open", "close", "allot", "list", "low", "high", "lot", "size", "url", "listingPrice", "listPrice")
MON = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}


# ---------------------------------------------------------------- parsing helpers
def num(text):
    m = re.search(r"\d[\d,]*\.?\d*", str(text or ""))
    if not m:
        return None
    try:
        return float(m.group().replace(",", ""))
    except ValueError:
        return None


def to_int(text):
    v = num(text)
    return int(v) if v is not None else None


def parse_gmp(text):
    t = (text or "").strip()
    v = num(t)
    if v is None:
        return None
    if re.search(r"[-−]\s*₹?\s*\d", t):
        v = -abs(v)
    return v


def parse_band(text):
    vals = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*\.?\d*", text or "")]
    if not vals:
        return None, None
    return vals[0], vals[-1]


def parse_full_date(text):
    m = re.search(r"(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})", text or "")
    if not m or m.group(2).lower() not in MON:
        return None
    try:
        return dt.date(int(m.group(3)), MON[m.group(2).lower()], int(m.group(1))).isoformat()
    except ValueError:
        return None


def infer_date(day, month, today):
    best = None
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            d = dt.date(year, month, day)
        except ValueError:
            continue
        if best is None or abs((d - today).days) < abs((best - today).days):
            best = d
    return best


def parse_short_range(text, today):
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if not s:
        return None, None
    # Pattern A: "18 - 22 Dec" or "18 to 22 Dec 2026" (shared month at the end)
    m_shared = re.search(r"(\d{1,2})\s*(?:-|–|—|to)\s*(\d{1,2})\s+([A-Za-z]{3})[a-z]*(?:\s+(\d{4}))?", s, re.I)
    if m_shared and m_shared.group(3).lower() in MON:
        d1, d2 = int(m_shared.group(1)), int(m_shared.group(2))
        mon = MON[m_shared.group(3).lower()]
        yr = int(m_shared.group(4)) if m_shared.group(4) else None
        if yr:
            try:
                return dt.date(yr, mon, d1).isoformat(), dt.date(yr, mon, d2).isoformat()
            except ValueError:
                pass
        a, b = infer_date(d1, mon, today), infer_date(d2, mon, today)
        if a and b:
            return a.isoformat(), b.isoformat()
    # Pattern B: "18 Dec - 22 Dec" or "29 Dec - 2 Jan" (separate months)
    parts = []
    for d, m in re.findall(r"(\d{1,2})\s+([A-Za-z]{3})", s):
        ml = m.lower()
        if ml in MON:
            item = (int(d), MON[ml])
            if not parts or parts[-1] != item:
                parts.append(item)
    if len(parts) >= 2:
        a, b = (infer_date(d, m, today) for d, m in parts[:2])
        if a and b:
            return a.isoformat(), b.isoformat()
    return None, None


def clean_name(text):
    s = re.sub(r"\s+", " ", text or "").strip()
    s = re.sub(r"\s+logo$", "", s, flags=re.I).strip()
    return re.sub(r"\s+IPO$", "", s, flags=re.I).strip()


SME_RE = re.compile(r"\bSME\b|\bEmerge\b|\bSME\s*platform\b", re.I)


def is_sme(*texts):
    """True when any text marks the issue as an SME (NSE Emerge / BSE SME) listing. The site covers mainboard only."""
    return any(SME_RE.search(t or "") for t in texts)


ALIASES = {
    "oyo": "oravelstays",
    "oyomainboard": "oravelstays",
    "oravelstaysoyo": "oravelstays",
}


def norm_key(name):
    s = (name or "").lower()
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"\([^()]*\)", " ", s)
    s = re.sub(r"\b(ipo|limited|ltd|pvt|private|the|mainboard)\b", " ", s)
    k = re.sub(r"[^a-z0-9]+", "", s)
    return ALIASES.get(k, k)


def match_key(key, known):
    known = list(known)
    if key in known:
        return key
    for k in known:
        if len(key) >= 8 and len(k) >= 8 and (k.startswith(key) or key.startswith(k)):
            return k
    close = difflib.get_close_matches(key, known, n=1, cutoff=0.92)
    return close[0] if close else None


def extract_tables(html):
    soup = BeautifulSoup(html, "html.parser")
    tables = []
    for t in soup.find_all("table"):
        rows = []
        for tr in t.find_all("tr"):
            cells = tr.find_all(["th", "td"])
            if not cells:
                continue
            row = []
            for c in cells:
                a = c.find("a", href=True)
                row.append({"text": c.get_text(" ", strip=True), "href": a["href"] if a else None})
            rows.append(row)
        if len(rows) < 2:
            continue
        headers = [c["text"] for c in rows[0]]
        body = [r for r in rows[1:] if len(r) == len(headers) and [c["text"] for c in r] != headers]
        tables.append({"headers": headers, "rows": body})
    return tables


def idx(headers, includes, excludes=()):
    for i, h in enumerate(headers):
        h = h.lower()
        if any(x in h for x in includes) and not any(x in h for x in excludes):
            return i
    return None


# ---------------------------------------------------------------- source parsers
def _parse_ipogyani_card(card, today):
    txt = re.sub(r"\s+", " ", card.get_text(" ", strip=True))
    if "Mainboard" not in txt or is_sme(txt):
        return None
    if "Price Band" not in txt or "GMP" not in txt:
        return None

    # Prefer heading or logo alt text for the company name
    name = None
    for tag in card.find_all(["h2", "h3", "h4"]):
        cand = clean_name(tag.get_text(" ", strip=True))
        if cand and len(cand) <= 80 and "GMP" not in cand and "Price Band" not in cand:
            name = cand
            break
    if not name:
        img = card.find("img", alt=True)
        if img and img["alt"].strip():
            name = clean_name(img["alt"])
    if not name:
        name_m = re.match(r"^(.+?)(?:\s+logo\b|\s+\d{1,2}\s+[A-Za-z]{3}\s*[-–]|\s+Mainboard\b)", txt, re.I)
        if name_m:
            name = clean_name(name_m.group(1))
    if not name or len(name) > 80:
        return None

    key = norm_key(name)
    opn, cls = parse_short_range(txt, today)

    band_m = re.search(
        r"Price Band\s*(?:Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)(?:\s*[-–]\s*(?:Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?))?",
        txt, re.I,
    )
    low = float(band_m.group(1).replace(",", "")) if band_m else None
    high = float(band_m.group(2).replace(",", "")) if (band_m and band_m.group(2)) else low

    lot_m = re.search(r"Lot:\s*([\d,]+)", txt, re.I)
    lot = int(lot_m.group(1).replace(",", "")) if lot_m else None

    size_m = re.search(r"Issue Size\s*(?:Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)\s*Cr", txt, re.I)
    size = float(size_m.group(1).replace(",", "")) if size_m else None

    sub_m = re.search(r"Subscription\s*([\d,]+(?:\.\d+)?)x", txt, re.I)
    sub = float(sub_m.group(1).replace(",", "")) if sub_m else None

    # Flexible GMP regex: "GMP: +5.2% +Rs 5.47", "GMP: 0% Rs 0", "GMP: -2% -₹5", etc.
    gmp_m = re.search(r"GMP\s*:?\s*[-+]?[\d.]+\s*%\s*([-+]?)\s*(?:Rs\.?|₹)\s*([\d,]+(?:\.\d+)?)", txt, re.I)
    gmp_val = None
    if gmp_m:
        gmp_val = float(gmp_m.group(2).replace(",", ""))
        if gmp_m.group(1) == "-":
            gmp_val = -abs(gmp_val)

    href = None
    for a in card.find_all("a", href=True):
        if "View Analysis" in a.get_text(" ", strip=True) or "/ipo/" in a["href"]:
            href = urllib.parse.urljoin("https://ipogyani.com", a["href"])
            break

    rec = {
        "name": name, "key": key,
        "open": opn, "close": cls,
        "low": low, "high": high,
        "lot": lot, "size": size,
        "url": href,
    }
    if sub is not None:
        rec["sub"] = sub
    if gmp_val is not None:
        rec["gmpSource"] = ("IPOGyani", gmp_val)
    return rec


def parse_ipogyani(pages, today):
    """IPOGyani homepage: card layout for active/upcoming mainboard IPOs + table for recently listed."""
    out = []
    seen_keys = set()

    for html in pages:
        soup = BeautifulSoup(html, "html.parser")

        # 1. Anchor on every "View Analysis" link/button and walk up to its card container
        anchors = [
            a for a in soup.find_all("a", href=True)
            if "view analysis" in a.get_text(" ", strip=True).lower() or "/ipo/" in a["href"]
        ]
        for a in anchors:
            card = a
            for _ in range(8):
                parent = card.parent
                if parent is None:
                    break
                ptxt = parent.get_text(" ", strip=True)
                if ptxt.count("Price Band") > 1:
                    break
                card = parent
                if "Price Band" in ptxt and "GMP" in ptxt:
                    break
            rec = _parse_ipogyani_card(card, today)
            if rec and rec["key"] not in seen_keys:
                out.append(rec)
                seen_keys.add(rec["key"])

        # 2. Recently Listed IPOs table (captures issue price & actual listing price)
        for t in extract_tables(html):
            h = t["headers"]
            ni = idx(h, ("ipo name", "company"))
            li = idx(h, ("list price",))
            ii = idx(h, ("issue price",))
            if None in (ni, li, ii):
                continue
            for r in t["rows"]:
                raw_name = clean_name(r[ni]["text"])
                raw_name = re.sub(r"^[A-Z]{2}\s+", "", raw_name).strip()
                if not raw_name or is_sme(raw_name):
                    continue
                ip = num(r[ii]["text"])
                lp = num(r[li]["text"])
                if lp is not None:
                    out.append({
                        "name": raw_name,
                        "key": norm_key(raw_name),
                        "high": ip,
                        "listingPrice": lp,
                        "listPrice": lp,
                    })
    return out


def parse_nifty(pages, today):
    """Nifty Trader mainboard table: details only (GMP ignored)."""
    out = []
    for html in pages:
        for t in extract_tables(html):
            h = t["headers"]
            ci, li, oi = idx(h, ("company",)), idx(h, ("lot",)), idx(h, ("open",))
            if None in (ci, li, oi):
                continue
            si = idx(h, ("issue size", "issue price", "size"))
            xi, ai, ei = idx(h, ("close",)), idx(h, ("allot",)), idx(h, ("listing",), ("est",))

            def cell(r, i):
                return r[i]["text"] if i is not None else ""

            for r in t["rows"]:
                name = clean_name(r[ci]["text"])
                if not name or is_sme(*(c["text"] for c in r)):
                    continue
                size_txt = cell(r, si)
                opn = parse_full_date(cell(r, oi))
                cls = parse_full_date(cell(r, xi))
                if not cls and oi is not None:
                    o2, c2 = parse_short_range(cell(r, oi), today)
                    if c2:
                        opn = opn or o2
                        cls = c2
                out.append({
                    "name": name, "key": norm_key(name),
                    "open": opn, "close": cls,
                    "allot": parse_full_date(cell(r, ai)), "list": parse_full_date(cell(r, ei)),
                    "lot": to_int(cell(r, li)),
                    "size": num(size_txt) if "cr" in size_txt.lower() else None,
                })
    return out


def parse_ipowatch(pages, today):
    """IPO Watch table: price band, dates without a year, link to details (GMP ignored)."""
    out = []
    for html in pages:
        for t in extract_tables(html):
            h = t["headers"]
            ni, ti = idx(h, ("ipo name",)), idx(h, ("type",))
            bi, di = idx(h, ("price band",)), idx(h, ("date",), ("updated",))
            if None in (ni, ti, bi, di):
                continue
            for r in t["rows"]:
                if "mainboard" not in r[ti]["text"].lower():
                    continue
                name = clean_name(r[ni]["text"])
                if not name or is_sme(name, r[ti]["text"]):
                    continue
                low, high = parse_band(r[bi]["text"])
                opn, cls = parse_short_range(r[di]["text"], today)
                href = r[ni]["href"]
                out.append({
                    "name": name, "key": norm_key(name), "low": low, "high": high, "open": opn, "close": cls,
                    "url": urllib.parse.urljoin("https://ipowatch.in", href) if href else None,
                })
    return out


def parse_subs(pages, today):
    """Any table with QIB and Retail columns: subscription multiples by category."""
    out = []
    for html in pages:
        for t in extract_tables(html):
            h = t["headers"]
            qi, ri = idx(h, ("qib",)), idx(h, ("retail", "rii"))
            if qi is None or ri is None:
                continue
            ni = idx(h, ("company", "ipo", "name"))
            ni = 0 if ni is None else ni
            ti = idx(h, ("total", "overall"))
            hi = idx(h, ("nii", "hni", "non-inst"), ("bnii", "snii", "big", "small"))
            bi = idx(h, ("bnii", "big nii", "above 10"))
            si = idx(h, ("snii", "small nii", "below 10"))
            ei = idx(h, ("emp",))
            shi = idx(h, ("shareholder", "sh"))

            for r in t["rows"]:
                if is_sme(*(c["text"] for c in r)):
                    continue
                name = clean_name(r[ni]["text"])
                if not name:
                    continue
                subs = {
                    "qib": num(r[qi]["text"]),
                    "retail": num(r[ri]["text"]),
                    "nii": num(r[hi]["text"]) if hi is not None else None,
                    "bnii": num(r[bi]["text"]) if bi is not None else None,
                    "snii": num(r[si]["text"]) if si is not None else None,
                    "employee": num(r[ei]["text"]) if ei is not None else None,
                    "shareholder": num(r[shi]["text"]) if shi is not None else None,
                }
                subs = {k: v for k, v in subs.items() if v is not None}
                total = num(r[ti]["text"]) if ti is not None else None
                if total is None and not subs:
                    continue
                out.append({"name": name, "key": norm_key(name), "sub": total, "subs": subs})
    return out


PARSERS = {"ipogyani": parse_ipogyani, "nifty": parse_nifty, "ipowatch": parse_ipowatch, "subs": parse_subs}


# ---------------------------------------------------------------- fetching
def robots_ok(url):
    p = urllib.parse.urlsplit(url)
    robots_url = f"{p.scheme}://{p.netloc}/robots.txt"
    rp = urllib.robotparser.RobotFileParser()
    try:
        with urllib.request.urlopen(urllib.request.Request(robots_url, headers={"User-Agent": UA}), timeout=20) as r:
            rp.parse(r.read().decode("utf-8", "replace").splitlines())
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return True
        raise RuntimeError(f"robots.txt returned HTTP {e.code}")
    return rp.can_fetch(UA, url)


def fetch_rendered(url, pages=1, wait_selector="table tbody tr"):
    """Load the page in headless Chromium (tables/cards are filled in by JavaScript)."""
    from playwright.sync_api import sync_playwright  # imported late so tests do not need it

    out = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_context(user_agent=BROWSER_UA).new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_selector(wait_selector, timeout=30000)
        except Exception:
            pass
        page.wait_for_timeout(1500)
        out.append(page.content())
        for _ in range(pages - 1):
            nxt = page.locator("button, a").filter(has_text=re.compile(r"^\s*Next")).first
            if nxt.count() == 0 or not nxt.is_enabled():
                break
            nxt.click()
            page.wait_for_timeout(1500)
            out.append(page.content())
        browser.close()
    return out


def get_pages(src, from_dir):
    if from_dir:
        path = Path(from_dir) / f"{src['kind']}.html"
        if not path.exists():
            raise FileNotFoundError(path.name)
        return [path.read_text(encoding="utf-8")]
    if not robots_ok(src["url"]):
        raise PermissionError("robots.txt disallows this page")
    wait_sel = "text=Price Band" if src["kind"] == "ipogyani" else "table tbody tr"
    return fetch_rendered(src["url"], src.get("pages", 1), wait_selector=wait_sel)


# ---------------------------------------------------------------- merging
def pick_gmp(quotes):
    """Return GMP strictly from IPOGyani."""
    return quotes.get("IPOGyani")


def merge(existing, batches, today):
    recs = {r["id"]: dict(r) for r in existing}
    seen = set()
    for source, rows, creates in batches:
        for r in rows:
            k = match_key(r["key"], recs.keys())
            if k is None:
                if not creates:
                    continue
                k = r["key"]
                recs[k] = {"id": k, "name": r["name"]}
            cur = recs[k]
            seen.add(k)
            for f in DETAIL_FIELDS:
                if r.get(f) is not None:
                    cur[f] = r[f]
            if r.get("allot") or r.get("list"):
                cur.pop("datesEst", None)
            if "gmpSource" in r:
                s, v = r["gmpSource"]
                if s == "IPOGyani":
                    q = dict(cur.get("gmpSources") or {})
                    if v is None:
                        q.pop("IPOGyani", None)
                    else:
                        q["IPOGyani"] = v
                    cur["gmpSources"] = q
            if r.get("sub") is not None or r.get("subs"):
                if r.get("sub") is not None:
                    cur["sub"] = r["sub"]
                cur["subNote"] = f"From {source}"
                if r.get("subs"):
                    merged_subs = dict(cur.get("subs") or {})
                    merged_subs.update(r["subs"])
                    cur["subs"] = merged_subs
    for k in seen:
        recs[k]["lastSeen"] = today.isoformat()
    for cur in recs.values():
        # Strip any legacy non-IPOGyani GMP quotes
        q = {k: v for k, v in (cur.get("gmpSources") or {}).items() if k == "IPOGyani"}
        cur["gmpSources"] = q
        cur["gmp"] = pick_gmp(q)
    return list(recs.values())


def prune(recs, today):
    keep = []
    for r in recs:
        ref = r.get("list") or r.get("close") or r.get("open")
        if ref:
            if (today - dt.date.fromisoformat(ref)).days > 30:
                continue
        elif r.get("lastSeen") and (today - dt.date.fromisoformat(r["lastSeen"])).days > 21:
            continue
        keep.append(r)
    return keep


def apply_overrides(recs, overrides):
    for r in recs:
        for key in (r["id"], r["name"]):
            if key in overrides:
                r.update(overrides[key])
    return recs


def update_listing_gains(recs, today):
    """Compute and store listingGain (₹) and listingGainPct (%) on or after listing day."""
    changed = False
    today_iso = today.isoformat()
    for r in recs:
        list_date = r.get("list")
        lp = r.get("listingPrice") if r.get("listingPrice") is not None else r.get("listPrice")
        issue_price = r.get("high") or r.get("low") or r.get("issuePrice")
        if not list_date or list_date > today_iso:
            continue
        if lp is None or issue_price is None or float(issue_price) <= 0:
            continue
        gain = round(float(lp) - float(issue_price), 2)
        gain_pct = round(((float(lp) - float(issue_price)) / float(issue_price)) * 100, 2)
        if r.get("listingGain") != gain or r.get("listingGainPct") != gain_pct:
            r["listingGain"] = gain
            r["listingGainPct"] = gain_pct
            changed = True
    return changed


def tidy(v):
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, dict):
        return {k: tidy(x) for k, x in v.items()}
    if isinstance(v, list):
        return [tidy(x) for x in v]
    return v


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def dump(path, obj):
    Path(path).write_text(json.dumps(obj, indent=1, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- GMP history
HISTORY_CAP = 800  # points kept per issue


def update_history(history, recs, now):
    """Append a point whenever an issue's GMP (or any tracker's quote) changes."""
    changed = False
    book = history.setdefault("gmp", {})
    subs = history.setdefault("sub", {})
    stamp = now.isoformat(timespec="minutes")
    for r in recs:
        if r.get("sub") is not None:
            spts = subs.setdefault(r["id"], [])
            cats = dict(sorted((r.get("subs") or {}).items()))
            if not spts or spts[-1][1] != r["sub"] or spts[-1][2] != cats:
                spts.append([stamp, r["sub"], cats])
                del spts[:-HISTORY_CAP]
                changed = True
        if r.get("gmp") is None:
            continue
        quotes = dict(sorted((r.get("gmpSources") or {}).items()))
        pts = book.setdefault(r["id"], [])
        if pts and pts[-1][1] == r["gmp"] and pts[-1][2] == quotes:
            continue
        pts.append([stamp, r["gmp"], quotes])
        del pts[:-HISTORY_CAP]
        changed = True
    return changed


# ---------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default=str(ROOT / "data.json"))
    ap.add_argument("--status-out", default=str(ROOT / "status.json"))
    ap.add_argument("--overrides", default=str(ROOT / "overrides.json"))
    ap.add_argument("--history", default=str(ROOT / "history.json"))
    ap.add_argument("--archive", default=str(ROOT / "archive.json"))
    ap.add_argument("--news", default=str(ROOT / "news.json"))
    ap.add_argument("--enriched", default=str(ROOT / "enriched.json"))
    ap.add_argument("--root", default=str(ROOT), help="folder that holds details/ (index is rebuilt there)")
    ap.add_argument("--from-dir", help="read ipogyani.html, nifty.html, ipowatch.html, subs.html from this folder instead of the web")
    a = ap.parse_args(argv)

    now = dt.datetime.now(IST)
    today = now.date()
    prev = load_json(a.data, {"ipos": []})
    batches, status = [], []
    for s in SOURCES:
        if a.from_dir and s["kind"] == "ipogyani" and not (Path(a.from_dir) / "ipogyani.html").exists():
            continue
        entry = {"name": s["name"], "ok": False, "count": 0, "optional": bool(s.get("optional"))}
        try:
            rows = PARSERS[s["kind"]](get_pages(s, a.from_dir), today)
            if not rows:
                raise ValueError("no matching table rows found")
            batches.append((s["name"], rows, s["kind"] != "subs"))
            entry.update(ok=True, count=len(rows))
        except Exception as e:  # noqa: BLE001 - every failure is reported, never fatal on its own
            entry["error"] = f"{type(e).__name__}: {e}"[:200]
        status.append(entry)

    dump(a.status_out, {"checkedAt": now.isoformat(timespec="seconds"), "sources": status})
    for e in status:
        print(f"{'ok ' if e['ok'] else 'FAIL'} {e['name']}: {e['count']} rows" + (f" ({e['error']})" if e.get("error") else ""))

    if not any(e["ok"] for e in status):
        print("No source could be read. data.json left unchanged.", file=sys.stderr)
        return 1

    recs = merge([r for r in prev.get("ipos", []) if not is_sme(r.get("name"))], batches, today)
    recs = [r for r in recs if not is_sme(r.get("name"))]
    extra_status = []
    enriched_prev = load_json(a.enriched, {})
    enriched = enriched_prev
    if not a.from_dir:
        verdicts = {}

        def allowed(url):
            host = urllib.parse.urlsplit(url).netloc
            if host not in verdicts:
                verdicts[host] = robots_ok(url)
            return verdicts[host]

        enriched, est, patches = E.refresh_enrichment(enriched_prev, recs, now, allowed=allowed)
        extra_status += est
        for r in recs:
            r.update(patches.get(r["id"], {}))
        if enriched != enriched_prev:
            dump(a.enriched, enriched)
            print(f"enriched: {len(enriched)} issues")

    ov = load_json(a.overrides, {})
    recs = apply_overrides(recs, ov)

    archive = load_json(a.archive, {})
    arch_changed = X.archive_listed(archive, recs, today)
    apply_overrides(list(archive.values()), ov)

    if not a.from_dir:
        ch1, st1 = X.refresh_prices(recs, now)
        ch2, st2 = X.refresh_prices(list(archive.values()), now)
        extra_status += st1 + st2
        arch_changed = arch_changed or ch2

    # Compute listing gains (₹ and %) on or after listing day for active & archived issues
    update_listing_gains(recs, today)
    if update_listing_gains(list(archive.values()), today):
        arch_changed = True

    recs = tidy(sorted(prune(recs, today), key=lambda r: r["id"]))
    old = tidy(sorted(prev.get("ipos", []), key=lambda r: r["id"]))
    changed = json.dumps(recs, sort_keys=True) != json.dumps(old, sort_keys=True)
    if changed:
        dump(a.data, {"updatedAt": now.isoformat(timespec="seconds"), "ipos": recs})
    if arch_changed:
        dump(a.archive, tidy(archive))
        print(f"archive: {len(archive)} listed issues")

    if not a.from_dir:
        prev_news = load_json(a.news, {})
        news, nst = X.refresh_news(prev_news, recs, now)
        extra_status += nst
        if news != prev_news:
            dump(a.news, news)
            print(f"news: {len(news.get('items', []))} items")
    if X.write_details_index(a.root):
        print("details index updated")
    if extra_status:
        for e in extra_status:
            e["optional"] = True
        dump(a.status_out, {"checkedAt": now.isoformat(timespec="seconds"), "sources": status + extra_status})
        for e in extra_status:
            print(f"{'ok ' if e['ok'] else 'FAIL'} {e['name']}: {e['count']}" + (f" ({e['error']})" if e.get("error") else ""))

    hist = load_json(a.history, {})
    if update_history(hist, recs, now):
        hist["updatedAt"] = now.isoformat(timespec="seconds")
        dump(a.history, hist)
        print("GMP history updated")
    print(f"{len(recs)} issues, data {'changed' if changed else 'unchanged'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
