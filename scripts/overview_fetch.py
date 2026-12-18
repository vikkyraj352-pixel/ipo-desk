import os
import re
import time
import urllib.parse
import urllib.request
import json

def _parse_overview_text(text: str) -> dict:
    """Extract founded year, founders/promoters, and short core business snippet."""
    text = re.sub(r"\s+", " ", text or "").strip()
    m_yr = re.search(
        r"(?:incorporated|established|founded)\s+(?:in|on)?\s*(?:[A-Za-z]+\s+\d{1,2},?\s+)?(\d{4})",
        text, re.I
    )
    m_fnd = re.search(
        r"(?:founded by|promoter[s]?(?:\s+is|\s+are)?[:\s]+)([^.;]{3,90})",
        text, re.I
    )
    return {
        "founded": m_yr.group(1) if m_yr else None,
        "founders": m_fnd.group(1).strip() if m_fnd else None,
        "coreBusiness": text[:360].rsplit(" ", 1)[0] + ("…" if len(text) > 360 else "") if text else None,
    }


def fetch_overview_once(ipo_name: str, existing_entry: dict | None = None) -> dict | None:
    """Fetch company overview from search results ONCE per IPO and cache in enriched.json."""
    if existing_entry and existing_entry.get("coreBusiness"):
        return existing_entry  # Already fetched once; never re-search

    query = f"{ipo_name} company founded founder core business segments India"
    api_key = os.getenv("SERP_API_KEY")
    snippets = []

    if api_key:
        # Google Search via ScrapingBee (requires free/paid SERP_API_KEY GitHub Secret)
        params = urllib.parse.urlencode({
            "api_key": api_key,
            "search": "google",
            "q": query,
            "country_code": "in",
            "language": "en",
        })
        url = f"https://app.scrapingbee.com/api/v1/?{params}"
        with urllib.request.urlopen(url, timeout=25) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        for item in data.get("organic_results", [])[:4]:
            if item.get("snippet"):
                snippets.append(item["snippet"])
    else:
        # Free fallback: DuckDuckGo Search (pip install -U ddgs)
        from ddgs import DDGS
        with DDGS() as ddgs:
            for item in ddgs.text(query, region="in-en", max_results=4):
                if item.get("body"):
                    snippets.append(item["body"])
        time.sleep(1.5)

    combined = " ".join(snippets)
    if not combined:
        return None
    parsed = _parse_overview_text(combined)
    parsed["overviewSource"] = "Google Search" if api_key else "Search"
    return parsed
