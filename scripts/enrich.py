"""Fill gaps (registrar, quota, restated financials, EPS/NAV, peers, category subscription, business/pros/cons)
from each issue's IPO Watch details page.

These are THIRD-PARTY figures that IPO Watch compiles from the RHP. They are stored in enriched.json with the source and read time,
shown on the site with that label, and are always overridden by anything entered by hand in details/<id>.json.
Nothing is estimated: a field is stored only when a table cell or list section was read and parsed.
"""
from __future__ import annotations

import datetime as dt
import re
import time
import urllib.parse
import urllib.request

from bs4 import BeautifulSoup

try:
    from overview_fetch import fetch_overview_once
except ImportError:
    fetch_overview_once = None

UA = "IPODeskBot/1.0 (personal IPO tracker; low-frequency, respects robots.txt)"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
MAX_PAGES_PER_RUN = 6
PAUSE_SECONDS = 2.0
LIVE_REFRESH_MIN = 55          # subscription changes while bidding, so re-read open / awaiting issues hourly
STATIC_REFRESH_HOURS = 24      # financials rarely change; re-read once a day while the issue is active
SECTIONS = ("financials", "valuation", "offer", "registrar", "leadManagers", "subs", "business", "prosCons", "overview")


def to_num(text):
    t = (text or "").strip().replace("₹", "").replace(",", "").replace("x", "").replace("%", "").replace("−", "-")
    t = t.replace("Rs.", "").replace("Rs", "").strip()
    if t in ("", "-", "--", "—", "–", "NA", "N/A", "n/a", "NM", "nil", "Nil"):
        return None
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()")
    try:
        v = float(t)
    except ValueError:
        return None
    return -v if neg else v


def read_tables(soup):
    out = []
    for t in soup.find_all("table"):
        rows = []
        for tr in t.find_all("tr"):
            cells = tr.find_all(["th", "td"])
            if cells:
                rows.append([c.get_text(" ", strip=True) for c in cells])
        if rows:
            out.append(rows)
    return out


def _label(s):
    return re.sub(r"[^a-z0-9/ ]+", "", (s or "").lower()).strip()


def _by_label(rows):
    """Orientation A: first column holds the metric, the other columns are periods."""
    return {_label(r[0]): r[1:] for r in rows if len(r) > 1 and _label(r[0])}


def _transpose(rows):
    """Orientation B: first row holds the metrics, the first column holds the periods."""
    head = rows[0]
    return [[head[c]] + [r[c] if c < len(r) else "" for r in rows[1:]] for c in range(len(head))]


PERIOD_RX = re.compile(r"(?:^|\b)(?:fy\s*)?(?:(?:\d{1,2}(?:st|nd|rd|th)?\s+)?(mar(?:ch)?)\.?[\s,'-]*(\d{2,4})|fy[\s'-]*(\d{2,4}))", re.I)


def fy_of(label):
    """Full-year column -> fiscal-year end (e.g. '31 March 2026' -> 2026). Interim periods (June, Sept, Dec) return None."""
    m = PERIOD_RX.search(label or "")
    if not m:
        return None
    y = m.group(2) or m.group(3)
    y = int(y)
    if y < 100:
        y += 2000
    return y if 2000 <= y <= 2100 else None


def _pick(d, *names):
    for n in names:
        for k, v in d.items():
            if n in k:
                return v
    return None


def parse_financials(tables):
    for rows in tables:
        for cand in (rows, _transpose(rows) if len(rows[0]) > 2 and len(rows) > 2 else None):
            if not cand:
                continue
            lab = _by_label(cand)
            if not (_pick(lab, "total income", "revenue") and _pick(lab, "profit after tax", "pat")):
                continue
            head = next((r[1:] for r in cand if "period" in _label(r[0])), None) or cand[0][1:]
            cols = [(fy_of(h), k) for k, h in enumerate(head)]
            cols = sorted({y: k for y, k in cols if y}.items())[-3:]
            if not cols:
                continue

            def series(*names):
                v = _pick(lab, *names)
                return [to_num(v[k]) if v and k < len(v) else None for _, k in cols]

            fin = {
                "unit": "₹ crore (as shown by IPO Watch)",
                "basis": "Restated figures as published by IPO Watch from the RHP",
                "years": [f"FY{y}" for y, _ in cols],
                "revenue": series("total income", "revenue"),
                "ebitda": series("ebitda"),
                "pat": series("profit after tax", "pat"),
                "netWorth": series("net worth"),
                "totalDebt": series("total borrowing", "borrowings"),
            }
            for field, labels in (
                ("eps", ("eps", "earnings per share")),
                ("roe", ("roe", "ronw", "return on net worth", "return on equity")),
                ("roce", ("roce", "return on capital")),
                ("cash", ("cash and cash", "cash & bank", "cash and bank", "cash")),
            ):
                vals = series(*labels)
                if any(x is not None for x in vals):
                    fin[field] = vals
            if any(x is not None for k in ("revenue", "pat") for x in fin[k]):
                return fin
    return None


def parse_kpi_series(tables):
    """Extract multi-year EPS, RoNW/ROE, and ROCE from IPO Watch's KPI table when present."""
    for rows in tables:
        lab = _by_label(rows)
        if not (_pick(lab, "eps") and _pick(lab, "nav", "net asset", "ronw", "roe", "p/e")):
            continue
        head = rows[0][1:]
        cols = [(fy_of(h), k) for k, h in enumerate(head)]
        cols = sorted({y: k for y, k in cols if y}.items())
        if not cols:
            continue
        out = {}
        for field, names in (("eps", ("eps",)), ("roe", ("ronw", "roe")), ("roce", ("roce",))):
            v = _pick(lab, *names)
            if v:
                by_fy = {f"FY{y}": to_num(v[k]) for y, k in cols if k < len(v) and to_num(v[k]) is not None}
                if by_fy:
                    out[field] = by_fy
        if out:
            return out
    return {}


def parse_kpi(tables, high):
    """EPS and NAV (book value per share) for the latest full year. The P/E printed beside them is used only as a sanity check."""
    for rows in tables:
        lab = _by_label(rows)
        if not (_pick(lab, "eps") and _pick(lab, "nav", "net asset")):
            continue
        head = rows[0][1:]
        years = [(fy_of(h), k) for k, h in enumerate(head)]
        years = [(y, k) for y, k in years if y] or [(None, 0)]
        k = max(years)[1]

        def at(*names):
            v = _pick(lab, *names)
            return to_num(v[k]) if v and k < len(v) else None

        eps, nav, pe = at("eps"), at("nav", "net asset"), at("p/e", "pe ratio")
        if eps is None and nav is None:
            continue
        consistent = bool(eps and pe and high and abs(eps * pe / high - 1) < 0.05)
        return {"eps": eps, "bookValuePerShare": nav,
                "epsBasis": "As shown in IPO Watch's KPI table" + (" (its P/E matches the upper band)" if consistent else " (basis not confirmed against the upper band)"),
                "fy": f"FY{max(years)[0]}" if max(years)[0] else None}
    return None


def parse_peers(tables, own_name):
    own = re.sub(r"[^a-z0-9]", "", (own_name or "").lower())
    for rows in tables:
        head = [_label(h) for h in rows[0]]
        if not any(h.startswith("p/e") or h in ("pe", "pe ratio", "pe x") for h in head):
            continue
        ni = next((k for k, h in enumerate(head) if any(w in h for w in ("peer", "company", "name"))), 0)
        col = lambda *w: next((k for k, h in enumerate(head) if any(x in h for x in w)), None)  # noqa: E731
        pe_i = next((k for k, h in enumerate(head) if h.startswith("p/e") or h in ("pe", "pe ratio", "pe x")), None)
        eps_i, nav_i, ro_i = col("eps"), col("nav"), col("ronw", "roe")
        peers = []
        for r in rows[1:]:
            if len(r) <= max(ni, pe_i or 0):
                continue
            name = r[ni].strip()
            key = re.sub(r"[^a-z0-9]", "", name.lower())
            if not name or (own and own[:8] in key) or any(w in name.lower() for w in ("average", "median", "upper band", "lower band", "ipo")):
                continue
            g = lambda i: to_num(r[i]) if i is not None and i < len(r) else None  # noqa: E731
            p = {"name": name, "pe": g(pe_i), "pb": None, "evEbitda": None}
            for k, v in (("eps", g(eps_i)), ("nav", g(nav_i)), ("ronw", g(ro_i))):
                if v is not None:
                    p[k] = v
            peers.append(p)
        if peers:
            return peers
    return None


