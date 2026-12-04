# North Metro Atlanta Housing Map

An interactive housing-market map of north metro Atlanta, centered on
Gwinnett County. It covers **Gwinnett, Forsyth, Hall, Barrow, Walton,
Jackson, Fulton and DeKalb** counties.

It runs entirely on free GitHub features and **updates itself every Monday
morning**. You never have to download data by hand.

---

## What you see on the map

| Zoom level | What's shown |
|---|---|
| Zoomed out | The 8 counties, shaded by the metric you pick, with their names |
| Zoom 11+ | ZIP code areas, shaded by the same metric |
| Zoom 13+ | Pins for individual homes (from RentCast), grouped into numbered bubbles when close together |

- **Metric buttons** (top of the page): homes sold, median price, $/sqft,
  days on market, sale-to-list ratio. The legend in the corner matches.
- **Click a county or ZIP** to open a side panel with:
  - all its stats
  - the change compared with the same time last year
  - a 3-year trend chart (you can switch which stat it charts)
  - a **price bands** table: average days on market and % with price drops
    for under $300K, $300–400K, $400–500K, $500–750K and $750K+
- **Click a home pin** for its address, *last list price*, square feet,
  $/sqft, beds/baths, days on market, and listed/removed dates.
- **ZIP codes** (button at top right): every ZIP listed by county, with a
  search box. Click a ZIP to zoom to it and open its stats.
- **Filter homes** (button at top right): price range, date range, bedrooms,
  square feet. The filters also apply to the price bands table.
- ZIPs with **fewer than 10 sales** have a dashed outline and are flagged
  "low confidence", because a handful of sales can swing a median a lot.
- "Data last updated" is shown under the title.

### Things worth knowing about the numbers

- **County figures are monthly.** **ZIP figures are rolling 3-month
  windows.** For example, the "Oct 2026" ZIP number covers Aug–Oct 2026.
  Redfin does this because single ZIPs have too few sales per month.
- Redfin publishes with a delay of roughly 2–6 weeks, so the newest month
  shown is usually last month or the month before.
- **Home pins show the last list price, not the sale price.** RentCast
  reports listings that went inactive (sold or taken off the market). It
  doesn't confirm the final sale price.
- In the price bands table, "% price drop" only counts homes where RentCast's
  listing history shows the earlier price.

---

## How it works (the moving parts)

```
index.html                       ← the whole map app (one file)
scripts/update_data.py           ← downloads and processes all data
.github/workflows/update-data.yml← the weekly robot that runs the script
data/                            ← the data files the map reads
   counties.geojson              ← county outlines (Census, made once)
   zips.geojson                  ← ZIP outlines (Census, made once)
   county_stats.json             ← Redfin county stats, last 3 years
   zip_stats.json                ← Redfin ZIP stats, last 3 years
   homes.json                    ← individual homes from RentCast (grows weekly)
   rentcast_state.json           ← remembers which ZIP RentCast does next + request counts
   meta.json                     ← last-updated date and record counts
```

**Every Monday at about 6–7 AM Eastern**, GitHub runs the workflow, which:

1. Runs `scripts/update_data.py`:
   - **Redfin:** finds Redfin's current download links (from their own
     index file, so it keeps working if they move things), then reads the
     big county and ZIP files line by line. The ZIP file is about 2 GB,
     so it's never loaded all at once. It keeps only our counties and ZIPs
     for the last 3 years, and also pulls the matching "price drops" files.
   - **RentCast (optional, Gwinnett only for now):** if your API key is set, it
     first takes a snapshot of homes **currently for sale** in each Gwinnett
     ZIP (`active_homes.json`, replaced each time, refreshed once a ZIP's
     snapshot is a week old). Then it uses the rest of the budget to collect
     **sold/off-market** listings ZIP by ZIP. New ones are added to `homes.json`
     and duplicates are skipped, so a sales history builds up over time. It
     picks up next week where it stopped this week.
   - Writes `meta.json` with the date and counts.
2. Saves (commits) the data files, **only if something actually changed**.
3. Republishes the website on GitHub Pages.

You can also run it any time with the **Run workflow** button (see below).

### RentCast request budget

RentCast plans have a monthly request limit. Two settings in
`.github/workflows/update-data.yml` keep you under it:

- `MAX_REQUESTS_PER_RUN: "40"`: the most requests one weekly run can use.
- `MAX_REQUESTS_PER_MONTH: "45"`: a safety net across all runs in a calendar
  month. RentCast's free plan includes 50 requests a month, so 45 leaves a
  little room for you to try things on their website.

- `RENTCAST_COUNTIES: "Gwinnett"`: which counties RentCast covers. Use a
  comma-separated list (`"Gwinnett,Forsyth"`) or `"all"`.

Each request returns up to 500 homes for one ZIP. Gwinnett has 16 ZIPs, so one
"for sale" snapshot takes about 16–20 requests. On the free plan, that means
the first Monday of the month refreshes every Gwinnett ZIP's snapshot and
collects sold homes with what's left. Later Mondays that month mostly skip
RentCast once the 45 are used. **If you have a paid plan**, raise
`MAX_REQUESTS_PER_MONTH` to just under your plan's limit to refresh weekly, or
to cover more counties.

Each run's log says exactly how many requests it used. To see it, open the
**Actions** tab, click a run, then click "Download and process data". The
running totals are also saved in `data/rentcast_state.json`.

Without a RentCast key everything still works: you get the county and ZIP
maps, stats and trend charts. Only the home pins and price bands stay empty.

### Your API key stays private

The key is stored only in GitHub's encrypted **Secrets**. It's never written
into any file in this project.

---

## One-time setup (already done, here for reference)

1. **Turn on GitHub Pages:** Settings → Pages → under "Build and deployment",
   set **Source** to **GitHub Actions**.
2. **Add the RentCast key:** Settings → Secrets and variables → Actions →
   **New repository secret**. Name: `RENTCAST_API_KEY`. Value: your key.
3. **Run it the first time:** Actions tab → "Update data and publish map" →
   **Run workflow** → green **Run workflow** button.

The map is published at `https://<your-username>.github.io/<repo-name>/`.

---

## Running it on your own computer (optional)

You don't need to do this. It's here in case you or a helper want to try
changes before publishing.

```bash
pip install requests
python scripts/update_data.py          # refresh the data
python -m http.server 8000             # then open http://localhost:8000
```

To rebuild the county/ZIP outlines (only needed if you change the list of
counties in the script):

```bash
pip install geopandas pyogrio
python scripts/update_data.py --rebuild-boundaries
```

## Changing things later

- **Add or remove a county:** edit `COUNTIES` near the top of
  `scripts/update_data.py`, then rebuild the boundaries (above).
- **Change the schedule:** edit the `cron:` line in the workflow file.
- **Change zoom levels, colors or the low-confidence cutoff:** see the
  "settings" section at the top of the `<script>` in `index.html`.

## Data sources & credits

- Market data: [Redfin Data Center](https://www.redfin.com/news/data-center/)
- Individual listings: [RentCast](https://www.rentcast.io/)
- Boundaries: U.S. Census Bureau TIGER/Line (2024 counties and ZCTAs)
- Base map: © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors
