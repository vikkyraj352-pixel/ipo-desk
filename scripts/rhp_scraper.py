"""Automatically discover, download, and extract official RHP data for mainboard IPOs.

Discovers official RHP PDFs via:
  1. IPO Watch details page (https://ipowatch.in/<slug>-ipo-details/) — extracts the RHP button link
  2. SEBI Public Issues Red Herring Documents POST/GET table (smid=11) & RSS feed
  3. BSE Public Issues RHP archive
Extracts restated financials (normalized to Rs. crore), valuation KPIs, objects of the issue,
strengths, and risks, and writes details/<id>.json.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import re
import ssl
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from bs4 import BeautifulSoup
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data.json"
ENRICH_PATH = ROOT / "enriched.json"
DETAILS_DIR = ROOT / "details"
INDEX_PATH = DETAILS_DIR / "index.json"

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
MAX_PDF_BYTES = 110 * 1024 * 1024  # 110 MB safety cap
MAX_SAVES_PER_RUN = 8

NON_RHP_KEYWORDS = (
    "anchor",
    "intimation",
    "corrigendum",
    "addendum",
    "price band",
    "price-band",
    "priceband",
    "notice",
    "basis of allotment",
    "boa",
    "gid",
    "general information document",
    "abridged",
    "udrhp",
    "drhp",
)


def _ssl_ctx():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def http_get_bytes(url: str, timeout: int = 50, max_bytes: int = MAX_PDF_BYTES, referer: str = "https://www.sebi.gov.in/") -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/pdf,application/xhtml+xml,application/xml,*/*",
            "Referer": referer,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as resp:
        chunks = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"PDF exceeded {max_bytes // (1024 * 1024)} MB limit")
            chunks.append(chunk)
        return b"".join(chunks)


def http_get_text(url: str, timeout: int = 30, referer: str = "https://ipowatch.in/") -> str:
    return http_get_bytes(url, timeout=timeout, max_bytes=5 * 1024 * 1024, referer=referer).decode("utf-8", "replace")


def http_post_text(url: str, form_data: dict[str, str], timeout: int = 30) -> str:
    encoded = urllib.parse.urlencode(form_data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={
            "User-Agent": UA,
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": "https://www.sebi.gov.in/sebiweb/home/HomeAction.do?doListing=yes&sid=3&ssid=15&smid=11",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as resp:
        return resp.read(5 * 1024 * 1024).decode("utf-8", "replace")


def clean_company_tokens(name: str) -> list[str]:
    s = re.sub(r"\([^)]*\)", " ", name or "")
    s = re.sub(
        r"\b(limited|ltd|private|pvt|india|ipo|technologies|technology|holdings|industries|enterprises|trust|invit)\b",
        " ",
        s,
        flags=re.I,
    )
    tokens = [t.lower() for t in re.findall(r"[a-zA-Z0-9]{3,}", s)]
    return tokens[:4]


def name_matches(candidate: str, tokens: list[str]) -> bool:
    if not tokens:
        return False
    low = re.sub(r"[^a-z0-9]+", " ", (candidate or "").lower())
    hits = sum(1 for t in tokens if t in low)
    return hits >= min(2, len(tokens)) and tokens[0] in low


def _is_non_rhp_doc(url: str, label: str = "") -> bool:
    combined = urllib.parse.unquote(f"{url} {label}").lower()
    return any(kw in combined for kw in NON_RHP_KEYWORDS)


def _fetch_sebi_catalog() -> list[tuple[str, str]]:
    """Fetch SEBI Red Herring Prospectus filings via HTML GET/POST search and RSS."""
    entries: list[tuple[str, str]] = []
    seen_urls: set[str] = set()

    # 1. SEBI Red Herring Documents filed with ROC (smid=11) — GET + POST pagination
    sebi_list_url = "https://www.sebi.gov.in/sebiweb/home/HomeAction.do?doListing=yes&sid=3&ssid=15&smid=11"
    pages_html: list[str] = []
    try:
        pages_html.append(http_get_text(sebi_list_url, timeout=30, referer="https://www.sebi.gov.in/"))
    except Exception:
        pass
    for page_idx in ("0", "1"):
        try:
            pages_html.append(
                http_post_text(
                    "https://www.sebi.gov.in/sebiweb/home/HomeAction.do?doListing=yes&sid=3&ssid=15&smid=11",
                    {"nextValue": page_idx, "next": "s", "search": "", "fromDate": "", "toDate": "", "deptId": "-1", "sid": "3", "ssid": "15", "smid": "11"},
                    timeout=30,
                )
            )
        except Exception:
            pass

    for html in pages_html:
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            title = a.get_text(" ", strip=True)
            href = a["href"].strip()
            if "/filings/public-issues/" not in href and "sebi_data" not in href:
                continue
            full_url = urllib.parse.urljoin(sebi_list_url, href)
            if len(title) >= 4 and full_url not in seen_urls and not _is_non_rhp_doc(full_url, title):
                seen_urls.add(full_url)
                entries.append((title, full_url))

    # 2. SEBI RSS Feed
    try:
        xml_text = http_get_text("https://www.sebi.gov.in/sebirss.xml", timeout=25, referer="https://www.sebi.gov.in/")
        root = ET.fromstring(xml_text)
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            if title and link and link not in seen_urls and not _is_non_rhp_doc(link, title):
                if "rhp" in title.lower() or "red herring" in title.lower() or "public-issues" in link.lower():
                    seen_urls.add(link)
                    entries.append((title, link))
    except Exception:
        pass

    return entries


def _extract_pdf_from_sebi_page(sebi_page_url: str) -> str | None:
    """Extract the primary RHP PDF (first non-abridged PDF) from a SEBI filing page."""
    try:
        html = http_get_text(sebi_page_url, timeout=30, referer="https://www.sebi.gov.in/")
    except Exception:
        return None

    # SEBI filing pages embed the RHP in an iframe like: .../web/?file=https://www.sebi.gov.in/sebi_data/attachdocs/...pdf
    # or direct links to attachdocs / commondocs
    candidates: list[str] = []
    for m in re.finditer(
        r'(?:file=|src=|href=)\s*["\']?(https?://www\.sebi\.gov\.in/sebi_data/[^"\'\s>&]+\.pdf|/sebi_data/[^"\'\s>&]+\.pdf)',
        html,
        re.I,
    ):
        raw = urllib.parse.unquote(m.group(1).strip())
        full_pdf = urllib.parse.urljoin("https://www.sebi.gov.in", raw)
        if full_pdf not in candidates and not _is_non_rhp_doc(full_pdf):
            candidates.append(full_pdf)

    return candidates[0] if candidates else None


def _extract_rhp_from_ipowatch(iw_url: str) -> str | None:
    """Parse IPO Watch details page where the 'RHP' button links directly to SEBI/BSE/NSE RHP."""
    try:
        html = http_get_text(iw_url, timeout=25, referer="https://ipowatch.in/")
    except Exception:
        return None

    soup = BeautifulSoup(html, "html.parser")
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        low_txt = txt.lower()
        if not href.startswith("http"):
            continue
        if _is_non_rhp_doc(href, txt):
            continue
        # Match buttons/links labeled "RHP", "Download RHP", "Red Herring Prospectus"
        if low_txt in ("rhp", "download rhp", "red herring prospectus", "rhp pdf") or (
            re.search(r"\brhp\b", low_txt) and "drhp" not in low_txt
        ):
            if href.lower().endswith(".pdf"):
                return href
            if "sebi.gov.in/filings/" in href.lower():
                resolved = _extract_pdf_from_sebi_page(href)
                if resolved:
                    return resolved

    # Fallback: any direct RedHerringProspectus / RHP .pdf on BSE/NSE/SEBI in the page
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().endswith(".pdf") and not _is_non_rhp_doc(href):
            if any(k in href.lower() for k in ("redherring", "red-herring", "red_herring", "_rhp", "-rhp")):
                return href

    return None


def _build_ipowatch_slugs(issue: dict, enrich_entry: dict) -> list[str]:
    urls: list[str] = []
    for u in (issue.get("url"), (enrich_entry or {}).get("url")):
        if u and u.startswith("https://ipowatch.in/"):
            if u not in urls:
                urls.append(u)
            if "-ipo-gmp" in u:
                det = u.replace("-ipo-gmp", "-ipo-details")
                if det not in urls:
                    urls.append(det)

    # Also construct standard IPO Watch details slug from company name
    base = re.sub(r"\([^)]*\)", "", issue.get("name", ""))
    base = re.sub(r"\b(limited|ltd|private|pvt)\b", "", base, flags=re.I)
    slug = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    if slug:
        for candidate in (
            f"https://ipowatch.in/{slug}-ipo-details/",
            f"https://ipowatch.in/{slug}-ipo/",
        ):
            if candidate not in urls:
                urls.append(candidate)
    return urls


def find_rhp_pdf_url(
    issue: dict, enrich_entry: dict, sebi_catalog: list[tuple[str, str]]
) -> tuple[str | None, str | None]:
    """Locate the official RHP PDF URL using IPO Watch details page and SEBI filings."""
    tokens = clean_company_tokens(issue.get("name", ""))
    if not tokens:
        return None, None

    # 1. Check IPO Watch details pages (has direct 'RHP' button pointing to SEBI / BSE / NSE)
    for iw_url in _build_ipowatch_slugs(issue, enrich_entry):
        pdf_link = _extract_rhp_from_ipowatch(iw_url)
        if pdf_link:
            return pdf_link, "Official RHP (via SEBI/Exchange link)"

    # 2. Match against SEBI RHP catalog
    for title, detail_href in sebi_catalog:
        if not name_matches(title, tokens):
            continue
        if detail_href.lower().endswith(".pdf") and not _is_non_rhp_doc(detail_href, title):
            return detail_href, "SEBI RHP Filing"
        pdf_link = _extract_pdf_from_sebi_page(detail_href)
        if pdf_link:
            return pdf_link, "SEBI RHP Filing"

    return None, None


def _parse_num(s: str) -> float | None:
    t = (s or "").strip().replace(",", "").replace("₹", "").replace("Rs.", "").replace("%", "").replace("x", "")
    if t in ("", "-", "--", "—", "–", "NA", "N/A", "Nil", "nil"):
        return None
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()")
    try:
        v = float(t)
        return -v if neg else v
    except ValueError:
        return None


def detect_unit_multiplier(text: str) -> tuple[float, str]:
    """Normalize RHP financial table units (Rs. in million / lakh / crore) to Rs. crore."""
    low = text.lower()
    if re.search(r"(?:₹|rs\.?|inr)\s*(?:in\s+)?millions?", low) or "in ₹ million" in low or "in rs. million" in low:
        return 0.1, "₹ crore (converted from ₹ million in RHP)"
    if re.search(r"(?:₹|rs\.?|inr)\s*(?:in\s+)?lakhs?", low) or "in ₹ lakh" in low or "in rs. lakh" in low:
        return 0.01, "₹ crore (converted from ₹ lakh in RHP)"
    return 1.0, "₹ crore (from RHP)"


def extract_rhp_data(pdf_bytes: bytes, issue: dict) -> dict | None:
    """Scan RHP PDF pages for Restated Financials, KPIs, Objects of Issue, and Risk Factors."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    num_pages = len(reader.pages)

    if num_pages < 15:
        return None

    front_texts = []
    basis_texts = []
    scan_limit = min(num_pages, 190)

    for idx in range(scan_limit):
        try:
            txt = reader.pages[idx].extract_text() or ""
        except Exception:
            txt = ""
        if idx < 100:
            front_texts.append(txt)
        low = txt.lower()
        if "basis for issue price" in low or "basis for the issue price" in low or "key performance indicators" in low:
            basis_texts.append(txt)
            if idx + 1 < num_pages:
                try:
                    basis_texts.append(reader.pages[idx + 1].extract_text() or "")
                except Exception:
                    pass
            if len(basis_texts) >= 6:
                break

    front_blob = "\n".join(front_texts)
    basis_blob = "\n".join(basis_texts)

    if len(front_blob.strip()) < 500:
        return None

    out: dict = {}

    fin = _extract_summary_financials(front_texts)
    if fin:
        out["financials"] = fin

    val = _extract_basis_kpis(basis_blob or front_blob, issue)
    if val:
        out["valuation"] = val

    biz, pros_cons = _extract_narrative_sections(front_blob)
    if biz:
        out["business"] = biz
    if pros_cons:
        out["prosCons"] = pros_cons

    return out if out else None