def parse_registrar(soup, tables):
    for rows in tables:
        for r in rows:
            if len(r) >= 2 and _label(r[0]).startswith("registrar"):
                return _clean_registrar(r[1])
    m = re.search(r"Registrar[^\n:]{0,25}[:\-]\s*([^\n]{4,90})", soup.get_text("\n"))
    return _clean_registrar(m.group(1)) if m else None


def _clean_registrar(v):
    v = re.split(r"\s(?:Phone|Tel|Email|E-?mail|Website|Contact|\+?\d)|@", v.strip())[0].strip(" ,;:-")
    return v if 4 <= len(v) <= 80 else None


def parse_offer(tables):
    for rows in tables:
        lab = _by_label(rows)
        if not (_pick(lab, "qib") and _pick(lab, "retail")):
            continue
        for key in lab:
            if "retail" in key:
                for cell in lab[key]:
                    if "%" in cell:
                        v = to_num(cell)
                        if v is not None and 0 < v <= 100:
                            return {"retailPercent": v}
    return None


def parse_leads(soup, tables):
    for rows in tables:
        for r in rows:
            if len(r) >= 2 and "lead manager" in _label(r[0]):
                names = [x.strip() for x in re.split(r"[;,\n]|\s{2,}", r[1]) if x.strip()]
                return names[:6] or None
    return None


CAT = (("qib", ("qib", "qualified")), ("nii", ("nii", "hni", "non institutional", "non-institutional")), ("retail", ("retail", "rii")),
       ("employee", ("employee",)), ("shareholder", ("shareholder",)), ("total", ("total", "overall")))


def _cat_of(label):
    low = label.lower()
    if "snii" in low or "bnii" in low or "small" in low or "big" in low:
        return None  # sub-splits of NII; only the combined NII row is used
    for key, words in CAT:
        if any(w in low for w in words):
            return key
    return None


def parse_subscription(tables):
    """Times subscribed per category. Handles 'category | times' tables and 'day | QIB | NII | Retail | Total' tables (last row)."""
    for rows in tables:
        text = " ".join(" ".join(r) for r in rows).lower()
        if "qib" not in text or "retail" not in text or not any(w in text for w in ("subscri", "times", "(x)")):
            continue
        out = {}
        head = rows[0]
        hc = [_cat_of(h) for h in head]
        if sum(1 for c in hc if c) >= 2:                       # B: categories across the top
            last = next((r for r in reversed(rows[1:]) if any(to_num(c) is not None for c in r[1:])), None)
            if last:
                for k, c in enumerate(hc):
                    if c and k < len(last) and to_num(last[k]) is not None:
                        out[c] = to_num(last[k])
        else:                                                  # A: categories down the side
            for r in rows[1:]:
                c = _cat_of(r[0]) if r else None
                vals = [to_num(x) for x in r[1:] if to_num(x) is not None]
                if c and vals and c not in out:
                    out[c] = vals[-1] if "times" in head[-1].lower() or "(x)" in head[-1].lower() or len(vals) == 1 else vals[0]
        out = {k: v for k, v in out.items() if 0 <= v < 100000}
        if len(out) >= 2:
            return out
    return None


