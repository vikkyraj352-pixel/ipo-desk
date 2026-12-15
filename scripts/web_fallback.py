"""Fallback enrichment scraper for missing IPO metadata (issue size, price band, lot size,
dates, registrar, business summary) using Chittorgarh, InvestorGain, IPO Watch, and web search
whenever official RHP/DRHP filings do not yet contain those fields.

Writes missing fields into enriched.json and data.json without overwriting official RHP data.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import ssl
import urllib.parse
import urllib.request
from pathlib import Path

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data.json"
ENRICH_PATH = ROOT / "enriched.json"

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def _ssl_ctx():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def http_get_text(url: str, timeout: int = 25, referer: str = "https://www.google.com/") -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-IN,en;q=0.9",
            "Referer": referer,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as resp:
        return resp.read(4 * 1024 * 1024).decode("utf-8", "replace")


def clean_tokens(name: str) -> list[str]:
    s = re.sub(r"\([^)]*\)", " ", name or "")
    s = re.sub(
        r"\b(limited|ltd|private|pvt|india|ipo|technologies|technology|holdings|industries|enterprises|trust|invit)\b",
        " ",
        s,
        flags=re.I,
    )
    return [t.lower() for t in re.findall(r"[a-zA-Z0-9]{3,}", s)][:4]


def name_matches(text: str, tokens: list[str]) -> bool:
    if not tokens:
        return False
    low = re.sub(r"[^a-z0-9]+", " ", (text or "").lower())
    hits = sum(1 for t in tokens if t in low)
    return hits >= min(2, len(tokens)) and tokens[0] in low


def _parse_crore(raw: str) -> float | None:
    if not raw:
        return None
    m = re.search(r"(?:₹|rs\.?|inr)?\s*([\d,]+(?:\.\d+)?)\s*(cr|crore|crores)?", raw, re.I)
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", ""))
        return round(val, 2) if val > 0 else None
    except ValueError:
        return None


def _parse_band(raw: str) -> tuple[float | None, float | None]:
    nums = [float(x.replace(",", "")) for x in re.findall(r"(\d[\d,]*(?:\.\d+)?)", raw or "")]
    nums = [n for n in nums if 1 <= n <= 100000]
    if len(nums) >= 2:
        return min(nums[0], nums[1]), max(nums[0], nums[1])
    if len(nums) == 1:
        return nums[0], nums[0]
    return None, None


def _parse_lot(raw: str) -> int | None:
    m = re.search(r"(\d[\d,]*)\s*(?:shares?)?", raw or "", re.I)
    if not m:
        return None
    v = int(m.group(1).replace(",", ""))
    return v if 1 <= v <= 50000 else None


def _extract_table_fields(soup: BeautifulSoup) -> dict:
    """Extract Issue Size, Price Band, Lot Size, Registrar, and Dates from HTML tables/snippets."""
    found: dict = {}
    for tr in soup.find_all("tr"):
        cells = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)).strip() for c in tr.find_all(["th", "td"])]
        if len(cells) < 2:
            continue
        k, v = cells[0].lower(), cells[1]
        if not v or v.lower() in ("tba", "to be announced", "n/a", "-", "—"):
            continue

        if ("issue size" in k or "total issue" in k or "offer size" in k) and "size" not in found:
            sz = _parse_crore(v)
            if sz:
                found["size"] = sz
        elif ("price band" in k or "issue price" in k) and "high" not in found:
            lo, hi = _parse_band(v)
            if hi:
                found["low"] = lo
                found["high"] = hi
        elif ("lot size" in k or "market lot" in k) and "lot" not in found:
            lot = _parse_lot(v)
            if lot:
                found["lot"] = lot
        elif "registrar" in k and "registrar" not in found:
            if len(v) >= 4 and "registrar" not in v.lower():
                found["registrar"] = v[:120]

    # Also scan paragraph/summary text for patterns like "issue size of ₹1,100 Cr" or "₹1,100.00 Cr"
    full_txt = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    if "size" not in found:
        m_sz = re.search(
            r"(?:issue\s+size|book\s+built\s+issue|ipo\s+size|worth)\s+(?:of\s+|is\s+)?(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d+)?)\s*(?:cr|crore|crores)",
            full_txt,
            re.I,
        )
        if m_sz:
            sz = _parse_crore(m_sz.group(1))
            if sz:
                found["size"] = sz

    if "high" not in found:
        m_pb = re.search(
            r"price\s+band\s+(?:of\s+|is\s+|fixed\s+at\s+)?(?:₹|rs\.?|inr)\s*(\d[\d,]*(?:\.\d+)?)\s*(?:to|-|–)\s*(?:₹|rs\.?|inr)?\s*(\d[\d,]*(?:\.\d+)?)",
            full_txt,
            re.I,
        )
        if m_pb:
            lo, hi = _parse_band(f"{m_pb.group(1)} {m_pb.group(2)}")
            if hi:
                found["low"] = lo
                found["high"] = hi

    if "lot" not in found:
        m_lot = re.search(r"lot\s+size\s+(?:of\s+|is\s+)?(\d[\d,]*)\s+shares", full_txt, re.I)
        if m_lot:
            lot = _parse_lot(m_lot.group(1))
            if lot:
                found["lot"] = lot

    return found


def _search_trusted_sources(issue: dict) -> tuple[dict, str | None, str | None]:
    """Search Chittorgarh, InvestorGain, and DuckDuckGo/web snippets for missing IPO metadata."""
    name = issue.get("name", "")
    tokens = clean_tokens(name)
    if not tokens:
        return {}, None, None

    base = re.sub(r"\([^)]*\)", "", name)
    base = re.sub(r"\b(limited|ltd|private|pvt)\b", "", base, flags=re.I)
    slug = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")

    candidate_urls: list[tuple[str, str]] = []
    if slug:
        candidate_urls.extend(
            [
                (f"https://ipowatch.in/{slug}-ipo-details/", "IPO Watch"),
                (f"https://ipowatch.in/{slug}-ipo/", "IPO Watch"),
                (f"https://www.investorgain.com/ipo/{slug}-ipo/", "InvestorGain"),
            ]
        )

    # Query DuckDuckGo HTML search for Chittorgarh / InvestorGain pages for this exact IPO
    q = urllib.parse.quote(f'"{tokens[0]}" "{tokens[1] if len(tokens) > 1 else "IPO"}" IPO issue size chittorgarh')
    try:
        ddg_html = http_get_text(f"https://html.duckduckgo.com/html/?q={q}", timeout=20)
        ddg_soup = BeautifulSoup(ddg_html, "html.parser")
        for a in ddg_soup.find_all("a", href=True):
            href = a["href"]
            if "uddg=" in href:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                if qs.get("uddg"):
                    href = qs["uddg"][0]
            if not href.startswith("http"):
                continue
            low = href.lower()
            if any(dom in low for dom in ("chittorgarh.com/ipo/", "investorgain.com/ipo/", "ipowatch.in/")):
                if name_matches(href + " " + a.get_text(" ", strip=True), tokens):
                    src = "Chittorgarh" if "chittorgarh" in low else ("InvestorGain" if "investorgain" in low else "IPO Watch")
                    if (href, src) not in candidate_urls:
                        candidate_urls.insert(0, (href, src))

        # Also extract direct figures from trusted search snippets if present
        merged_from_snippets: dict = {}
        for res_div in ddg_soup.find_all("div", class_=re.compile(r"result")):
            txt = res_div.get_text(" ", strip=True)
            if not name_matches(txt, tokens):
                continue
            if not any(d in txt.lower() for d in ("chittorgarh", "investorgain", "ipowatch", "mint", "economic times", "moneycontrol")):
                continue
            snip_soup = BeautifulSoup(f"<p>{txt}</p>", "html.parser")
            f = _extract_table_fields(snip_soup)
            for k, v in f.items():
                if k not in merged_from_snippets:
                    merged_from_snippets[k] = v
        if merged_from_snippets.get("size"):
            return merged_from_snippets, "Chittorgarh / Web Search", f"https://www.google.com/search?q={urllib.parse.quote(name + ' IPO chittorgarh')}"
    except Exception:
        pass

    merged: dict = {}
    used_src: str | None = None
    used_url: str | None = None

    for url, src_name in candidate_urls[:5]:
        try:
            html = http_get_text(url, timeout=20, referer="https://www.google.com/")
            soup = BeautifulSoup(html, "html.parser")
            h1 = soup.find("h1")
            if h1 and not name_matches(h1.get_text(" ", strip=True), tokens):
                continue
            fields = _extract_table_fields(soup)
            if fields:
                for k, v in fields.items():
                    if k not in merged:
                        merged[k] = v
                if not used_src:
                    used_src = src_name
                    used_url = url
            if all(k in merged for k in ("size", "high", "lot")):
                break
        except Exception:
            continue

    return merged, used_src, used_url


def main() -> None:
    if not DATA_PATH.exists():
        print("data.json not found; skipping fallback enrichment.")
        return

    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    enriched = json.loads(ENRICH_PATH.read_text(encoding="utf-8")) if ENRICH_PATH.exists() else {}
    if not isinstance(enriched, dict):
        enriched = {}

    now_iso = dt.datetime.now(IST).isoformat(timespec="seconds")
    data_dirty = False
    enrich_dirty = False

    for issue in data.get("ipos", []):
        iid = issue.get("id")
        if not iid:
            continue

        missing = [k for k in ("size", "high", "lot", "registrar") if issue.get(k) is None]
        if not missing:
            continue

        print(f"Checking fallback sources for {issue.get('name')} ({iid}) — missing {missing}...")
        found, src_label, src_url = _search_trusted_sources(issue)
        if not found:
            print(f"  No additional metadata found yet for {iid}.")
            continue

        updated_keys = []
        for k in ("size", "low", "high", "lot", "registrar"):
            if issue.get(k) is None and found.get(k) is not None:
                issue[k] = found[k]
                data_dirty = True
                updated_keys.append(k)

        if updated_keys:
            entry = enriched.setdefault(iid, {})
            offer = entry.setdefault("offer", {})
            for k in updated_keys:
                offer[k] = found[k]
            if src_label and not entry.get("source"):
                entry["source"] = src_label
            if src_url and not entry.get("url"):
                entry["url"] = src_url
            entry["fetchedAt"] = now_iso
            enrich_dirty = True
            print(f"  Filled {updated_keys} for {iid} from {src_label}: { {k: found[k] for k in updated_keys} }")

    if data_dirty:
        DATA_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if enrich_dirty:
        ENRICH_PATH.write_text(json.dumps(enriched, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
