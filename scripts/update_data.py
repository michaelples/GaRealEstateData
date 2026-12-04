#!/usr/bin/env python3
"""
Downloads and processes all the data for the north metro Atlanta housing map.

What it does, in order:
  1. Boundaries  - builds data/counties.geojson and data/zips.geojson from
                   Census TIGER/Line files. Only runs if those files are
                   missing (or you pass --rebuild-boundaries). Needs the
                   extra "geopandas" package; the weekly run never does this.
  2. Redfin      - streams Redfin's county and ZIP market files (and their
                   price-drop files), keeps only our counties/ZIPs for the
                   last 3 years, and saves data/county_stats.json and
                   data/zip_stats.json.
  3. RentCast    - optional. If the RENTCAST_API_KEY environment variable is
                   set: takes a snapshot of homes currently for sale
                   (data/active_homes.json) and collects sold / off-market
                   listings ZIP by ZIP (appended to data/homes.json). Covers
                   the counties in RENTCAST_COUNTIES (default: Gwinnett).
  4. Meta        - writes data/meta.json (last-updated date, record counts).

Run it with:   python scripts/update_data.py
"""

import argparse
import csv
import datetime as dt
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import requests

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

STATE_FIPS = "13"  # Georgia
COUNTIES = {  # name -> 3-digit county FIPS code
    "Gwinnett": "135",
    "Forsyth": "117",
    "Hall": "139",
    "Barrow": "013",
    "Walton": "297",
    "Jackson": "157",
    "Fulton": "121",
    "DeKalb": "089",
}
YEARS_OF_HISTORY = 3

# RentCast budget. Both can be overridden by environment variables of the
# same name (the GitHub workflow sets them so they're easy to change).
MAX_REQUESTS_PER_RUN = int(os.environ.get("MAX_REQUESTS_PER_RUN") or 40)
# Safety net: total requests allowed per calendar month across all runs.
# The RentCast free plan includes 50/month, so the default stays under it.
MAX_REQUESTS_PER_MONTH = int(os.environ.get("MAX_REQUESTS_PER_MONTH") or 45)
# Which counties RentCast covers: comma-separated names, or "all".
# Kept to Gwinnett by default so the free plan's 50 requests/month go further.
RENTCAST_COUNTIES = os.environ.get("RENTCAST_COUNTIES") or "Gwinnett"
# How often (days) to refresh a ZIP's snapshot of homes currently for sale.
ACTIVE_REFRESH_DAYS = int(os.environ.get("ACTIVE_REFRESH_DAYS") or 7)

TIGER_COUNTY_URL = "https://www2.census.gov/geo/tiger/TIGER2024/COUNTY/tl_2024_us_county.zip"
TIGER_ZCTA_URL = "https://www2.census.gov/geo/tiger/TIGER2024/ZCTA520/tl_2024_us_zcta520.zip"

REDFIN_BASE = "https://redfin-public-data.s3.us-west-2.amazonaws.com/redfin_data_center"
# Fallback paths, used only if Redfin's index.json can't be read.
REDFIN_FALLBACK = {
    ("housing_market", "county"): "housing_market/monthly/all_counties.csv",
    ("housing_market", "zip"): "housing_market/monthly/all_zips.csv",
    ("price_drops", "county"): "price_drops/monthly/all_counties.csv",
    ("price_drops", "zip"): "price_drops/monthly/all_zips.csv",
}

RENTCAST_URL = "https://api.rentcast.io/v1/listings/sale"
RENTCAST_PAGE_SIZE = 500  # the most RentCast returns per request

# Our field name -> list of possible Redfin column names (first match wins).
HOUSING_FIELDS = {
    "median_sale_price": ["MEDIAN SALE PRICE NSA ($)", "MEDIAN SALE PRICE ($)", "MEDIAN_SALE_PRICE"],
    "median_list_price": ["MEDIAN NEW LISTING PRICE ($)", "MEDIAN NEW LISTING PRICE NSA ($)", "MEDIAN_LIST_PRICE"],
    "median_ppsf": ["MEDIAN SALE PRICE PER SQ.FT. ($)", "MEDIAN SALE PRICE PER SQ.FT. NSA ($)", "MEDIAN_PPSF"],
    "homes_sold": ["HOMES SOLD", "HOMES_SOLD"],
    "median_dom": ["MEDIAN DAYS ON MARKET (DAYS)", "MEDIAN_DOM"],
    "sale_to_list": ["AVERAGE SALE TO LIST RATIO (%)", "AVG_SALE_TO_LIST"],
    "pct_sold_above_list": ["SHARE SOLD ABOVE LIST (%)", "SOLD_ABOVE_LIST"],
    "inventory": ["INVENTORY"],
    "months_of_supply": ["MONTHS OF SUPPLY", "MONTHS_OF_SUPPLY"],
}
PRICE_DROP_FIELDS = {
    "pct_price_drops": ["PERCENT ACTIVE WITH PRICE DROPS (%)", "PRICE_DROPS"],
}
ALL_FIELDS = list(HOUSING_FIELDS) + list(PRICE_DROP_FIELDS)


