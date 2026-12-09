# IPO Desk

A static website that tracks mainboard IPOs in India: price band, lot size, issue size, key dates, GMP and subscription.
A GitHub Actions job refreshes the data from public pages every 10 minutes (07:30 to 22:00 IST) and redeploys the site on GitHub Pages.
No server and no hosting bill.

```
index.html               the site: GMP tracker, one page per IPO (#/ipo/<id>), compare, listed-IPO history, news
data.json                current issues; committed by the bot when it changes
history.json             recorded GMP and subscription changes (append-only)
archive.json             every issue after its listing day (feeds the Listed IPOs page)
news.json                IPO headlines and forum posts (refreshed about hourly)
enriched.json            third-party gap-fill from IPO Watch details pages (registrar, financials, EPS/NAV, peers, category subscription)
details/<id>.json        per-IPO figures you enter from the RHP (financials, valuation, pros and cons)
details/_template.json   copy this to start a details file
config.json              optional: {"assistantUrl": "..."} switches the AI assistant on
overrides.json           your manual corrections, applied after every refresh
worker/assistant.js      the optional AI assistant backend (Cloudflare Worker)
scripts/update.py        fetches, parses and merges the sources
scripts/extras.py        news, listing prices, archive, details checks
scripts/test_*.py        offline tests
.github/workflows/update.yml   schedule, refresh and deploy
```

## Set it up (about 10 minutes)

1. Create a new repository on GitHub (public repositories get free Actions minutes and free Pages) and push this folder to its `main` branch.
2. In the repository open **Settings → Pages**, and under **Build and deployment** set **Source** to **GitHub Actions**.
3. Open the **Actions** tab, choose **Update data and deploy**, and press **Run workflow**.
4. When the run turns green, your site is live at `https://<your-username>.github.io/<repository>/`.
5. After that it refreshes on its own. Edit the `cron` line in `update.yml` to change how often (it is in UTC).

## Check the first run

The parsers read the tables as rendered in a browser. I could not run them against the live sites while building this, so look at the first run:

- Open the run's **Refresh data** step. Each source prints `ok` or `FAIL` with a row count and a reason.
- The site footer also shows `This run: Nifty Trader ✓, IPO Watch ✓ …` after every refresh.
- If a source fails with "no matching table rows found", its layout differs from what the parser expects. Open the page in your browser, copy the table's HTML from DevTools, save it as a file, and adapt the matching `parse_*` function until `python scripts/update.py --from-dir <folder>` reads it (the folder holds `nifty.html`, `ipowatch.html` and `subs.html`). The column names each parser looks for are at the top of `parse_nifty`, `parse_ipowatch` and `parse_subs`.
- The subscription source is optional and the least certain. If it shows "(no data)", subscription figures stay at their last known value; use `overrides.json` to keep them current by hand.

If every required source fails, the run is marked failed and GitHub emails you, but the site is still redeployed with the last good data, and the page shows a warning (it also warns when data is more than 6 hours old).

## Manual corrections

`overrides.json` maps an issue id (lowercase name with no spaces, visible as `id` in `data.json`) to fields that win over scraped values:

```json
{
  "encubeethicals": { "sub": 78.4, "subNote": "Final, from NSE" },
  "milestonegears": { "lot": 67, "registrar": "MUFG Intime India" }
}
```

`registrar` is optional. When it names MUFG/Link Intime, KFin, Bigshare, Skyline or Cameo, that IPO's **Allotment status** tab points its main button at that registrar's page; otherwise the button opens the BSE allotment page.

## Run it on your computer

```
pip install -r requirements.txt
python -m playwright install chromium
python scripts/update.py          # writes data.json and status.json
python -m http.server             # open http://localhost:8000
python -m unittest discover -s scripts   # tests, no network needed
```

## How it behaves

- Mainboard only. Rows marked SME / NSE Emerge are dropped at parse time and again before saving (`is_sme` in `update.py`, covered by tests).
- GMP history is append-only: a point is saved only when a quote changes, and nothing is estimated or back-filled. Charts need two or more points.

- Each source is read at most 2 pages per run, with a descriptive user agent, and `robots.txt` is checked first. A page that `robots.txt` disallows is skipped and reported.
- A failing source never wipes data: previous values stay. A quote that a source stops showing is removed for that source only.
- Statuses (Open, Upcoming, Awaiting listing, Listed) are computed in the browser from dates, so they stay right between refreshes.
- Issues are dropped 30 days after listing.

## Please read

- Check each site's terms of use before you rely on automated access, and keep the schedule modest. Sites change layout or block automated traffic without notice. The official sources for issue details are NSE, BSE and SEBI filings; GMP exists only on third-party sites.
- GMP is an unofficial, unregulated quote. SEBI has advised investors not to treat it as a guide to listing price. This is information, not investment advice.

## Adding an IPO's financials, valuation and risks (details files)

Those figures are never scraped or estimated. For each IPO you want covered:

1. Copy `details/_template.json` to `details/<id>.json`. The id is the lowercase name with no spaces (see `id` in `data.json`, for example `encubeethicals`).
2. Fill it from the company's RHP and filings (the SEBI link on each IPO page lists them). Leave `null` where you do not have a figure. Put the RHP link in `sources`.
3. Commit it. The workflow checks the file (`python -m unittest discover -s scripts` fails if a number is malformed), rebuilds `details/index.json` and redeploys. The Financials, Valuation, Pros & Cons and Scorecard tabs then fill in; P/E and growth also appear in Compare.

What the tabs compute from your entries: revenue growth, EBITDA and PAT margins; P/E, P/B, market cap, EV and EV/EBITDA at the upper band (formulas are shown on the Valuation tab); the transparent 0 to 10 scorecard (rules shown on the tab; the two judgement metrics use scores you enter with a note). The `aiSummary` block is shown separately and labelled as AI-generated.

## Automatic gap-fill from IPO Watch (third-party)

Each refresh reads, for up to 6 active issues, the issue's own IPO Watch details page (the `url` in `data.json`; robots.txt is checked first, one request every 2 seconds, open and awaiting issues at most hourly, others daily). From its tables it takes the registrar, retail quota %, lead managers, the restated financial summary (total income, EBITDA, PAT, net worth, borrowings for up to three full years), EPS and NAV, the peer table, and category-wise subscription. Results go to `enriched.json` and fill **only what is empty**:

- Registrar and category subscription are written into the issue's record when missing, so the Allotment and Subscription tabs use them.
- Financials, valuation inputs and peers appear on their tabs **labelled "Third-party figures"**. A hand-entered `details/<id>.json` with real numbers always replaces them.
- Debt-to-equity is calculated as borrowings ÷ net worth when not given. Market cap and EV/EBITDA stay empty (no post-issue share count or net debt on those pages).
- Pros and cons, risk factors, litigation and promoter background are **not** available from trackers and stay "not added yet".

The parsers read common table layouts defensively; if a page's layout is not recognised the issue is skipped and the footer status line shows "page read but no known table layout found" for that issue. If you see that, send me the issue name and I will adapt the parser. Chittorgarh is deliberately not used: its terms require written permission for public or commercial use of its content. If you obtain that permission, tell me and I can add it as a source.

## Listing prices and performance

Add the exchange symbol to `overrides.json`, for example `{"encubeethicals": {"symbol": "ENCUBE.NS", "sector": "Pharma"}}`. After listing, each refresh fills the listing price (open of the first session), latest close and 1-week, 1-month, 3-month and 1-year performance versus the issue price from Yahoo Finance's unofficial chart endpoint, then stores it in `archive.json`. Without a symbol those cells show "Not recorded". The endpoint is unofficial and can change or block automated requests; if it fails, the status line shows it and nothing is overwritten.

## News and forum feed

Every ~hour the refresh reads Google News RSS searches (market-wide, SEBI/RHP, and one per active IPO) and Reddit search feeds (r/IndiaInvestments, r/IndianStockMarket), removes duplicate headlines, tags them (SEBI, DRHP/RHP, Subscription, Allotment, Listing, GMP, Announcement) and attaches them to the IPOs they name. Only titles, sources, dates and links are stored; articles open at the original site. Reddit often blocks datacenter addresses, so those feeds may fail; the others continue. Check each provider's terms for your use, especially if you add ads.

## AI assistant (optional, paid)

The site shows no assistant until `config.json` has an `assistantUrl`. The assistant needs a small backend so your API key never reaches the browser:

1. Create a free Cloudflare account, then Workers & Pages > Create > Worker. Paste in `worker/assistant.js` and deploy.
2. In the Worker's Settings > Variables and Secrets add: secret `ANTHROPIC_API_KEY` (from console.anthropic.com), text `ALLOWED_ORIGIN` = `https://vikkyraj352-pixel.github.io` (your site, no trailing slash). Optionally text `MODEL`, and a KV namespace bound as `RATE` for a 30-questions-per-visitor-per-day cap.
3. Put the Worker's URL in `config.json` as `{"assistantUrl": "https://<name>.<you>.workers.dev"}` and commit.

Cost: Cloudflare's free Worker tier is enough for a small site. The Anthropic API is pay-per-use (each question sends the on-screen issue's data, a few thousand tokens). Check current prices on Anthropic's pricing page, set a monthly spend limit in the console, and keep the `RATE` cap on. The assistant answers only from the data on the site, cannot read the full RHP PDF, says so when data is missing, and never recommends buying or avoiding an issue.

## Limits you should know

- GMP, subscription and news come from third-party pages that can change layout, lag, or block automated access. Every source's last result is shown in the footer; failures keep old data and show a stale-data warning.
- GitHub may delay scheduled runs, so the page shows the real "data checked" time instead of claiming live data. Five minutes is the shortest schedule GitHub allows; ten is used to keep runs and commits modest.
- History starts when recording began on your site. Nothing earlier is invented.
