# IPO Desk

A static website that tracks mainboard IPOs in India: price band, lot size, issue size, key dates, GMP and subscription.
A GitHub Actions job refreshes `data.json` from public pages every 30 minutes and redeploys the site on GitHub Pages.
No server and no hosting bill.

```
index.html               the site: GMP tracker home page plus one page per IPO (#/ipo/<id>)
data.json                the data; committed by the bot when it changes
history.json             recorded GMP and subscription changes (append-only, starts the day recording began)
overrides.json           your manual corrections, applied after every refresh
scripts/update.py        fetches, parses and merges the sources
scripts/test_update.py   offline tests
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