def _extract_summary_financials(pages: list[str]) -> dict | None:
    target_chunk = ""
    for i, p in enumerate(pages):
        low = p.lower()
        if (
            "summary of financial information" in low
            or "summary financial information" in low
            or "restated consolidated" in low
            or "restated financial information" in low
            or "restated summary" in low
        ) and ("total income" in low or "revenue from operations" in low):
            target_chunk = "\n".join(pages[i : min(i + 4, len(pages))])
            break
    if not target_chunk:
        return None

    mult, unit_label = detect_unit_multiplier(target_chunk)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in target_chunk.splitlines() if ln.strip()]

    years_found = []
    for ln in lines[:35]:
        yrs = re.findall(r"(?:March\s+31,\s*|31\s+March\s+|FY\s*['-]?)(\d{2,4})", ln, flags=re.I)
        norm_yrs = []
        for y in yrs:
            yi = int(y)
            if yi < 100:
                yi += 2000
            if 2018 <= yi <= 2035 and f"FY{yi}" not in norm_yrs:
                norm_yrs.append(f"FY{yi}")
        if len(norm_yrs) >= 2:
            years_found = norm_yrs[:3]
            break

    if not years_found:
        return None

    chronological = years_found[0] < years_found[-1]
    ordered_years = years_found if chronological else list(reversed(years_found))
    n = len(ordered_years)

    def find_row(*patterns: str, scale: bool = True) -> list[float | None] | None:
        for ln in lines:
            low = ln.lower()
            if any(re.search(pat, low) for pat in patterns):
                nums = re.findall(r"\(?-?\d[\d,]*\.?\d*\)?", ln)
                parsed = [_parse_num(x) for x in nums]
                parsed = [x for x in parsed if x is not None]
                if len(parsed) >= n:
                    vals = parsed[:n]
                    if not chronological:
                        vals = list(reversed(vals))
                    if scale:
                        vals = [round(v * mult, 2) if v is not None else None for v in vals]
                    return vals
        return None

    rev = find_row(r"revenue from operations", r"total income")
    pat = find_row(r"profit\s*/?\s*\(?loss\)?\s+for the (?:year|period)", r"profit after tax", r"restated profit")
    if not rev or not pat:
        return None

    fin: dict = {
        "unit": unit_label,
        "basis": "Restated figures extracted from official RHP",
        "years": ordered_years,
        "revenue": rev,
        "pat": pat,
    }
    optional_rows = [
        ("ebitda", (r"\bebitda\b", r"earnings before interest"), True),
        ("netWorth", (r"\bnet worth\b", r"total equity"), True),
        ("totalDebt", (r"total borrowings", r"total debt"), True),
        ("cash", (r"cash and cash equivalents", r"cash & cash equivalents"), True),
        ("eps", (r"basic earnings per share", r"basic eps", r"earnings per share.*basic"), False),
        ("roe", (r"return on net worth", r"\bronw\b", r"return on equity"), False),
        ("roce", (r"return on capital employed", r"\broce\b"), False),
    ]
    for key, pats, sc in optional_rows:
        vals = find_row(*pats, scale=sc)
        if vals and any(v is not None for v in vals):
            fin[key] = vals

    return fin


