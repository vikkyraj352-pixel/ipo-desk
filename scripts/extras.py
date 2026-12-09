"""Extras for IPO Desk: news feed, listing-price metrics, archive of listed issues, details-file checks.

Everything here is optional. Each part fails on its own and is reported; none of it can block the GMP refresh.
No figure is ever estimated: a value is stored only when a source returned it.
"""
from __future__ import annotations

import datetime as dt
import email.utils
import html
import json
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

UA = "IPODeskBot/1.0 (personal IPO tracker; low-frequency, respects robots.txt)"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
NEWS_MIN_GAP_MIN = 55  # news is fetched at most this often, whatever the schedule
NEWS_KEEP_DAYS = 30
NEWS_CAP = 150


def http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/json, */*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------------------------------------------------------------- news
TAGS = [
    ("SEBI", r"\bSEBI\b"),
    ("DRHP/RHP", r"\b(DRHP|RHP|red herring|prospectus)\b"),
    ("Subscription", r"subscri"),
    ("Allotment", r"allot"),
    ("Listing", r"\blist(ing|s|ed)\b"),
    ("GMP", r"\bGMP\b|grey market"),
    ("Announcement", r"price band|anchor|opens? (on|for)|IPO (to|set|launch)|files? (for|papers)"),
]


def tag_title(title):
    return [name for name, rx in TAGS if re.search(rx, title, re.I)]


def norm_title(t):
    return re.sub(r"[^a-z0-9]+", "", (t or "").lower())


def _date_iso(text):
    text = (text or "").strip()
    if not text:
        return None
    try:
        d = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        try:
            d = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(IST).isoformat(timespec="minutes")


def parse_feed(xml_bytes, kind):
    """Parse an RSS (Google News) or Atom (Reddit) feed into [{title, source, url, date, kind}]."""
    root = ET.fromstring(xml_bytes)
    out = []
    if root.tag.endswith("feed"):
        ns = root.tag[: root.tag.index("}") + 1] if root.tag.startswith("{") else ""
        for e in root.findall(f"{ns}entry"):
            link = e.find(f"{ns}link")
            title = html.unescape((e.findtext(f"{ns}title") or "").strip())
            url = link.get("href") if link is not None else None
            if title and url:
                out.append({"title": title, "source": "Reddit", "url": url, "date": _date_iso(e.findtext(f"{ns}updated") or e.findtext(f"{ns}published")), "kind": kind})
        return out
    for it in root.iter("item"):
        title = html.unescape((it.findtext("title") or "").strip())
        url = (it.findtext("link") or "").strip()
        src_el = it.find("source")
        source = (src_el.text or "").strip() if src_el is not None and src_el.text else ""
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3].rstrip()
        if title and url.startswith("http"):
            out.append({"title": title, "source": source or "News", "url": url, "date": _date_iso(it.findtext("pubDate")), "kind": kind})
    return out


def match_ids(title, issues):
    """issues = [(id, name)]. An issue matches when its cleaned name appears in the headline."""
    low = re.sub(r"[^a-z0-9 ]+", " ", title.lower())
    low = re.sub(r"\s+", " ", low)
    ids = []
    for iid, name in issues:
        base = re.sub(r"\([^)]*\)", " ", name.lower())
        base = re.sub(r"\b(ltd|limited|pvt|private|india|the)\b", " ", base)
        base = re.sub(r"[^a-z0-9 ]+", " ", base)
        base = re.sub(r"\s+", " ", base).strip()
        if len(base) >= 5 and re.search(rf"\b{re.escape(base)}\b", low):
            ids.append(iid)
    return ids


def merge_news(prev, fresh, issues, now):
    seen, items = set(), []
    for it in list(fresh) + list(prev):  # fresh first so refreshed copies win
        k = norm_title(it["title"])
        if not k or k in seen or not it.get("date"):
            continue
        seen.add(k)
        it = dict(it)
        it["ids"] = match_ids(it["title"], issues)
        it["tags"] = tag_title(it["title"])
        items.append(it)
    cutoff = (now - dt.timedelta(days=NEWS_KEEP_DAYS)).isoformat(timespec="minutes")
    items = [i for i in items if i["date"] >= cutoff]
    items.sort(key=lambda i: i["date"], reverse=True)
    return items[:NEWS_CAP]


def active_issues(recs, today):
    out = []
    for r in recs:
        ref = r.get("list") or r.get("close") or r.get("open")
        if ref is None or (today - dt.date.fromisoformat(ref)).days <= 7:
            out.append((r["id"], r["name"]))
    return out[:12]


def gnews(q):
    return "https://news.google.com/rss/search?q=" + urllib.parse.quote(q) + "&hl=en-IN&gl=IN&ceid=IN:en"


def news_feeds(issues):
    feeds = [("Google News: IPO market", gnews("IPO GMP India mainboard when:7d"), "news"),
             ("Google News: SEBI and RHP", gnews("SEBI IPO RHP DRHP India when:7d"), "news"),
             ("Reddit r/IndiaInvestments", "https://www.reddit.com/r/IndiaInvestments/search.rss?q=IPO&restrict_sr=on&sort=new&t=week", "discussion"),
             ("Reddit r/IndianStockMarket", "https://www.reddit.com/r/IndianStockMarket/search.rss?q=IPO&restrict_sr=on&sort=new&t=week", "discussion")]
    for iid, name in issues:
        base = re.sub(r"\([^)]*\)", "", name).strip()
        feeds.append((f"Google News: {base}", gnews(f'"{base}" IPO when:14d'), "news"))
    return feeds


def refresh_news(prev, recs, now, fetch=http_get, force=False):
    """Returns (news_dict, status_list). Skips the network when the last fetch is recent."""
    prev = prev if isinstance(prev, dict) else {}
    last = prev.get("fetchedAt")
    if last and not force:
        try:
            if (now - dt.datetime.fromisoformat(last)).total_seconds() < NEWS_MIN_GAP_MIN * 60:
                return prev, []
        except ValueError:
            pass
    issues = active_issues(recs, now.date())
    fresh, status = [], []
    for name, url, kind in news_feeds(issues):
        try:
            got = parse_feed(fetch(url), kind)
            fresh += got
            status.append({"name": name, "ok": True, "count": len(got)})
        except Exception as e:  # noqa: BLE001
            status.append({"name": name, "ok": False, "count": 0, "error": f"{type(e).__name__}: {e}"[:160]})
    if not any(s["ok"] for s in status):
        return prev, status  # keep what we have
    items = merge_news(prev.get("items", []), fresh, [(r["id"], r["name"]) for r in recs], now)
    return {"fetchedAt": now.isoformat(timespec="seconds"), "items": items}, status


# ---------------------------------------------------------------- listing prices (Yahoo Finance chart API, unofficial)
def parse_yahoo(raw):
    js = json.loads(raw)
    res = js["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    rows = []
    for t, o, c in zip(res.get("timestamp") or [], q.get("open") or [], q.get("close") or []):
        if o is None or c is None:
            continue
        rows.append((dt.datetime.fromtimestamp(t, IST).date(), float(o), float(c)))
    return rows


def price_metrics(rows, list_date, issue_price):
    """Listing price = open of the listing-day session. Performance = close N days after listing vs issue price."""
    rows = sorted(r for r in rows if r[0] >= list_date)
    if not rows or (rows[0][0] - list_date).days > 3:
        return {}
    out = {"listPrice": round(rows[0][1], 2), "cmp": round(rows[-1][2], 2), "cmpAt": rows[-1][0].isoformat()}
    if issue_price:
        perf = {}
        for key, days in (("w1", 7), ("m1", 30), ("m3", 90), ("y1", 365)):
            target = list_date + dt.timedelta(days=days)
            if rows[-1][0] < target:
                continue
            close = [r for r in rows if r[0] <= target][-1][2]
            perf[key] = round((close / issue_price - 1) * 100, 2)
        out["perf"] = perf
    out["priceSource"] = "Yahoo Finance (unofficial)"
    return out


def last_trading_day(now):
    d = now.date()
    if now.hour < 16:
        d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def refresh_prices(records, now, fetch=http_get):
    """Fill listing price / market price / performance for records that have a `symbol` (set it in overrides.json)."""
    status, cache = [], {}
    need = last_trading_day(now)
    changed = False
    for r in records:
        sym, ld = r.get("symbol"), r.get("list")
        if not sym or not ld or ld > now.date().isoformat():
            continue
        if r.get("cmpAt") and dt.date.fromisoformat(r["cmpAt"]) >= need:
            continue
        try:
            if sym not in cache:
                cache[sym] = parse_yahoo(fetch(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=2y&interval=1d"))
            m = price_metrics(cache[sym], dt.date.fromisoformat(ld), r.get("high"))
            if not m:
                raise ValueError("no price rows on or after the listing date")
            if any(r.get(k) != v for k, v in m.items()):
                r.update(m)
                changed = True
            status.append({"name": f"Prices: {sym}", "ok": True, "count": 1})
        except Exception as e:  # noqa: BLE001
            status.append({"name": f"Prices: {sym}", "ok": False, "count": 0, "error": f"{type(e).__name__}: {e}"[:160]})
    return changed, status


# ---------------------------------------------------------------- archive of listed issues
def archive_listed(archive, recs, today):
    """Copy every issue whose listing day has passed into the permanent archive. Returns True when archive changed."""
    changed = False
    for r in recs:
        if not r.get("list") or r["list"] >= today.isoformat():
            continue
        cur = archive.get(r["id"], {})
        new = {**cur, **{k: v for k, v in r.items() if v is not None}}
        if "gmpPreList" not in new and r.get("gmp") is not None:
            new["gmpPreList"] = r["gmp"]  # last quote seen before the issue left the tracker pages
        if new != cur:
            archive[r["id"]] = new
            changed = True
    return changed


# ---------------------------------------------------------------- details files (hand-entered from the RHP)
NUM_ARRAYS = ("revenue", "ebitda", "pat", "eps", "roe", "roce", "debtEquity", "netWorth", "totalDebt", "cash")
VAL_NUMS = ("eps", "bookValuePerShare", "sharesPostIssue", "ebitda", "netDebt")


def _num(x):
    return x is None or (isinstance(x, (int, float)) and not isinstance(x, bool))


def validate_details(d):
    errs = []
    if not isinstance(d, dict):
        return ["file is not a JSON object"]
    f = d.get("financials")
    if f is not None:
        years = f.get("years")
        if not isinstance(years, list) or not years or not all(isinstance(y, str) for y in years):
            errs.append("financials.years must be a non-empty list of strings")
        else:
            for k in NUM_ARRAYS:
                if k in f:
                    v = f[k]
                    if not isinstance(v, list) or len(v) != len(years) or not all(_num(x) for x in v):
                        errs.append(f"financials.{k} must be a list of {len(years)} numbers or nulls")
    v = d.get("valuation")
    if v is not None:
        for k in VAL_NUMS:
            if k in v and not _num(v[k]):
                errs.append(f"valuation.{k} must be a number or null")
        for p in v.get("peers", []):
            if not isinstance(p, dict) or not isinstance(p.get("name"), str):
                errs.append("valuation.peers entries need a name")
            else:
                for k in ("pe", "pb", "evEbitda"):
                    if k in p and not _num(p[k]):
                        errs.append(f"peer {p['name']}: {k} must be a number or null")
    for s in d.get("sources", []):
        if not (isinstance(s, dict) and isinstance(s.get("label"), str) and str(s.get("url", "")).startswith("http")):
            errs.append("each source needs a label and an http(s) url")
    pc = d.get("prosCons", {}).get("disclosed", {})
    for k in ("strengths", "risks", "advantages", "proceeds", "litigation"):
        if k in pc and not (isinstance(pc[k], list) and all(isinstance(x, str) for x in pc[k])):
            errs.append(f"prosCons.disclosed.{k} must be a list of strings")
    sc = d.get("scorecard", {})
    for k, v in sc.items():
        if not isinstance(v, dict) or (v.get("score") is not None and not (isinstance(v["score"], (int, float)) and 0 <= v["score"] <= 10)):
            errs.append(f"scorecard.{k}.score must be 0 to 10")
    return errs


def write_details_index(root):
    d = Path(root) / "details"
    d.mkdir(exist_ok=True)
    ids = sorted(p.stem for p in d.glob("*.json") if not p.stem.startswith("_") and p.stem != "index")
    path = d / "index.json"
    text = json.dumps({"ids": ids}, indent=1) + "\n"
    if not path.exists() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8")
        return True
    return False
