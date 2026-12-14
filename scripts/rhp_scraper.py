"""Automatically discover, download, and extract official RHP / DRHP data for mainboard IPOs.

Discovers official prospectus PDFs (prioritizing RHP, falling back to DRHP/UDRHP) via:
  1. IPO Watch details & GMP pages (strictly matching company tokens on link/context/PDF)
  2. SEBI Public Issues server-side search for RHP (smid=11) and DRHP (smid=10)
Verifies the downloaded PDF's cover pages actually belong to the target company before
extracting restated financials (normalized to Rs. crore), valuation KPIs, objects of the
issue, strengths, and risks into details/<id>.json.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import re
import ssl
import urllib.parse
import urllib.request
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
MAX_PDF_BYTES = 115 * 1024 * 1024  # 115 MB safety cap
MAX_SAVES_PER_RUN = 10

NON_PROSPECTUS_KEYWORDS = (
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
)


def _ssl_ctx():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def sanitize_url(url: str) -> str:
    """Percent-encode spaces and control characters so urllib never raises InvalidURL."""
    u = re.sub(r"[\x00-\x1f\x7f]+", "", (url or "").strip())
    parts = urllib.parse.urlsplit(u)
    safe_path = urllib.parse.quote(urllib.parse.unquote(parts.path), safe="/:@!$&'()*+,;=-._~")
    safe_query = urllib.parse.quote(urllib.parse.unquote(parts.query), safe="=&?:@!$'()*+,;/-._~")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, safe_path, safe_query, ""))


def http_get_bytes(
    url: str, timeout: int = 50, max_bytes: int = MAX_PDF_BYTES, referer: str = "https://www.sebi.gov.in/"
) -> bytes:
    clean = sanitize_url(url)
    req = urllib.request.Request(
        clean,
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
        sanitize_url(url),
        data=encoded,
        headers={
            "User-Agent": UA,
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": url,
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
    low = re.sub(r"[^a-z0-9]+", " ", urllib.parse.unquote(candidate or "").lower())
    hits = sum(1 for t in tokens if t in low)
    return hits >= min(2, len(tokens)) and tokens[0] in low


def _is_non_prospectus(url: str, label: str = "") -> bool:
    combined = urllib.parse.unquote(f"{url} {label}").lower()
    return any(kw in combined for kw in NON_PROSPECTUS_KEYWORDS)


def _doc_kind_label(url: str, hint: str = "") -> str:
    comb = urllib.parse.unquote(f"{url} {hint}").lower()
    if "drhp" in comb or "draft" in comb:
        return "Official DRHP"
    return "Official RHP"


def _extract_pdf_from_sebi_page(sebi_page_url: str, tokens: list[str]) -> str | None:
    """Extract the primary RHP/DRHP PDF URL from a SEBI filing detail page."""
    try:
        html = http_get_text(sebi_page_url, timeout=30, referer="https://www.sebi.gov.in/")
    except Exception:
        return None

    candidates: list[str] = []
    for m in re.finditer(
        r'(?:file=|src=|href=)\s*["\']?(https?://www\.sebi\.gov\.in/sebi_data/[^"\'\s>&]+\.pdf|/sebi_data/[^"\'\s>&]+\.pdf)',
        html,
        re.I,
    ):
        raw = urllib.parse.unquote(m.group(1).strip())
        full_pdf = sanitize_url(urllib.parse.urljoin("https://www.sebi.gov.in", raw))
        if full_pdf not in candidates and not _is_non_prospectus(full_pdf):
            candidates.append(full_pdf)

    for c in candidates:
        if name_matches(c, tokens):
            return c
    return candidates[0] if candidates else None


def _search_sebi_for_company(tokens: list[str]) -> tuple[str | None, str | None]:
    """Query SEBI Public Issues server-side search for RHP (smid=11) first, then DRHP (smid=10)."""
    if not tokens:
        return None, None
    search_term = tokens[0]
    endpoints = [
        ("11", "Official RHP (SEBI)"),
        ("10", "Official DRHP (SEBI)"),
    ]
    for smid, label in endpoints:
        list_url = f"https://www.sebi.gov.in/sebiweb/home/HomeAction.do?doListing=yes&sid=3&ssid=15&smid={smid}"
        try:
            html = http_post_text(
                list_url,
                {
                    "nextValue": "1",
                    "next": "s",
                    "search": search_term,
                    "fromDate": "",
                    "toDate": "",
                    "deptId": "-1",
                    "sid": "3",
                    "ssid": "15",
                    "smid": smid,
                },
                timeout=30,
            )
        except Exception:
            continue

        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            title = a.get_text(" ", strip=True)
            href = a["href"].strip()
            if not name_matches(title, tokens):
                continue
            if _is_non_prospectus(href, title):
                continue
            full_url = sanitize_url(urllib.parse.urljoin(list_url, href))
            if full_url.lower().endswith(".pdf"):
                return full_url, label
            if "sebi.gov.in" in full_url and ("filings" in full_url or "HomeAction" in full_url):
                pdf_link = _extract_pdf_from_sebi_page(full_url, tokens)
                if pdf_link:
                    return pdf_link, label

    return None, None


def _extract_prospectus_from_ipowatch(iw_url: str, tokens: list[str]) -> tuple[str | None, str | None]:
    """Parse IPO Watch details/GMP page for RHP/DRHP link strictly matching this company."""
    try:
        html = http_get_text(iw_url, timeout=25, referer="https://ipowatch.in/")
    except Exception:
        return None, None

    soup = BeautifulSoup(html, "html.parser")
    # Verify the page title itself matches the target company
    h1 = soup.find("h1")
    if h1 and not name_matches(h1.get_text(" ", strip=True), tokens):
        return None, None

    article = (
        soup.find("div", class_=re.compile(r"entry-content|post-content|td-post-content"))
        or soup.find("article")
        or soup
    )

    rhp_links: list[str] = []
    drhp_links: list[str] = []

    for a in article.find_all("a", href=True):
        href = sanitize_url(a["href"].strip())
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        low_txt = txt.lower()
        low_href = href.lower()
        if not href.startswith("http"):
            continue
        if _is_non_prospectus(href, txt):
            continue

        # Check surrounding table row / paragraph text so we never grab a "Related IPOs" table row
        parent = a.find_parent(["tr", "p", "li", "div"])
        parent_txt = parent.get_text(" ", strip=True) if parent else ""
        # If the parent container names a different IPO without naming ours, skip it
        if len(parent_txt) < 260 and "ipo" in parent_txt.lower() and not name_matches(parent_txt, tokens):
            continue

        is_rhp_btn = low_txt in ("rhp", "download rhp", "red herring prospectus", "rhp pdf") or (
            re.search(r"\brhp\b", low_txt) and "drhp" not in low_txt
        )
        is_drhp_btn = low_txt in ("drhp", "download drhp", "draft red herring prospectus", "drhp pdf", "udrhp") or bool(
            re.search(r"\bu?drhp\b", low_txt)
        )

        # If the URL is a direct .pdf, require its filename to match the company tokens unless it's a numeric SEBI attachdoc
        if low_href.endswith(".pdf") and not re.search(r"/\d{10,}\.pdf$", low_href):
            if not name_matches(low_href, tokens):
                continue

        if is_rhp_btn:
            rhp_links.append(href)
        elif is_drhp_btn:
            drhp_links.append(href)
        elif low_href.endswith(".pdf") and any(
            dom in low_href for dom in ("sebi.gov.in", "nseindia.com", "bseindia.com")
        ):
            if name_matches(low_href, tokens):
                if "drhp" in low_href or "draft" in low_href:
                    drhp_links.append(href)
                else:
                    rhp_links.append(href)

    for candidate, kind in [(u, "Official RHP") for u in rhp_links] + [(u, "Official DRHP") for u in drhp_links]:
        if candidate.lower().endswith(".pdf"):
            return candidate, kind
        if "sebi.gov.in" in candidate.lower():
            resolved = _extract_pdf_from_sebi_page(candidate, tokens)
            if resolved:
                return resolved, kind

    return None, None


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

    base = re.sub(r"\([^)]*\)", "", issue.get("name", ""))
    base = re.sub(r"\b(limited|ltd|private|pvt)\b", "", base, flags=re.I)
    slug = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    if slug:
        for candidate in (
            f"https://ipowatch.in/{slug}-ipo-details/",
            f"https://ipowatch.in/{slug}-ipo/",
            f"https://ipowatch.in/{slug}-ipo-gmp/",
        ):
            if candidate not in urls:
                urls.append(candidate)
    return urls


def find_prospectus_pdf_url(issue: dict, enrich_entry: dict) -> tuple[str | None, str | None]:
    """Locate official RHP or DRHP PDF URL via IPO Watch and SEBI search."""
    tokens = clean_company_tokens(issue.get("name", ""))
    if not tokens:
        return None, None

    for iw_url in _build_ipowatch_slugs(issue, enrich_entry):
        pdf_link, label = _extract_prospectus_from_ipowatch(iw_url, tokens)
        if pdf_link:
            return pdf_link, label

    pdf_link, label = _search_sebi_for_company(tokens)
    if pdf_link:
        return pdf_link, label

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
    """Normalize prospectus financial table units (Rs. in million / lakh / crore) to Rs. crore."""
    low = text.lower()
    if re.search(r"(?:₹|rs\.?|inr)\s*(?:in\s+)?millions?", low) or "in ₹ million" in low or "in rs. million" in low:
        return 0.1, "₹ crore (converted from ₹ million in prospectus)"
    if re.search(r"(?:₹|rs\.?|inr)\s*(?:in\s+)?lakhs?", low) or "in ₹ lakh" in low or "in rs. lakh" in low:
        return 0.01, "₹ crore (converted from ₹ lakh in prospectus)"
    return 1.0, "₹ crore (from prospectus)"


def extract_prospectus_data(pdf_bytes: bytes, issue: dict, doc_label: str) -> dict | None:
    """Verify PDF belongs to the target company, then scan for Financials, KPIs, and Pros/Cons."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    num_pages = len(reader.pages)

    if num_pages < 15:
        return None

    tokens = clean_company_tokens(issue.get("name", ""))
    cover_texts = []
    for idx in range(min(num_pages, 5)):
        try:
            cover_texts.append(reader.pages[idx].extract_text() or "")
        except Exception:
            pass
    cover_blob = "\n".join(cover_texts)
    if len(cover_blob.strip()) >= 200 and tokens and not name_matches(cover_blob, tokens):
        print(f"  Skipping PDF: cover page does not match '{issue['name']}'.")
        return None

    front_texts = list(cover_texts)
    basis_texts = []
    scan_limit = min(num_pages, 240)

    for idx in range(len(cover_texts), scan_limit):
        try:
            txt = reader.pages[idx].extract_text() or ""
        except Exception:
            txt = ""
        if idx < 130:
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

    fin = _extract_summary_financials(front_texts, doc_label)
    if fin:
        out["financials"] = fin

    val = _extract_basis_kpis(basis_blob or front_blob, doc_label)
    if val:
        out["valuation"] = val

    biz, pros_cons = _extract_narrative_sections(front_blob)
    if biz:
        out["business"] = biz
    if pros_cons:
        out["prosCons"] = pros_cons

    return out if out else None