def log(msg):
    print(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def write_json_if_changed(path, obj, compact=False):
    """Write JSON only if the content is different. Returns True if it changed."""
    if compact:
        text = json.dumps(obj, separators=(",", ":"), sort_keys=False)
    else:
        text = json.dumps(obj, indent=1, sort_keys=False)
    text += "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


# ---------------------------------------------------------------------------
# 1. Boundaries (one-time)
# ---------------------------------------------------------------------------

def download(url, dest):
    log(f"Downloading {url}")
    with requests.get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    return dest


def round_coords(geom_mapping, ndigits=5):
    def rnd(c):
        if isinstance(c, (list, tuple)) and c and isinstance(c[0], (int, float)):
            return [round(c[0], ndigits), round(c[1], ndigits)]
        return [rnd(x) for x in c]
    return {"type": geom_mapping["type"], "coordinates": rnd(geom_mapping["coordinates"])}


def to_feature_collection(gdf, prop_cols):
    from shapely.geometry import mapping
    features = []
    for _, row in gdf.iterrows():
        features.append({
            "type": "Feature",
            "properties": {c: row[c] for c in prop_cols},
            "geometry": round_coords(mapping(row.geometry)),
        })
    return {"type": "FeatureCollection", "features": features}


def build_boundaries(census_dir=None):
    try:
        import geopandas as gpd
    except ImportError:
        sys.exit("Building boundaries needs geopandas:  pip install geopandas pyogrio")

    tmp = Path(census_dir) if census_dir else Path(tempfile.mkdtemp())
    county_zip = tmp / "tl_2024_us_county.zip"
    zcta_zip = tmp / "tl_2024_us_zcta520.zip"
    if not county_zip.exists():
        download(TIGER_COUNTY_URL, county_zip)
    if not zcta_zip.exists():
        download(TIGER_ZCTA_URL, zcta_zip)

    log("Reading county shapes")
    counties = gpd.read_file(county_zip)
    fips_to_name = {v: k for k, v in COUNTIES.items()}
    counties = counties[(counties.STATEFP == STATE_FIPS) & counties.COUNTYFP.isin(fips_to_name)].copy()
    counties["name"] = counties.COUNTYFP.map(fips_to_name)
    counties["fips"] = STATE_FIPS + counties.COUNTYFP
    counties = counties.to_crs(26917)  # UTM 17N: meters, good for Georgia

    log("Reading ZIP (ZCTA) shapes")
    bbox = tuple(counties.to_crs(4269).total_bounds)
    zctas = gpd.read_file(zcta_zip, bbox=bbox).to_crs(26917)

    # Keep a ZIP if at least 30% of its area falls in our counties (or its
    # center does). Assign it to whichever county holds the most of it.
    union = counties.union_all()
    keep = []
    for _, z in zctas.iterrows():
        inter = z.geometry.intersection(union).area
        if inter / z.geometry.area >= 0.30 or union.contains(z.geometry.representative_point()):
            overlaps = {c["name"]: z.geometry.intersection(c.geometry).area for _, c in counties.iterrows()}
            keep.append((z.ZCTA5CE20, max(overlaps, key=overlaps.get), z.geometry))
    zips = gpd.GeoDataFrame(
        {"zip": [k[0] for k in keep], "county": [k[1] for k in keep]},
        geometry=[k[2] for k in keep], crs=26917,
    ).sort_values("zip")

    # Simplify (meters) so the files stay small, then back to lat/lon.
    counties["geometry"] = counties.geometry.simplify(150, preserve_topology=True)
    zips["geometry"] = zips.geometry.simplify(60, preserve_topology=True)
    counties = counties.to_crs(4326).sort_values("name")
    zips = zips.to_crs(4326)

    DATA.mkdir(exist_ok=True)
    write_json_if_changed(DATA / "counties.geojson", to_feature_collection(counties, ["name", "fips"]), compact=True)
    write_json_if_changed(DATA / "zips.geojson", to_feature_collection(zips, ["zip", "county"]), compact=True)
    log(f"Saved {len(counties)} counties and {len(zips)} ZIPs")


def load_zip_county_map():
    gj = read_json(DATA / "zips.geojson", None)
    if not gj:
        sys.exit("data/zips.geojson is missing. Run with --rebuild-boundaries first.")
    return {f["properties"]["zip"]: f["properties"]["county"] for f in gj["features"]}


# ---------------------------------------------------------------------------
# 2. Redfin
# ---------------------------------------------------------------------------

def redfin_urls():
    """Find the current download links from Redfin's own index file."""
    paths = dict(REDFIN_FALLBACK)
    try:
        idx = requests.get(f"{REDFIN_BASE}/index.json", timeout=60).json()
        for dataset in ("housing_market", "price_drops"):
            for geo in ("county", "zip"):
                p = idx.get(dataset, {}).get("monthly", {}).get(geo, {}).get("all")
                if p:
                    paths[(dataset, geo)] = p
    except Exception as e:  # noqa: BLE001
        log(f"Could not read Redfin index.json ({e}); using built-in links")
    return {k: f"{REDFIN_BASE}/{v}" for k, v in paths.items()}


def stream_csv_rows(url, prefilter):
    """
    Stream a (possibly huge) CSV line by line without loading it into memory.
    `prefilter(line)` is a cheap text check that skips most rows before the
    slower CSV parsing. Yields dicts for matching rows.
    """
    for attempt in range(1, 4):
        try:
            with requests.get(url, stream=True, timeout=(30, 300)) as r:
                r.raise_for_status()
                lines = r.iter_lines(chunk_size=1 << 20)
                header_line = next(lines).decode("utf-8-sig")
                header = next(csv.reader([header_line]))
                n = 0
                for raw in lines:
                    n += 1
                    if n % 2_000_000 == 0:
                        log(f"  ...{n:,} rows scanned")
                    line = raw.decode("utf-8", errors="replace")
                    if not prefilter(line):
                        continue
                    values = next(csv.reader([line]))
                    if len(values) == len(header):
                        yield dict(zip(header, values))
                log(f"  done: {n:,} rows scanned")
                return
        except (requests.RequestException, StopIteration) as e:
            if attempt == 3:
                raise
            log(f"  download problem ({e}); retrying in {attempt * 20}s")
            time.sleep(attempt * 20)


def pick(row, names):
    for n in names:
        if n in row:
            v = row[n]
            if v in ("", "NA", "NaN", "null", None):
                return None
            try:
                f = float(v)
            except ValueError:
                return None
            if f.is_integer() or abs(f) >= 1000:
                return int(round(f))
            return round(f, 2)
    return None


def collect_redfin(urls, geo, wanted, fields, out, cutoff):
    """
    geo: 'county' or 'zip'. wanted: dict of Redfin region name -> our key.
    out[key][period] gets the fields filled in.
    """
    if geo == "county":
        prefilter = lambda line: ', GA"' in line and '"County"' in line  # noqa: E731
    else:
        prefilter = lambda line: '"Zip","3' in line  # noqa: E731  (GA ZIPs start with 3)

    rows = 0
    for row in stream_csv_rows(urls, prefilter):
        name = row.get("REGION NAME", "").strip().lower()
        if name not in wanted:
            continue
        if row.get("IS SEASONALLY ADJUSTED", "false").lower() == "true":
            continue
        ptype = row.get("PROPERTY TYPE")
        if ptype and ptype != "All Residential":
            continue
        period_end = row.get("PERIOD END", "")
        if period_end < cutoff:
            continue
        period = period_end[:7]  # YYYY-MM (month the window ends in)
        rec = out.setdefault(wanted[name], {}).setdefault(period, {})
        for key, names in fields.items():
            v = pick(row, names)
            if v is not None:
                rec[key] = v
        rows += 1
    return rows


def to_columnar(by_region, extra=None):
    """{region: {period: {field: v}}} -> compact columns per region."""
    regions = {}
    for key in sorted(by_region):
        periods = sorted(by_region[key])
        reg = {"periods": periods}
        for f in ALL_FIELDS:
            reg[f] = [by_region[key][p].get(f) for p in periods]
        if extra and key in extra:
            reg.update(extra[key])
        regions[key] = reg
    return regions


def update_redfin(zip_county):
    urls = redfin_urls()
    cutoff = (dt.date.today().replace(day=1) - dt.timedelta(days=365 * YEARS_OF_HISTORY)).isoformat()
    county_names = {f"{n} County, GA".lower(): n for n in COUNTIES}
    zip_names = {z: z for z in zip_county}

    counties, zips = {}, {}
    for (dataset, geo), url in sorted(urls.items()):
        fields = HOUSING_FIELDS if dataset == "housing_market" else PRICE_DROP_FIELDS
        log(f"Redfin {dataset} / {geo}: {url}")
        if geo == "county":
            n = collect_redfin(url, "county", county_names, fields, counties, cutoff)
        else:
            n = collect_redfin(url, "zip", zip_names, fields, zips, cutoff)
        log(f"  kept {n:,} rows")

    if not counties or not zips:
        raise RuntimeError("Redfin returned no rows for our area. Not overwriting existing data.")

    county_extra = {n: {"fips": STATE_FIPS + COUNTIES[n]} for n in COUNTIES}
    zip_extra = {z: {"county": c} for z, c in zip_county.items()}
    county_out = {
        "source": "Redfin Data Center",
        "window": "Monthly",
        "fields": ALL_FIELDS,
        "regions": to_columnar(counties, county_extra),
    }
    zip_out = {
        "source": "Redfin Data Center",
        "window": "Rolling 3 months (each month's figure covers the 3 months ending that month)",
        "fields": ALL_FIELDS,
        "regions": to_columnar(zips, zip_extra),
    }
    changed = write_json_if_changed(DATA / "county_stats.json", county_out, compact=True)
    changed |= write_json_if_changed(DATA / "zip_stats.json", zip_out, compact=True)
    latest = max(p for r in counties.values() for p in r)
    log(f"Redfin: {len(counties)} counties, {len(zips)} ZIPs, latest month {latest}")
    return changed, len(counties), len(zips), latest


# ---------------------------------------------------------------------------
# 3. RentCast (optional)
# ---------------------------------------------------------------------------

def _date(s):
    return s[:10] if isinstance(s, str) and len(s) >= 10 else None


def detect_price_drop(listing):
    """True/False if RentCast's history shows whether the price was cut; None if unknown."""
    hist = listing.get("history")
    price = listing.get("price")
    if not isinstance(hist, dict) or not price:
        return None
    listed = _date(listing.get("listedDate"))
    prices = []
    for date, ev in sorted(hist.items()):
        if not isinstance(ev, dict) or not ev.get("price"):
            continue
        if listed and _date(ev.get("listedDate")) not in (None, listed):
            continue  # an older, separate listing of the same house
        prices.append(ev["price"])
    if not prices:
        return None
    return max(prices + [price]) > price


def to_home(listing, zip_county):
    lat, lon = listing.get("latitude"), listing.get("longitude")
    if lat is None or lon is None or not listing.get("id"):
        return None
    price = listing.get("price")
    sqft = listing.get("squareFootage")
    z = str(listing.get("zipCode") or "")[:5]
    return {
        "id": listing["id"],
        "address": listing.get("formattedAddress") or listing.get("addressLine1"),
        "zip": z,
        "county": zip_county.get(z) or (listing.get("county") or "").replace(" County", ""),
        "lat": round(lat, 6),
        "lon": round(lon, 6),
        "price": price,
        "sqft": sqft,
        "ppsf": round(price / sqft) if price and sqft else None,
        "beds": listing.get("bedrooms"),
        "baths": listing.get("bathrooms"),
        "year_built": listing.get("yearBuilt"),
        "dom": listing.get("daysOnMarket"),
        "listed": _date(listing.get("listedDate")),
        "removed": _date(listing.get("removedDate")),
        "type": listing.get("propertyType"),
        "price_drop": detect_price_drop(listing),
    }


def rentcast_zips(zip_county):
    """The ZIPs RentCast should cover, from RENTCAST_COUNTIES (default: Gwinnett)."""
    wanted = [c.strip().lower() for c in RENTCAST_COUNTIES.split(",") if c.strip()]
    if "all" in wanted:
        chosen = list(zip_county)
    else:
        chosen = [z for z, c in zip_county.items() if c.lower() in wanted]
    return sorted(chosen, key=lambda z: (zip_county[z] != "Gwinnett", z))


class RentCastStop(Exception):
    """Raised when we must stop calling RentCast for this run."""


def rentcast_get(key, zip_code, status, offset):
    """One request. Returns a list of listings, or raises RentCastStop."""
    params = {"zipCode": zip_code, "status": status, "limit": RENTCAST_PAGE_SIZE, "offset": offset}
    try:
        r = requests.get(RENTCAST_URL, params=params,
                         headers={"X-Api-Key": key, "Accept": "application/json"}, timeout=60)
    except requests.RequestException as e:
        raise RentCastStop(f"network error: {e}")
    if r.status_code in (401, 403):
        raise RentCastStop(f"RentCast refused the request (HTTP {r.status_code}): {r.text[:200]}")
    if r.status_code == 429:
        raise RentCastStop("RentCast rate limit / plan limit reached (HTTP 429)")
    if r.status_code != 200:
        log(f"  ZIP {zip_code} ({status}): HTTP {r.status_code} {r.text[:200]}")
        return []
    data = r.json()
    return data if isinstance(data, list) else []


def update_rentcast(zip_county):
    """
    Two jobs, sharing one request budget:
      1. "On the market now": a fresh snapshot of homes currently for sale
         (status Active) per ZIP, replaced each time, refreshed once a ZIP's
         snapshot is ACTIVE_REFRESH_DAYS old. Saved to data/active_homes.json.
      2. Sold/off-market history (status Inactive), appended to
         data/homes.json without duplicates.
    Returns a dict of counts for meta.json.
    """
    homes_path = DATA / "homes.json"
    active_path = DATA / "active_homes.json"
    state_path = DATA / "rentcast_state.json"
    homes = read_json(homes_path, {"homes": []}).get("homes", [])
    active = read_json(active_path, {"zips": {}}).get("zips", {})
    result = {"changed": False, "homes": len(homes), "added": 0, "used": 0,
              "active_homes": sum(len(v["homes"]) for v in active.values()), "active_zips_refreshed": 0}

    key = os.environ.get("RENTCAST_API_KEY", "").strip()
    if not key:
        log("RentCast: no RENTCAST_API_KEY set, skipping (map will use Redfin data only)")
        if not homes_path.exists():
            write_json_if_changed(homes_path, {"homes": []}, compact=True)
        if not active_path.exists():
            write_json_if_changed(active_path, {"zips": {}}, compact=True)
        return result

    zips = rentcast_zips(zip_county)
    if not zips:
        log(f"RentCast: RENTCAST_COUNTIES={RENTCAST_COUNTIES!r} matches no ZIPs; skipping")
        return result

    state = read_json(state_path, {})
    today = dt.date.today()
    month = today.strftime("%Y-%m")
    if state.get("month") != month:
        state["month"], state["requests_this_month"] = month, 0
    month_left = max(0, MAX_REQUESTS_PER_MONTH - state.get("requests_this_month", 0))
    budget = min(MAX_REQUESTS_PER_RUN, month_left)
    log(f"RentCast: covering {len(zips)} ZIPs ({RENTCAST_COUNTIES}); budget this run = {budget} requests "
        f"(per-run cap {MAX_REQUESTS_PER_RUN}, {month_left} left this month of {MAX_REQUESTS_PER_MONTH})")

    used = 0
    stop_reason = "budget used up"
    active_changed = False
    try:
        # ---- 1. On the market now (oldest snapshot first) ----
        cutoff = (today - dt.timedelta(days=ACTIVE_REFRESH_DAYS)).isoformat()
        due = sorted((z for z in zips if active.get(z, {}).get("fetched", "") <= cutoff),
                     key=lambda z: active.get(z, {}).get("fetched", ""))
        for z in due:
            if used >= budget:
                break
            snapshot, offset = [], 0
            while True:
                if used >= budget:
                    snapshot = None  # ran out mid-ZIP: keep the old snapshot
                    break
                page = rentcast_get(key, z, "Active", offset)
                used += 1
                snapshot.extend(h for h in (to_home(l, zip_county) for l in page) if h)
                if len(page) < RENTCAST_PAGE_SIZE:
                    break
                offset += RENTCAST_PAGE_SIZE
            if snapshot is None:
                break
            active[z] = {"fetched": today.isoformat(), "homes": snapshot}
            active_changed = True
            result["active_zips_refreshed"] += 1
            log(f"  ZIP {z}: {len(snapshot)} homes on the market now")

        # ---- 2. Sold / off-market history, continuing where we left off ----
        seen = {h["id"] for h in homes}
        nxt = state.get("next_zip")
        idx = zips.index(nxt) if nxt in zips else 0
        offset = state.get("offset", 0) if nxt in zips else 0
        zips_done = 0
        while used < budget and zips_done < len(zips):
            z = zips[idx]
            page = rentcast_get(key, z, "Inactive", offset)
            used += 1
            new_here = 0
            for listing in page:
                h = to_home(listing, zip_county)
                if h and h["id"] not in seen:
                    seen.add(h["id"])
                    homes.append(h)
                    new_here += 1
            result["added"] += new_here
            log(f"  ZIP {z} (sold/off-market, offset {offset}): {len(page)} listings, {new_here} new")
            if len(page) == RENTCAST_PAGE_SIZE:
                offset += RENTCAST_PAGE_SIZE  # more pages for this ZIP; continue there
            else:
                offset, idx, zips_done = 0, (idx + 1) % len(zips), zips_done + 1
        if zips_done >= len(zips):
            stop_reason = "went through every ZIP"
        state["next_zip"], state["offset"] = zips[idx], offset
    except RentCastStop as e:
        used += 1  # count the refused request too, to be safe
        stop_reason = str(e)

    state.pop("zip_index", None)
    state["requests_this_month"] = state.get("requests_this_month", 0) + used
    runs = state.get("runs", [])
    runs.append({"date": today.isoformat(), "requests": used, "added": result["added"],
                 "active_zips_refreshed": result["active_zips_refreshed"]})
    state["runs"] = runs[-60:]
    log(f"RentCast: used {used} request(s) this run, {state['requests_this_month']} this month; "
        f"{result['active_zips_refreshed']} ZIP snapshot(s) of homes for sale; {result['added']} new sold/off-market homes; "
        f"stopped because: {stop_reason}")

    # Keep only snapshots for ZIPs we still cover.
    active = {z: v for z, v in active.items() if z in zips}
    homes.sort(key=lambda h: (h.get("removed") or "", h["id"]))
    changed = write_json_if_changed(homes_path, {"homes": homes}, compact=True)
    changed |= write_json_if_changed(active_path, {"zips": dict(sorted(active.items()))}, compact=True)
    if used:
        write_json_if_changed(state_path, state)
    result.update(changed=changed or bool(used), homes=len(homes), used=used,
                  active_homes=sum(len(v["homes"]) for v in active.values()))
    return result


# ---------------------------------------------------------------------------
# 4. Meta + main
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rebuild-boundaries", action="store_true", help="re-create the county/ZIP shapes")
    ap.add_argument("--census-dir", help="folder with already-downloaded TIGER zip files")
    ap.add_argument("--skip-redfin", action="store_true", help="(testing) don't download Redfin data")
    args = ap.parse_args()

    DATA.mkdir(exist_ok=True)
    if args.rebuild_boundaries or not (DATA / "counties.geojson").exists() or not (DATA / "zips.geojson").exists():
        build_boundaries(args.census_dir)
    zip_county = load_zip_county_map()

    meta = read_json(DATA / "meta.json", {})
    changed = False
    if not args.skip_redfin:
        c, n_counties, n_zips, latest = update_redfin(zip_county)
        changed |= c
        meta["redfin_latest_month"] = latest
        meta.setdefault("counts", {}).update({"counties": n_counties, "zips": n_zips})

    rc = update_rentcast(zip_county)
    changed |= rc["changed"]
    meta.setdefault("counts", {}).update({"homes": rc["homes"], "active_homes": rc["active_homes"]})
    meta["rentcast"] = {
        "enabled": bool(os.environ.get("RENTCAST_API_KEY", "").strip()),
        "counties": RENTCAST_COUNTIES,
        "requests_last_run": rc["used"],
        "homes_added_last_run": rc["added"],
        "active_zips_refreshed_last_run": rc["active_zips_refreshed"],
        "max_requests_per_run": MAX_REQUESTS_PER_RUN,
        "max_requests_per_month": MAX_REQUESTS_PER_MONTH,
    }
    meta["counts"]["zip_boundaries"] = len(zip_county)
    meta["sources"] = ["Redfin Data Center", "RentCast", "U.S. Census TIGER/Line", "OpenStreetMap"]

    # Only bump the date when the data actually changed, so the weekly job
    # doesn't make an empty commit just to update a timestamp.
    if changed or "last_updated" not in meta:
        meta["last_updated"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        write_json_if_changed(DATA / "meta.json", meta)
        log(f"Data changed; meta.json updated ({meta['last_updated']})")
    else:
        log("No data changes this run")


if __name__ == "__main__":
    main()