def _extract_basis_kpis(text: str, issue: dict) -> dict | None:
    if not text:
        return None
    eps = None
    nav = None
    m_eps = re.search(
        r"(?:Basic\s+EPS|Basic\s+and\s+Diluted\s+EPS|Earnings\s+per\s+share)[^\d\n-]{0,45}(-?\d[\d,]*\.?\d*)",
        text,
        re.I,
    )
    if m_eps:
        eps = _parse_num(m_eps.group(1))
    m_nav = re.search(
        r"(?:Net\s+Asset\s+Value|NAV\s+per\s+Equity\s+Share)[^\d\n-]{0,45}(-?\d[\d,]*\.?\d*)",
        text,
        re.I,
    )
    if m_nav:
        nav = _parse_num(m_nav.group(1))
    if eps is None and nav is None:
        return None
    return {
        "eps": eps,
        "bookValuePerShare": nav,
        "epsBasis": "Extracted from official RHP (Basis for Issue Price)",
    }


def _extract_narrative_sections(text: str) -> tuple[str | None, dict | None]:
    disclosed: dict = {}
    biz = None

    m_biz = re.search(
        r"(?:Overview of our Business|Our Business|Business Overview|Summary of Business)\s*\n+(.{120,950}?)(?:\n[A-Z][A-Z\s]{6,}\n|\n\d+\.)",
        text,
        re.S,
    )
    if m_biz:
        biz = re.sub(r"\s+", " ", m_biz.group(1)).strip()[:850]

    def extract_bullets(heading_rx: str) -> list[str]:
        m = re.search(heading_rx + r"\s*\n+(.{150,3500}?)(?:\n[A-Z][A-Z\s]{8,}\n|\Z)", text, re.I | re.S)
        if not m:
            return []
        block = m.group(1)
        items = re.split(r"\n\s*(?:•|\-|\d+\.|[a-z]\))\s+", "\n" + block)
        cleaned = []
        for it in items:
            s = re.sub(r"\s+", " ", it).strip()
            if 25 <= len(s) <= 420:
                cleaned.append(s)
        return cleaned[:7]

    strengths = extract_bullets(r"(?:Our Competitive Strengths|Competitive Strengths|Key Strengths)")
    risks = extract_bullets(r"(?:Internal Risk Factors|Key Risk Factors|Risk Factors)")
    proceeds = extract_bullets(r"(?:Objects of the Issue|Objects of the Offer)")

    if strengths:
        disclosed["strengths"] = strengths
    if risks:
        disclosed["risks"] = risks
    if proceeds:
        disclosed["proceeds"] = proceeds

    return biz, ({"disclosed": disclosed} if disclosed else None)


