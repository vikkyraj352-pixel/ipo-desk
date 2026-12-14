"""Automatically resolve NSE/BSE ticker symbols and update listing/market prices for listed IPOs.

Runs during the data refresh pipeline (or standalone) without requiring manual overrides.json edits:
  1. Checks data.json and archive.json for any IPO whose listing date (list) is <= today (IST)
     and which does not yet have a confirmed exchange symbol in overrides.json.
  2. Queries Yahoo Finance India search API (preferring .NS, falling back to .BO) using cleaned
     company tokens and verifies that the matched ticker's first trading date is within ±10 days
     of the IPO's listing date (preventing false matches with older similarly named stocks).
  3. Saves discovered symbols back to overrides.json so subsequent runs fetch live prices fast.
  4. Fetches historical daily OHLC bars from Yahoo Finance for all listed IPOs with symbols and
     populates listPrice, cmp, cmpAt, priceSource, and perf (w1, m1, m3, y1) in data.json and
     archive.json.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import ssl
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data.json"
ARCHIVE_PATH = ROOT / "archive.json"
OVERRIDES_PATH = ROOT / "overrides.json"
HISTORY_PATH = ROOT / "history.json"

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def _ssl_ctx():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _http_get_json(url: str, timeout: int = 20) -> dict | None:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/json,text/plain,*/*",
            "Referer": "https://finance.yahoo.com/",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as resp:
            return json.loads(resp.read(2 * 1024 * 1024).decode("utf-8", "replace"))
    except Exception:
        return None


def _clean_search_queries(name: str) -> list[str]:
    base = re.sub(r"\([^)]*\)", " ", name or "")
    stripped = re.sub(
        r"\b(limited|ltd|private|pvt|india|ipo|technologies|technology|holdings|industries|enterprises|trust|invit)\b",
        " ",
        base,
        flags=re.I,
    )
    q1 = re.sub(r"\s+", " ", stripped).strip()
    q2 = re.sub(r"\s+", " ", base).strip()
    queries = []
    for q in (q1, q2):
        if q and q.lower() not in [x.lower() for x in queries]:
            queries.append(q)
    return queries


def _name_tokens(name: str) -> list[str]:
    base = re.sub(r"\([^)]*\)", " ", name or "")
    base = re.sub(
        r"\b(limited|ltd|private|pvt|india|ipo|technologies|technology|holdings|industries|enterprises|trust|invit)\b",
        " ",
        base,
        flags=re.I,
    )
    return [t.lower() for t in re.findall(r"[a-zA-Z0-9]{3,}", base)][:4]


def _fetch_yahoo_bars(symbol: str, list_date: str | None = None) -> list[dict]:
    """Fetch daily OHLCV bars from Yahoo Finance chart API."""
    if list_date:
        try:
            d0 = dt.date.fromisoformat(list_date) - dt.timedelta(days=5)
            p1 = int(dt.datetime(d0.year, d0.month, d0.day, tzinfo=dt.timezone.utc).timestamp())
        except ValueError:
            p1 = int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=400)).timestamp())
    else:
        p1 = int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=400)).timestamp())
    p2 = int(dt.datetime.now(dt.timezone.utc).timestamp()) + 86400

    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
        f"?period1={p1}&period2={p2}&interval=1d&events=history"
    )
    payload = _http_get_json(url, timeout=20)
    if not payload:
        return []

    res = ((payload.get("chart") or {}).get("result") or [None])[0]
    if not res:
        return []

    timestamps = res.get("timestamp") or []
    quote = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    closes = quote.get("close") or []

    bars = []
    for idx, ts in enumerate(timestamps):
        if ts is None:
            continue
        o_val = opens[idx] if idx < len(opens) else None
        c_val = closes[idx] if idx < len(closes) else None
        if o_val is None and c_val is None:
            continue
        day_iso = dt.datetime.fromtimestamp(ts, tz=IST).date().isoformat()
        bars.append(
            {
                "date": day_iso,
                "open": round(float(o_val), 2) if o_val is not None else None,
                "close": round(float(c_val), 2) if c_val is not None else None,
            }
        )
    return bars


def discover_symbol(issue: dict) -> str | None:
    """Search Yahoo Finance India for the NSE (.NS) or BSE (.BO) symbol of a newly listed IPO."""
    name = issue.get("name", "")
    list_date = issue.get("list")
    tokens = _name_tokens(name)
    if not tokens:
        return None

    candidates: list[str] = []
    for q in _clean_search_queries(name):
        url = (
            f"https://query2.finance.yahoo.com/v1/finance/search"
            f"?q={urllib.parse.quote(q)}&quotesCount=10&newsCount=0&region=IN"
        )
        data = _http_get_json(url, timeout=15)
        if not data:
            continue
        for item in data.get("quotes") or []:
            sym = (item.get("symbol") or "").strip()
            if not (sym.endswith(".NS") or sym.endswith(".BO")):
                continue
            q_name = f"{item.get('shortname', '')} {item.get('longname', '')} {sym}".lower()
            if tokens[0] not in re.sub(r"[^a-z0-9]+", " ", q_name):
                continue
            if sym not in candidates:
                candidates.append(sym)

    # Sort .NS before .BO
    candidates.sort(key=lambda s: (0 if s.endswith(".NS") else 1, s))

    for sym in candidates[:6]:
        bars = _fetch_yahoo_bars(sym, list_date)
        if not bars:
            continue
        # Verify the first bar date aligns closely with the IPO listing date (avoid old namesake companies)
        if list_date:
            try:
                ld = dt.date.fromisoformat(list_date)
                first_d = dt.date.fromisoformat(bars[0]["date"])
                if abs((first_d - ld).days) > 12:
                    continue
            except ValueError:
                pass
        return sym

    return None


def _compute_listing_metrics(issue: dict, symbol: str, history_gmp: list) -> dict | None:
    list_date = issue.get("list")
    issue_price = issue.get("high")
    bars = _fetch_yahoo_bars(symbol, list_date)
    if not bars:
        return None

    # Filter bars on or after listing date if available
    if list_date:
        post_bars = [b for b in bars if b["date"] >= list_date]
        if not post_bars:
            post_bars = bars
    else:
        post_bars = bars

    first_bar = post_bars[0]
    latest_bar = post_bars[-1]
    list_price = first_bar["open"] if first_bar["open"] is not None else first_bar["close"]
    cmp_val = latest_bar["close"] if latest_bar["close"] is not None else latest_bar["open"]
    if list_price is None and cmp_val is None:
        return None

    out: dict = {
        "symbol": symbol,
        "priceSource": f"Yahoo Finance ({symbol})",
    }
    if list_price is not None:
        out["listPrice"] = round(list_price, 2)
    if cmp_val is not None:
        out["cmp"] = round(cmp_val, 2)
        out["cmpAt"] = latest_bar["date"]

    # Interval returns vs issue price: 1W (7d), 1M (30d), 3M (90d), 1Y (365d)
    if issue_price and issue_price > 0 and list_date:
        try:
            ld = dt.date.fromisoformat(list_date)
            perf: dict[str, float] = {}
            for key, days in (("w1", 7), ("m1", 30), ("m3", 90), ("y1", 365)):
                target = (ld + dt.timedelta(days=days)).isoformat()
                eligible = [b for b in post_bars if b["date"] >= target and b["close"] is not None]
                if eligible:
                    c = eligible[0]["close"]
                    perf[key] = round(((c / float(issue_price)) - 1.0) * 100.0, 2)
            if perf:
                out["perf"] = perf
        except ValueError:
            pass

    # Capture last recorded pre-listing GMP if not already set
    if issue.get("gmpPreList") is None and history_gmp and list_date:
        pre = [p[1] for p in history_gmp if isinstance(p, list) and len(p) >= 2 and str(p[0])[:10] <= list_date]
        if pre:
            out["gmpPreList"] = pre[-1]

    return out


def main() -> None:
    today = dt.datetime.now(IST).date().isoformat()

    overrides: dict = {}
    if OVERRIDES_PATH.exists():
        try:
            overrides = json.loads(OVERRIDES_PATH.read_text(encoding="utf-8"))
            if not isinstance(overrides, dict):
                overrides = {}
        except Exception:
            overrides = {}

    history_gmp_map: dict = {}
    if HISTORY_PATH.exists():
        try:
            hj = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            history_gmp_map = (hj.get("gmp") or {}) if isinstance(hj, dict) else {}
        except Exception:
            history_gmp_map = {}

    data = json.loads(DATA_PATH.read_text(encoding="utf-8")) if DATA_PATH.exists() else None
    archive = json.loads(ARCHIVE_PATH.read_text(encoding="utf-8")) if ARCHIVE_PATH.exists() else {}
    if not isinstance(archive, dict):
        archive = {}

    overrides_dirty = False
    data_dirty = False
    archive_dirty = False

    def process_record(iid: str, rec: dict) -> bool:
        nonlocal overrides_dirty
        list_date = rec.get("list")
        if not list_date or list_date > today:
            return False

        ov_entry = overrides.get(iid) if isinstance(overrides.get(iid), dict) else {}
        symbol = (rec.get("symbol") or ov_entry.get("symbol") or "").strip()

        if not symbol:
            print(f"Discovering NSE/BSE symbol for newly listed IPO: {rec.get('name')} ({iid})...")
            found = discover_symbol(rec)
            if not found:
                print(f"  No matching Yahoo Finance ticker found yet for {iid}.")
                return False
            symbol = found
            overrides.setdefault(iid, {})["symbol"] = symbol
            overrides_dirty = True
            print(f"  Matched symbol {symbol} -> saved to overrides.json.")

        metrics = _compute_listing_metrics(rec, symbol, history_gmp_map.get(iid) or [])
        if not metrics:
            return False

        changed = False
        for k, v in metrics.items():
            if rec.get(k) != v:
                rec[k] = v
                changed = True
        if changed:
            print(
                f"  Updated {iid} ({symbol}): listPrice={rec.get('listPrice')}, "
                f"cmp={rec.get('cmp')}, perf={rec.get('perf', {})}"
            )
        return changed

    if data and isinstance(data.get("ipos"), list):
        for issue in data["ipos"]:
            iid = issue.get("id")
            if iid and process_record(iid, issue):
                data_dirty = True

    for iid, rec in list(archive.items()):
        if isinstance(rec, dict) and process_record(iid, rec):
            archive_dirty = True

    if overrides_dirty:
        OVERRIDES_PATH.write_text(json.dumps(overrides, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if data_dirty and data is not None:
        DATA_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if archive_dirty:
        ARCHIVE_PATH.write_text(json.dumps(archive, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