def parse_narrative(soup):
    """Extract About/Business overview, Strengths/Pros, Risks/Cons, Promoters, and Objects of Issue from headings & lists."""
    body = soup.find("article") or soup.find("main") or soup.body
    if not body:
        return None, None
    sections = {}
    for h in body.find_all(["h2", "h3", "h4", "strong", "b"]):
        if h.name in ("strong", "b") and h.parent and h.parent.name not in ("p", "div", "li"):
            continue
        title = _label(h.get_text(" ", strip=True))
        if not title or len(title) > 90:
            continue
        bucket = None
        if any(w in title for w in ("strength", "competitive advantage", "key highlight", "positive", "pros")):
            bucket = "strengths"
        elif any(w in title for w in ("risk", "weakness", "concern", "challenge", "cons")):
            bucket = "risks"
        elif any(w in title for w in ("object of", "objects of", "use of proceed", "purpose of")):
            bucket = "proceeds"
        elif "promoter" in title:
            bucket = "promoters"
        elif any(w in title for w in ("about ", "company overview", "business overview", "overview")):
            bucket = "business"
        if not bucket or bucket in sections:
            continue
        items, paras = [], []
        anchor = h.parent if h.name in ("strong", "b") else h
        for sib in anchor.find_next_siblings():
            if sib.name in ("h2", "h3", "h4", "table"):
                break
            if sib.name in ("ul", "ol"):
                for li in sib.find_all("li", recursive=False):
                    txt = re.sub(r"\s+", " ", li.get_text(" ", strip=True)).strip()
                    if 8 <= len(txt) <= 450:
                        items.append(txt)
                if items:
                    break
            elif sib.name == "p":
                txt = re.sub(r"\s+", " ", sib.get_text(" ", strip=True)).strip()
                if len(txt) >= 25 and not txt.lower().startswith(("read also", "click here", "disclaimer")):
                    paras.append(txt)
                if len(paras) >= 2:
                    break
        if bucket in ("strengths", "risks", "proceeds"):
            vals = items or paras
            if vals:
                sections[bucket] = vals[:8]
        elif paras:
            sections[bucket] = " ".join(paras)[:900]
    biz = sections.pop("business", None)
    dis = {k: v for k, v in sections.items() if v}
    return biz, ({"disclosed": dis} if dis else None)


def parse_issue_page(html, issue):
    """Returns only the sections that could be read. `parsed` lists them for the status line."""
    soup = BeautifulSoup(html, "html.parser")
    tables = read_tables(soup)
    out = {}
    fin = parse_financials(tables)
    if fin:
        kpi_s = parse_kpi_series(tables)
        for field in ("eps", "roe", "roce"):
            if field not in fin and field in kpi_s:
                vals = [kpi_s[field].get(y) for y in fin["years"]]
                if any(x is not None for x in vals):
                    fin[field] = vals
        out["financials"] = fin
    kpi = parse_kpi(tables, issue.get("high"))
    peers = parse_peers(tables, issue.get("name"))
    if kpi or peers:
        out["valuation"] = {**(kpi or {}), **({"peers": peers} if peers else {})}
    for key, val in (("offer", parse_offer(tables)), ("registrar", parse_registrar(soup, tables)), ("leadManagers", parse_leads(soup, tables)), ("subs", parse_subscription(tables))):
        if val:
            out[key] = val
    biz, pros_cons = parse_narrative(soup)
    if biz:
        out["business"] = biz
    if pros_cons:
        out["prosCons"] = pros_cons
    return out


# ---------------------------------------------------------------- orchestration
def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def status_of(i, today):
    if not i.get("open"):
        return "pipeline"
    if today.isoformat() < i["open"]:
        return "upcoming"
    if today.isoformat() <= (i.get("close") or i["open"]):
        return "open"
    if not i.get("list") or today.isoformat() < i["list"]:
        return "awaiting"
    return "listing" if today.isoformat() == i["list"] else "listed"