def main() -> None:
    if not DATA_PATH.exists():
        print("data.json not found; skipping RHP sync.")
        return

    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    enriched = json.loads(ENRICH_PATH.read_text(encoding="utf-8")) if ENRICH_PATH.exists() else {}
    DETAILS_DIR.mkdir(parents=True, exist_ok=True)

    today = dt.datetime.now(IST).date().isoformat()
    ipos = data.get("ipos", [])

    candidates = sorted(
        [
            i
            for i in ipos
            if i.get("id")
            and not (DETAILS_DIR / f"{i['id']}.json").exists()
            and (not i.get("list") or i["list"] >= today)
        ],
        key=lambda x: (0 if (x.get("open") and x["open"] <= today <= (x.get("close") or today)) else 1, x.get("open") or "9999"),
    )

    if not candidates:
        print("All active issues already have details/<id>.json or no candidates pending.")
        _rebuild_index()
        return

    print(f"Fetching SEBI RHP catalog for {len(candidates)} pending active IPO(s)...")
    sebi_catalog = _fetch_sebi_catalog()
    print(f"  Indexed {len(sebi_catalog)} SEBI RHP filing entries.")

    saved_count = 0
    for issue in candidates:
        if saved_count >= MAX_SAVES_PER_RUN:
            break
        iid = issue["id"]
        print(f"Checking official RHP for {issue['name']} ({iid})...")
        pdf_url, source_label = find_rhp_pdf_url(issue, enriched.get(iid), sebi_catalog)
        if not pdf_url:
            print(f"  No RHP PDF link found yet for {iid}.")
            continue

        print(f"  Downloading RHP from {pdf_url} ...")
        try:
            pdf_bytes = http_get_bytes(pdf_url, referer="https://www.sebi.gov.in/")
            extracted = extract_rhp_data(pdf_bytes, issue)
        except Exception as exc:
            print(f"  Could not parse RHP for {iid}: {exc}")
            continue

        if not extracted:
            print(f"  RHP downloaded for {iid}, but structured tables were not matched.")
            continue

        payload = {
            "id": iid,
            "name": issue["name"],
            "asOf": today,
            "sources": [{"label": source_label or "Official RHP", "url": pdf_url}],
            **extracted,
        }
        out_file = DETAILS_DIR / f"{iid}.json"
        out_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"  Saved official RHP data to {out_file.name} ({list(extracted.keys())}).")
        saved_count += 1

    _rebuild_index()


def _rebuild_index() -> None:
    ids = sorted(
        p.stem
        for p in DETAILS_DIR.glob("*.json")
        if p.name not in ("index.json", "_template.json")
    )
    INDEX_PATH.write_text(json.dumps({"ids": ids}, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