def _extract_summary_financials(pages: list[str], doc_label: str) -> dict | None:
    target_chunk = ""
    for i, p in enumerate(pages):
        low = p.lower()
        if (
            "summary of financial information" in low
            or "summary financial information" in low
            or "restated consolidated" in low
            or "restated standalone" in low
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
    for ln in lines[:40]:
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
    pat = find_row(
        r"profit\s*/?\s*\(?loss\)?\s+for the (?:year|period)",
        r"profit after tax",
        r"restated profit",
        r"profit/\s*\(loss\)\s+after tax",
    )
    if not rev or not pat:
        return None

    fin: dict = {
        "unit": unit_label,
        "basis": f"Restated figures extracted from {doc_label}",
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


def _extract_basis_kpis(text: str, doc_label: str) -> dict | None:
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
        "epsBasis": f"Extracted from {doc_label} (Basis for Issue Price)",
    }


def _condense_business_summary(raw: str) -> str | None:
    """Condense extracted RHP/DRHP business text into a crisp 2-4 sentence summary (1-8 lines)."""
    if not raw:
        return None
    txt = re.sub(r"\bPage\s+\d+\s+of\s+\d+\b", " ", raw, flags=re.I)
    txt = re.sub(r"\s+", " ", txt).strip()
    txt = re.sub(
        r"^(?:Overview of our Business|Our Business|Business Overview|Summary of Business|Summary of our Business|Primary Business|Overview)\s*[:\-–]?\s*",
        "",
        txt,
        flags=re.I,
    )

    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", txt)
    picked: list[str] = []
    total_len = 0
    for s in sentences:
        s = s.strip()
        if len(s) < 35:
            continue
        if "..." in s or re.search(r"\b\d{2,3}\s*$", s):
            continue
        if total_len + len(s) > 540 and picked:
            break
        picked.append(s)
        total_len += len(s) + 1
        if len(picked) >= 4:
            break

    summary = " ".join(picked).strip()
    if len(summary) < 60:
        summary = txt[:520].rsplit(" ", 1)[0].strip()
        if summary and not summary.endswith("."):
            summary += "."
    return summary if len(summary) >= 50 else None


def _extract_narrative_sections(text: str) -> tuple[str | None, dict | None]:
    disclosed: dict = {}
    biz = None

    biz_patterns = [
        r"(?:Overview of our Business|Our Business|Business Overview|Summary of Business|Summary of our Business)\s*\n+(.{140,1800}?)(?:\n[A-Z][A-Z\s]{6,}\n|\n\d+\.)",
        r"(?:SECTION\s+II\s*[-–:]?\s*SUMMARY\s+OF\s+OFFER\s+DOCUMENT|SUMMARY\s+OF\s+OFFER\s+DOCUMENT)[\s\S]{0,650}?(?:Primary\s+Business|Overview\s+of\s+Business|Business\s+Overview)\s*\n+(.{140,1800}?)(?:\n[A-Z][A-Z\s]{6,}\n)",
        r"(?:We are|Our Company is|The Company is)\s+(?:one of|a leading|an Indian|engaged in|incorporated|the Indian subsidiary)[^\n]{60,1200}",
    ]
    for pat in biz_patterns:
        m_biz = re.search(pat, text, re.S)
        if m_biz:
            raw_candidate = m_biz.group(1) if m_biz.lastindex else m_biz.group(0)
            biz = _condense_business_summary(raw_candidate)
            if biz:
                break

    def extract_bullets(heading_rx: str) -> list[str]:
        m = re.search(heading_rx + r"\s*\n+(.{150,4000}?)(?:\n[A-Z][A-Z\s]{8,}\n|\Z)", text, re.I | re.S)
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
        print("data.json not found; skipping prospectus sync.")
        return

    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    enriched = json.loads(ENRICH_PATH.read_text(encoding="utf-8")) if ENRICH_PATH.exists() else {}
    DETAILS_DIR.mkdir(parents=True, exist_ok=True)

    today = dt.datetime.now(IST).date().isoformat()
    ipos = data.get("ipos", [])

    def _needs_extract(iid: str) -> bool:
        p = DETAILS_DIR / f"{iid}.json"
        if not p.exists():
            return True
        try:
            existing = json.loads(p.read_text(encoding="utf-8"))
            return not bool((existing.get("business") or "").strip())
        except Exception:
            return True

    candidates = sorted(
        [
            i
            for i in ipos
            if i.get("id")
            and _needs_extract(i["id"])
            and (not i.get("list") or i["list"] >= today)
        ],
        key=lambda x: (0 if (x.get("open") and x["open"] <= today <= (x.get("close") or today)) else 1, x.get("open") or "9999"),
    )

    if not candidates:
        print("All active issues already have details/<id>.json or no candidates pending.")
        _rebuild_index()
        return

    print(f"Checking official RHP/DRHP filings for {len(candidates)} pending active IPO(s)...")

    saved_count = 0
    for issue in candidates:
        if saved_count >= MAX_SAVES_PER_RUN:
            break
        iid = issue["id"]
        print(f"Checking official RHP/DRHP for {issue['name']} ({iid})...")
        pdf_url, source_label = find_prospectus_pdf_url(issue, enriched.get(iid))
        if not pdf_url:
            print(f"  No RHP/DRHP PDF link found yet for {iid}.")
            continue

        doc_label = source_label or _doc_kind_label(pdf_url)
        print(f"  Downloading {doc_label} from {pdf_url} ...")
        try:
            pdf_bytes = http_get_bytes(pdf_url, referer="https://www.sebi.gov.in/")
            extracted = extract_prospectus_data(pdf_bytes, issue, doc_label)
        except Exception as exc:
            print(f"  Could not parse prospectus for {iid}: {exc}")
            continue

        if not extracted:
            print(f"  Prospectus downloaded for {iid}, but structured tables were not matched.")
            continue

        payload = {
            "id": iid,
            "name": issue["name"],
            "asOf": today,
            "sources": [{"label": doc_label, "url": pdf_url}],
            **extracted,
        }
        out_file = DETAILS_DIR / f"{iid}.json"
        if out_file.exists():
            try:
                prev = json.loads(out_file.read_text(encoding="utf-8"))
                payload = {**prev, **{k: v for k, v in payload.items() if v}}
            except Exception:
                pass
        out_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"  Saved {doc_label} data to {out_file.name} ({list(extracted.keys())}).")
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