def due(entry, issue, now):
    s = status_of(issue, now.date())
    if s == "listed" and (now.date() - dt.date.fromisoformat(issue["list"])).days > 2:
        return False
    if not entry:
        return True
    try:
        age = now - dt.datetime.fromisoformat(entry["fetchedAt"])
    except (KeyError, ValueError):
        return True
    if s in ("open", "awaiting"):
        return age >= dt.timedelta(minutes=LIVE_REFRESH_MIN)
    return age >= dt.timedelta(hours=STATIC_REFRESH_HOURS)


def refresh_enrichment(prev, recs, now, fetch=http_get, allowed=lambda url: True, pause=PAUSE_SECONDS):
    """Returns (enriched, status_rows, patches). `patches` are fill-if-missing values for data.json records."""
    prev = prev if isinstance(prev, dict) else {}
    enriched = {k: v for k, v in prev.items()}
    status, patches, done = [], {}, 0
    for r in recs:
        url = r.get("url") or ""
        if not url.startswith("https://ipowatch.in/") or not due(enriched.get(r["id"]), r, now):
            continue
        if done >= MAX_PAGES_PER_RUN:
            break
        if done:
            time.sleep(pause)
        done += 1
        name = f"IPO Watch details: {r['name'][:40]}"
        try:
            if not allowed(url):
                raise PermissionError("robots.txt disallows this page")
            got = parse_issue_page(fetch(url), r)
            if not got:
                raise ValueError("page read but no known table layout found")
            old = enriched.get(r["id"], {})
            entry = {**{k: v for k, v in old.items() if k in SECTIONS}, **got, "source": "IPO Watch", "url": url, "fetchedAt": now.isoformat(timespec="seconds")}
            enriched[r["id"]] = entry
            status.append({"name": name, "ok": True, "count": len(got), "parsed": sorted(got)})
        except Exception as e:  # noqa: BLE001
            status.append({"name": name, "ok": False, "count": 0, "error": f"{type(e).__name__}: {e}"[:160]})

    # Fetch company overview ONCE per IPO via overview_fetch.py (if available)
    if fetch_overview_once is not None and fetch is http_get:
        ov_done = 0
        for r in recs:
            cur_entry = enriched.get(r["id"]) or {}
            existing_ov = cur_entry.get("overview")
            if existing_ov and existing_ov.get("coreBusiness"):
                continue  # Already cached once; skip
            if ov_done >= MAX_PAGES_PER_RUN:
                break
            ov_done += 1
            try:
                ov = fetch_overview_once(r["name"], existing_ov)
                if ov:
                    cur_entry["overview"] = ov
                    cur_entry.setdefault("fetchedAt", now.isoformat(timespec="seconds"))
                    enriched[r["id"]] = cur_entry
                    status.append({"name": f"Overview: {r['name'][:40]}", "ok": True, "count": 1})
            except Exception as e:  # noqa: BLE001
                status.append({"name": f"Overview: {r['name'][:40]}", "ok": False, "count": 0, "error": f"{type(e).__name__}: {e}"[:160]})

    for r in recs:
        e = enriched.get(r["id"])
        if not e:
            continue
        p = {}
        if e.get("registrar") and not r.get("registrar"):
            p["registrar"] = e["registrar"]
        subs = e.get("subs") or {}
        have = r.get("subs") if isinstance(r.get("subs"), dict) else {}
        add = {k: v for k, v in subs.items() if k != "total" and k not in have}
        if add:
            p["subs"] = {**have, **add}
        if r.get("sub") is None and subs.get("total") is not None:
            p["sub"] = subs["total"]
            p["subNote"] = "Category figures from the IPO Watch details page (third-party)"
        ov = e.get("overview") or {}
        for k in ("founded", "founders", "coreBusiness", "overviewSource"):
            if ov.get(k) and not r.get(k):
                p[k] = ov[k]
        if p:
            patches[r["id"]] = p
    keep = {r["id"] for r in recs}
    enriched = {k: v for k, v in enriched.items() if k in keep or _recent(v, now)}
    return enriched, status, patches


def _recent(entry, now, days=60):
    try:
        return (now - dt.datetime.fromisoformat(entry["fetchedAt"])).days <= days
    except (KeyError, ValueError):
        return False
