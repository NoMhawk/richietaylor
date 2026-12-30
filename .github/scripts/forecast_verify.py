#!/usr/bin/env python3
"""RichBot forecast verification.

Checks what the RichBot forecast page (richietaylor.net/forecast/) predicted against
what actually happened at the nearest airports with weather reports (METARs):
Exeter (EGTE) and Yeovilton (EGDY). Dunkeswell has no METAR of its own, but the
airfield has a Davis Vantage Pro2 station on site, published through WeatherLink. Its
public feed is logged every 10 minutes by dunkeswell_logger.py (its own workflow, because
GitHub drops most hourly scheduled runs) and used here as a third check (station "DUNK"),
for wind, gusts and rain only: it has no cloud or visibility sensor.

Run by .github/workflows/forecast-verify.yml every hour. Each run:
  1. Snapshot  - twice a day (a morning and an afternoon/evening slot), opens the live
                 page in a headless browser and saves window.richbotSnapshot()
                 (exactly what staff see). The first run in each slot takes it.
  2. Observe   - downloads the last 30 hours of METARs for both airports.
                 Dunkeswell readings are already in dunkeswell/ (see above).
  3. Pair      - matches every forecast hour that is now in the past with the
                 nearest METAR (within 30 min), per airport. Hours after the local
                 sunset hour are marked daylight=0 and left out of the statistics.
  4. Summarise - writes summary.json, read by richietaylor.net/forecast/accuracy/
                 and by the weekly review agent.

All data lives on the `forecast-data` branch (checked out into --data).
"""
import argparse
import csv
import json
import math
import os
import re
import sys
import time
import urllib.request
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo

PAGE_URL = "https://richietaylor.net/forecast/"
STATIONS = {"EGTE": "Exeter", "EGDY": "Yeovilton"}          # METAR airports (also used by jumpable_days.py)
# Dunkeswell's own Davis station. The public WeatherLink embed feed (undocumented, no login)
# behind https://www.dunkeswell.co.uk/weather. Current reading only, no history.
DUNK = "DUNK"
DUNK_FEED = "https://www.weatherlink.com/embeddablePage/getData/14d0f62d866a442d8b14b97a2aa75356"
DUNK_DIR = "dunkeswell"         # dunkeswell/YYYY-MM-DD.json on forecast-data, written by dunkeswell_logger.py
DUNK_MAX_AGE_MIN = 30           # ignore the reading if the station has not reported for this long
DUNK_RAIN_GAP_MIN = 120         # logged "rain" = daily total went up since a reading no more than this old
DUNK_RAIN_WINDOW_MIN = 60       # scored rain = the total went up at any point in the hour before. The
                                # forecast's rain chance also covers the hour before. See judge_dunk_rain().
DUNK_RAIN_BASE_GAP_MIN = 30     # ...measured from a reading no more than this much older than that hour
# The Met Office's own automatic station at Dunkeswell Aerodrome (252 m, a different mast from
# the Davis). Met Office Weather DataHub "Land Observations" API, free plan (360 calls a day),
# key in the METOFFICE_API_KEY secret. Hourly, with a real gust every hour, and the API keeps
# the last 48 hours, so runs GitHub drops are filled in by the next one. Logged and paired as
# station "DKMO", shown on its own, and kept out of the overall figures until we have seen
# how it compares with the Davis and the airports over a few weeks.
DKMO = "DKMO"
MO_API = "https://data.hub.api.metoffice.gov.uk/observation-land/1"
MO_LAT, MO_LON = 50.860, -3.239
MO_DIR = "metoffice"            # metoffice/YYYY-MM-DD.json on forecast-data
CHECK_STATIONS = {**STATIONS, DUNK: "Dunkeswell", DKMO: "Dunkeswell (Met Office)"}
WIND_RAIN_ONLY = {DUNK, DKMO}   # no cloud sensor in the feed: jump call on wind and rain only
RESCORED = {*STATIONS, DUNK}    # saved hours are re-judged every run, so their day rows are re-scored too
OVERALL_EXCLUDE = {DKMO}        # on trial: by-station figures only
AIRFIELD_ELEV_FT = 833          # Dunkeswell, 254 m
LOCAL_TZ = ZoneInfo("Europe/London")
# Snapshot slots: (file label hour, first UTC hour, last UTC hour). GitHub's scheduler
# skips most runs and starts others hours late, so each slot covers half the day and
# the first run inside it takes the snapshot, rather than needing a run near 06/18.
SNAPSHOT_SLOTS_UTC = ((6, 0, 11), (18, 12, 23))   # morning-of and evening-before forecasts
KEEP_SNAPSHOT_DAYS = 10         # a 7-day forecast is fully verified after 8 days
MATCH_WINDOW_MIN = 30
LAT, LON = 50.880, -3.230

# Same operating rules as assessHour() in forecast/index.html
OPS_WIND_MPH = 23
LOW_BASE_FT = 2000
POOR_VIS_KM = 3
HEAVY_CLOUD_PCT = 90          # forecast "solid" cloud (CONFIG.solidCloudPct); kept for the summary
# Cloud rule (v5.7, proposal for the DZ to confirm). On the airport reports "solid" means an
# overcast (OVC) or sky-obscured (VV) layer below CLOUD_TOP_FT: no blue showing.
SOLID_BASE_FT = 3500          # solid: jumpable with a ceiling of at least this
SOLID_LOW_BASE_FT = 2500      # ...or at least this when the wind and gusts are light
SCT_LOW_FT = 1500             # scoring only (Rich, 26 Dec 2026): scattered cloud below this is a no,
                              # few (FEW) is fine. See rejudge_cloud().
LIGHT_WIND_MPH = 17           # CONFIG.lightWindMph (the AFF limit, 15 kt)
CLOUD_TOP_FT = 15000          # CONFIG.cloudTopFt: cloud above this doesn't matter
JUMP_CALL_MIN_SCORE = 30      # scoring only (Rich, 30 Dec 2026): an hour counts as a "yes" from this score up,
                              # because the DZ wouldn't open on a 20% forecast. Before, any score above 0 did.
RAIN_PROB_PCT = 40            # forecast/index.html CONFIG.rainLimitPct (50 until v5.4, 25 until v5.8)

COVER_PCT = {"SKC": 0, "CLR": 0, "NSC": 0, "NCD": 0, "CAVOK": 0,
             "FEW": 19, "SCT": 44, "BKN": 75, "OVC": 100, "OVX": 100, "VV": 100}
CEILING_COVERS = {"BKN", "OVC", "OVX", "VV"}
BASE_COVERS = {"SCT", "BKN", "OVC", "OVX", "VV"}   # 3+ oktas: what a forecast "cloudbase" means
MODELS = ["ecmwf_ifs025", "gfs_seamless", "icon_seamless", "meteofrance_seamless",
          "ukmo_seamless"]   # Met Office UK model: logged for comparison, weight 0 on the page (on trial)
LEAD_BUCKETS = [("same_day", 0, 14), ("next_day", 14, 38), ("day_2", 38, 62), ("day_3_plus", 62, 10_000)]

PAIR_FIELDS = [
    "issued", "revision", "lead_h", "valid", "station",
    "fc_ws", "ob_ws", "fc_wg", "ob_wg", "fc_dir", "ob_dir",
    "fc_base_state", "fc_base_ft", "fc_base_est", "ob_base_ft", "ob_ceiling_ft", "ob_lowest_ft",
    "fc_cloud", "ob_cloud", "fc_rain_prob", "ob_rain", "fc_vis", "ob_vis", "fc_fog", "ob_fog",
    "fc_score", "fc_issues", "ob_issues", "fc_jumpable", "ob_jumpable", "ob_raw", "daylight",
    "ob_base_est_ft", "ob_rain_mm",
] + [f"m_{m}_{f}" for m in MODELS for f in ("ws", "wg")]
DAY_FIELDS = ["issued", "revision", "date", "lead_days", "station", "fc_likelihood", "ob_pct", "ob_hours"]


# ----------------------------------------------------------------------------- helpers
def http_json(url, tries=3, headers=None):
    """GET JSON, retrying brief outages (free APIs sometimes refuse or time out at busy times)."""
    req = urllib.request.Request(url, headers={"User-Agent": "richbot-forecast-verify", **(headers or {})})
    for attempt in range(1, tries + 1):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except Exception as e:
            if attempt == tries:
                raise
            wait = 10 * attempt
            print(f"http: {e} - retrying in {wait}s ({url.split('?')[0]})")
            time.sleep(wait)


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")


def read_csv(path):
    if not Path(path).exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_csv(path, fields, rows):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def num(v):
    if v in (None, ""):
        return None
    try:
        return float(v)
    except ValueError:
        return None


def local_to_utc(t):
    """'2026-11-25T11:00' (Europe/London) -> aware UTC datetime."""
    return datetime.fromisoformat(t).replace(tzinfo=LOCAL_TZ).astimezone(timezone.utc)


def kt_to_mph(kt):
    return None if kt is None else round(kt * 1.15078)


def angle_diff(a, b):
    d = abs(a - b) % 360
    return 360 - d if d > 180 else d


# ----------------------------------------------------------------------------- 1. snapshot
def snapshot_slot(now, force):
    if force:
        return now.hour
    for slot, first, last in SNAPSHOT_SLOTS_UTC:
        if first <= now.hour <= last:
            return slot
    return None


def take_snapshot(data_dir, now, force=False):
    slot = snapshot_slot(now, force)
    if slot is None:
        print("snapshot: not a snapshot slot, skipping")
        return
    out = data_dir / "snapshots" / f"{now:%Y-%m-%d}T{slot:02d}Z.json"
    if out.exists():
        print(f"snapshot: {out.name} already taken")
        return
    from playwright.sync_api import sync_playwright  # only needed for snapshots
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(f"{PAGE_URL}?verify={int(now.timestamp())}", wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_function("window.richbotReady === true", timeout=120_000)
        snap = page.evaluate("window.richbotSnapshot()")
        browser.close()
    write_json(out, snap)
    print(f"snapshot: saved {out.name} ({snap['revision']}, {len(snap['hours'])} hours)")


# ----------------------------------------------------------------------------- 2. observe
METAR_ELEV_FT = {"EGTE": 102, "EGDY": 75}   # airport heights, for re-judging stored reports
TREND_RE = re.compile(r"\b(?:TEMPO|BECMG|NOSIG|RMK)\b")
SOLID_RE = re.compile(r"\b(?:OVC|VV)(\d{3}|///)")
SCT_RE = re.compile(r"\bSCT(\d{3})")


def solid_cloud_issue(solid, ceiling, ws, wg):
    """The v5.7 cloud rule for one report, given the ceiling (lowest BKN/OVC/VV, ft above
    Dunkeswell): returns "lowbase", "cloud" or None. A ceiling under LOW_BASE_FT is out; solid
    (overcast) cloud needs SOLID_BASE_FT, or SOLID_LOW_BASE_FT when wind and gusts are light."""
    if ceiling is not None and ceiling < LOW_BASE_FT:
        return "lowbase"
    if solid:
        light = (ws or 0) <= LIGHT_WIND_MPH and (wg or ws or 0) <= LIGHT_WIND_MPH
        need = SOLID_LOW_BASE_FT if light else SOLID_BASE_FT
        if ceiling is None or ceiling < need:
            return "cloud"
    return None


def solid_from_raw(raw, station):
    """True when the raw METAR (before any trend or remarks) has an overcast or sky-obscured
    layer below CLOUD_TOP_FT above Dunkeswell."""
    if not raw or station not in METAR_ELEV_FT:
        return False
    body = TREND_RE.split(raw)[0]
    for h in SOLID_RE.findall(body):
        if h == "///" or int(h) * 100 + METAR_ELEV_FT[station] - AIRFIELD_ELEV_FT < CLOUD_TOP_FT:
            return True
    return False


def low_scattered(raw, station):
    """True when the raw METAR (before any trend or remarks) has scattered cloud lower than
    SCT_LOW_FT above Dunkeswell."""
    if not raw or station not in METAR_ELEV_FT:
        return False
    return any(int(h) * 100 + METAR_ELEV_FT[station] - AIRFIELD_ELEV_FT < SCT_LOW_FT
               for h in SCT_RE.findall(TREND_RE.split(raw)[0]))


def rejudge_cloud(issues, raw, station, ceiling, ws, wg):
    """Re-judge a stored airport report on the current cloud rule. Keeps the wind, rain,
    fog and visibility issues and replaces the cloud ones.

    The low scattered cloud rule lives here, not in parse_metar(), on purpose: the forecast
    page reads the "issues" parse_metar() saves (airports/latest.json, observations/) to adjust
    the next 3 hours, and the jumpable-days tally uses it too. Here it changes the scoring only."""
    keep = [i for i in issues if i not in ("lowbase", "cloud")]
    c = solid_cloud_issue(solid_from_raw(raw, station), num(ceiling), num(ws), num(wg))
    if c != "lowbase" and low_scattered(raw, station):
        c = "lowbase"
    return keep + ([c] if c else [])


def parse_metar(m):
    station = m["icaoId"]
    raw = m.get("rawOb", "")
    t = datetime.fromisoformat(m["reportTime"].replace("Z", "+00:00"))
    elev_ft = (m.get("elev") or 0) * 3.28084
    cavok = "CAVOK" in raw

    wdir = m.get("wdir")
    wdir = wdir if isinstance(wdir, (int, float)) else None      # 'VRB' -> None
    ws = kt_to_mph(m.get("wspd"))
    wg = kt_to_mph(m.get("wgst")) if m.get("wgst") else None     # only reported when gusty

    vis = m.get("visib")
    if cavok:
        vis_km = 10.0
    elif isinstance(vis, str):
        vis_km = min(10.0, float(vis.rstrip("+")) * 1.609)
    elif isinstance(vis, (int, float)):
        vis_km = min(10.0, vis * 1.609)
    else:
        vis_km = None

    ceiling = lowest = base_sct = None
    cloud_pct = 0
    solid = False
    for layer in ([] if cavok else (m.get("clouds") or [])):
        cover, base = layer.get("cover"), layer.get("base")
        cloud_pct = max(cloud_pct, COVER_PCT.get(cover, 0))
        if base is None:
            if cover in ("OVC", "OVX", "VV"):
                solid = True
            continue
        agl = max(0, round(base + elev_ft - AIRFIELD_ELEV_FT))   # height above Dunkeswell
        if cover in ("OVC", "OVX", "VV") and agl < CLOUD_TOP_FT:
            solid = True
        lowest = agl if lowest is None else min(lowest, agl)
        if cover in BASE_COVERS:
            base_sct = agl if base_sct is None else min(base_sct, agl)
        if cover in CEILING_COVERS:
            ceiling = agl if ceiling is None else min(ceiling, agl)

    # present weather, ignoring "in the vicinity" (VC) and "recent" (RE) groups
    wx = [tok for tok in (m.get("wxString") or "").split() if not tok.startswith(("VC", "RE"))]
    wx_s = " ".join(wx)
    rain = bool(re.search(r"RA|DZ|SN|GR|GS|PL|TS|SH", wx_s))
    fog = ("FG" in wx_s) or (vis_km is not None and vis_km < 1) or ("BR" in wx_s and vis_km is not None and vis_km < 5)

    issues = []
    if (ws or 0) > OPS_WIND_MPH or (wg or 0) > OPS_WIND_MPH:
        issues.append("wind")
    if rain:
        issues.append("rain")
    if fog:
        issues.append("fog")
    elif vis_km is not None and vis_km < POOR_VIS_KM:
        issues.append("vis")
    c = solid_cloud_issue(solid, ceiling, ws, wg)
    if c:
        issues.append(c)

    return {
        "station": station, "time": t.strftime("%Y-%m-%dT%H:%MZ"),
        "ws": ws, "wg": wg, "dir": wdir, "vis": None if vis_km is None else round(vis_km, 1),
        "base": base_sct, "ceiling": ceiling, "lowest": lowest, "cloud": cloud_pct,
        "rain": rain, "fog": fog, "issues": issues, "raw": raw,
    }


def collect_observations(data_dir):
    url = f"https://aviationweather.gov/api/data/metar?ids={','.join(STATIONS)}&hours=30&format=json"
    added = 0
    by_day = {}
    for m in http_json(url):
        try:
            ob = parse_metar(m)
        except Exception as e:  # one bad report must not stop the run
            print(f"observe: skipped report ({e}): {m.get('rawOb')}")
            continue
        by_day.setdefault(ob["time"][:10], []).append(ob)
    for day, obs in by_day.items():
        path = data_dir / "observations" / f"{day}.json"
        store = read_json(path, {})
        for ob in obs:
            st = store.setdefault(ob["station"], {})
            if ob["time"] not in st:
                added += 1
            st[ob["time"]] = ob
        write_json(path, store)
    print(f"observe: {added} new reports")


def dew_point_c(temp_c, rh):
    """Magnus formula."""
    a, b = 17.62, 243.12
    g = math.log(max(rh, 1) / 100) + a * temp_c / (b + temp_c)
    return b * g / (a - g)


def parse_dunkeswell(d, previous=None):
    """One reading from the WeatherLink embed feed -> the same shape as parse_metar().

    Measured directly: wind (current), gusts (only when the day's top gust happened in the
    last hour - the feed has no current gust), rain (the day's total went up since the
    previous logged reading; scoring uses the whole hour instead, see judge_dunk_rain()).
    No cloud or visibility sensor: cloud fields stay empty and the jump call uses wind, gusts and rain only. base_est is a rough cloudbase from the
    temperature / dew point spread (about 400 ft per degree C), logged for reference only.
    """
    def f(k):
        v = d.get(k)
        try:
            return None if v in (None, "", "--") else float(str(v).replace(",", ""))
        except ValueError:
            return None

    t = datetime.fromtimestamp(d["lastReceived"] / 1000, timezone.utc)
    to_kt = {"knots": 1.0, "mph": 1 / 1.15078, "km/h": 1 / 1.852, "m/s": 1.94384}.get(d.get("windUnits"), 1.0)
    kt = lambda v: None if v is None else v * to_kt
    temp = f("temperature")
    if temp is not None and "F" in (d.get("tempUnits") or ""):
        temp = (temp - 32) * 5 / 9
    rh = f("humidity")
    rain_total = f("rain")
    if rain_total is not None and d.get("rainUnits") == "in":
        rain_total *= 25.4

    ws = kt_to_mph(kt(f("wind")))
    wg = None
    gust_at = d.get("gustAt")
    if gust_at and f("gust") is not None:
        gust_t = datetime.fromtimestamp(gust_at / 1000, timezone.utc)
        if timedelta(0) <= t - gust_t <= timedelta(minutes=60):
            wg = kt_to_mph(kt(f("gust")))
    wdir = d.get("windDirection")
    wdir = wdir if isinstance(wdir, (int, float)) else None

    rain = False
    if previous and rain_total is not None and previous.get("rain_mm") is not None:
        prev_t = datetime.strptime(previous["time"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
        same_day = prev_t.astimezone(LOCAL_TZ).date() == t.astimezone(LOCAL_TZ).date()
        if same_day and timedelta(0) < t - prev_t <= timedelta(minutes=DUNK_RAIN_GAP_MIN):
            rain = rain_total > previous["rain_mm"] + 0.05

    dew = base_est = None
    if temp is not None and rh:
        dew = dew_point_c(temp, rh)
        base_est = max(0, round((temp - dew) * 400 / 100) * 100)

    issues = []
    if (ws or 0) > OPS_WIND_MPH or (wg or 0) > OPS_WIND_MPH:
        issues.append("wind")
    if rain:
        issues.append("rain")

    raw = (f"{d.get('wind')}{d.get('windUnits', '')} {wdir} gust {d.get('gust')} "
           f"T{d.get('temperature')} RH{d.get('humidity')} rain {d.get('rain')} QNH {d.get('barometer')}")
    return {
        "station": DUNK, "time": t.strftime("%Y-%m-%dT%H:%MZ"),
        "ws": ws, "wg": wg, "dir": wdir, "vis": None,
        "base": None, "ceiling": None, "lowest": None, "cloud": None, "base_est": base_est,
        "rain": rain, "fog": False, "issues": issues, "raw": raw,
        "temp_c": None if temp is None else round(temp, 1), "rh": rh,
        "dew_c": None if dew is None else round(dew, 1), "rain_mm": rain_total,
        "pressure_hpa": f("barometer"),
    }


def dunk_rain_added(prev, cur):
    """Rain (mm) between two readings. The gauge's running total restarts at local midnight."""
    a, b = prev.get("rain_mm"), cur.get("rain_mm")
    if a is None or b is None:
        return 0.0
    if b >= a:
        return b - a
    new_day = prev["_t"].astimezone(LOCAL_TZ).date() != cur["_t"].astimezone(LOCAL_TZ).date()
    return b if new_day else 0.0


def judge_dunk_rain(readings):
    """Re-judge rain on Dunkeswell's readings (sorted by time) for scoring: wet when the gauge rose
    at any point in the hour before the reading. Sets rain_hour_mm, rain and issues in memory only.

    The saved "rain" only says whether the total moved since the reading about 10 minutes before.
    The gauge counts in 0.2 mm steps, so in light or steady rain that is usually "no", and most wet
    hours were marked dry (until 28 Dec 2026). The saved files keep that original value."""
    times = [ob["_t"] for ob in readings]
    added = [0.0] + [dunk_rain_added(a, b) for a, b in zip(readings, readings[1:])]
    for i, ob in enumerate(readings):
        start = ob["_t"] - timedelta(minutes=DUNK_RAIN_WINDOW_MIN)
        # Start from the reading nearest an hour before (they come about every 10 minutes).
        j = bisect_left(times, start)
        if j > 0 and start - times[j - 1] <= times[j] - start:
            j -= 1
        # Across a gap in the log, count from the last reading before it if that is recent enough.
        if times[j] - start > timedelta(minutes=10) and j > 0 \
                and start - times[j - 1] <= timedelta(minutes=DUNK_RAIN_BASE_GAP_MIN):
            j -= 1
        mm = round(sum(added[j + 1:i + 1]), 1)
        ob["rain_hour_mm"] = mm
        ob["rain"] = mm > 0.05
        ob["issues"] = [x for x in ob.get("issues") or [] if x != "rain"] + (["rain"] if ob["rain"] else [])


def collect_dunkeswell(data_dir, now):
    d = http_json(DUNK_FEED)
    t = datetime.fromtimestamp(d["lastReceived"] / 1000, timezone.utc)
    age = (now - t).total_seconds() / 60
    if age > DUNK_MAX_AGE_MIN:
        print(f"dunkeswell: station last reported {age:.0f} min ago, not logged")
        return
    previous = None
    for day in sorted({t.strftime("%Y-%m-%d"), (t - timedelta(days=1)).strftime("%Y-%m-%d")}):
        for ob in read_json(data_dir / DUNK_DIR / f"{day}.json", {}).values():
            if ob["time"] < t.strftime("%Y-%m-%dT%H:%MZ") and (previous is None or ob["time"] > previous["time"]):
                previous = ob
    ob = parse_dunkeswell(d, previous)
    path = data_dir / DUNK_DIR / f"{ob['time'][:10]}.json"
    store = read_json(path, {})
    new = ob["time"] not in store
    store[ob["time"]] = ob
    write_json(path, store)
    print(f"dunkeswell: {'logged' if new else 'updated'} {ob['time']} - {ob['raw']}")


MO_RAIN_CODES = set(range(9, 31))   # Met Office weather codes 9-30: rain, sleet, hail, snow, thunder


def parse_metoffice(d):
    """One hour from the DataHub Land Observations API -> the same shape as parse_metar().
    Wind and gust come in m/s, visibility in metres. The gust is the station's own measured
    gust for that hour (the API does not say over how long it is taken)."""
    ms_to_mph = lambda v: None if v is None else round(v * 2.23694)
    t = datetime.fromisoformat(d["datetime"].replace("Z", "+00:00"))
    ws, wg = ms_to_mph(d.get("wind_speed")), ms_to_mph(d.get("wind_gust"))
    points = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    wdir = d.get("wind_direction")
    wdir = points.index(wdir) * 22.5 if wdir in points else None
    vis = d.get("visibility")
    code = d.get("weather_code")
    rain = code in MO_RAIN_CODES
    issues = []
    if (ws or 0) > OPS_WIND_MPH or (wg or 0) > OPS_WIND_MPH:
        issues.append("wind")
    if rain:
        issues.append("rain")
    raw = (f"{d.get('wind_speed')}m/s {d.get('wind_direction')} gust {d.get('wind_gust')} "
           f"vis {vis} wx {code} T{d.get('temperature')} RH{d.get('humidity')} MSLP {d.get('mslp')}")
    return {
        "station": DKMO, "time": t.strftime("%Y-%m-%dT%H:%MZ"),
        "ws": ws, "wg": wg, "dir": wdir, "vis": None if vis is None else round(min(vis / 1000, 10.0), 1),
        "base": None, "ceiling": None, "lowest": None, "cloud": None,
        "rain": rain, "fog": False, "issues": issues, "raw": raw,
        "temp_c": d.get("temperature"), "rh": d.get("humidity"), "weather_code": code,
    }


def geohash_latlon(gh):
    """Centre of a geohash cell -> (lat, lon)."""
    chars = "0123456789bcdefghjkmnpqrstuvwxyz"
    lat, lon, even = [-90.0, 90.0], [-180.0, 180.0], True
    for c in gh:
        bits = chars.index(c)
        for i in range(4, -1, -1):
            rng = lon if even else lat
            mid = (rng[0] + rng[1]) / 2
            rng[0 if bits >> i & 1 else 1] = mid
            even = not even
    return (lat[0] + lat[1]) / 2, (lon[0] + lon[1]) / 2


def collect_metoffice(data_dir):
    """Met Office Dunkeswell Aerodrome: last 48 hours, one call per run (plus one the first time
    to look up the station's geohash, which is then saved in metoffice/site.json)."""
    key = os.environ.get("METOFFICE_API_KEY")
    if not key:
        print("metoffice: no METOFFICE_API_KEY, skipped")
        return
    hdr = {"apikey": key, "accept": "application/json"}
    site_path = data_dir / MO_DIR / "site.json"
    site = read_json(site_path, {})
    if not site.get("geohash"):
        # the API refuses (HTTP 400) coordinates with more than 2 decimal places
        near = http_json(f"{MO_API}/nearest?lat={MO_LAT:.2f}&lon={MO_LON:.2f}", headers=hdr)
        site = near[0] if isinstance(near, list) else near
        print(f"metoffice: nearest station {site}")
        # The API gives no station name, so check the station's geohash is at the airfield.
        la, lo = geohash_latlon(site["geohash"])
        km = math.hypot((la - MO_LAT) * 111.2, (lo - MO_LON) * 111.2 * math.cos(math.radians(MO_LAT)))
        if km > 3:
            print(f"metoffice: nearest station is {km:.1f} km away, not Dunkeswell; not logged", file=sys.stderr)
            return
        write_json(site_path, site)
    added = 0
    by_day = {}
    for h in http_json(f"{MO_API}/{site['geohash']}", headers=hdr):
        try:
            ob = parse_metoffice(h)
        except Exception as e:
            print(f"metoffice: skipped hour ({e}): {h}")
            continue
        by_day.setdefault(ob["time"][:10], []).append(ob)
    for day, obs in by_day.items():
        path = data_dir / MO_DIR / f"{day}.json"
        store = read_json(path, {})
        for ob in obs:
            added += ob["time"] not in store
            store[ob["time"]] = ob
        write_json(path, store)
    print(f"metoffice: {added} new hours")


MO_COMPARE_DAYS = 7             # how far back latest.json compares the Met Office mast with the Davis
MO_COMPARE_GAP_MIN = 10         # a Davis reading this close to the Met Office hour counts as a match


def write_metoffice_latest(data_dir, now):
    """metoffice/latest.json, read by the forecast page's "Live at Dunkeswell" panel: the newest
    Met Office reading, plus how its wind has compared with the Davis over the last week, so the
    page can say how far apart the two masts read. Readings only: the API key never goes in it."""
    obs = load_observations(data_dir)
    mo = sorted((o for o in obs[DKMO] if o["_t"] >= now - timedelta(days=MO_COMPARE_DAYS)), key=lambda o: o["_t"])
    if not mo:
        print("metoffice: nothing to put in latest.json")
        return
    davis = obs[DUNK]
    diffs = []
    for o in mo:
        best = None
        for d in davis:
            gap = abs((d["_t"] - o["_t"]).total_seconds()) / 60
            if gap <= MO_COMPARE_GAP_MIN and (best is None or gap < best[0]):
                best = (gap, d)
        if best and o["ws"] is not None and best[1]["ws"] is not None:
            diffs.append((o["ws"], best[1]["ws"]))
    latest = {k: v for k, v in mo[-1].items() if not k.startswith("_")}
    out = {
        "written": now.strftime("%Y-%m-%dT%H:%MZ"),
        "station": "Dunkeswell Aerodrome (Met Office)",
        "latest": latest,
        "vs_davis": {
            "days": MO_COMPARE_DAYS,
            "hours": len(diffs),
            "mo_mean_ws_mph": round(mean(a for a, _ in diffs), 1) if diffs else None,
            "davis_mean_ws_mph": round(mean(b for _, b in diffs), 1) if diffs else None,
            "mean_diff_mph": round(mean(a - b for a, b in diffs), 1) if diffs else None,
        },
    }
    write_json(data_dir / MO_DIR / "latest.json", out)
    print(f"metoffice: latest.json {latest['time']}, {len(diffs)} hours matched with the Davis")


def load_observations(data_dir):
    obs = {s: [] for s in CHECK_STATIONS}
    for path in sorted((data_dir / "observations").glob("*.json")):
        for station, reports in read_json(path, {}).items():
            for ob in reports.values():
                ob["_t"] = datetime.strptime(ob["time"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
                ob["issues"] = rejudge_cloud(ob.get("issues") or [], ob.get("raw"), station,
                                             ob.get("ceiling"), ob.get("ws"), ob.get("wg"))
                obs.setdefault(station, []).append(ob)
    for path in sorted((data_dir / DUNK_DIR).glob("*.json")):
        for ob in read_json(path, {}).values():
            ob["_t"] = datetime.strptime(ob["time"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
            obs[DUNK].append(ob)
    obs[DUNK].sort(key=lambda ob: ob["_t"])
    judge_dunk_rain(obs[DUNK])
    for path in sorted((data_dir / MO_DIR).glob("????-??-??.json")):
        for ob in read_json(path, {}).values():
            ob["_t"] = datetime.strptime(ob["time"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
            obs[DKMO].append(ob)
    return obs


def nearest(reports, when):
    best = None
    for ob in reports:
        gap = abs((ob["_t"] - when).total_seconds()) / 60
        if gap <= MATCH_WINDOW_MIN and (best is None or gap < best[0]):
            best = (gap, ob)
    return best[1] if best else None


# ----------------------------------------------------------------------------- 3. pair
def fetch_sunset_hours(data_dir):
    """Local sunset hour per date (the page scores 08:00 to the sunset hour).
    Saved to sunset.json so a failed fetch only delays new day rows instead of stopping the run."""
    path = data_dir / "sunset.json"
    cached = read_json(path, {})
    url = (f"https://api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}"
           f"&daily=sunset&timezone=Europe/London&past_days=14&forecast_days=1")
    try:
        d = http_json(url)["daily"]
        cached.update({date: int(s[11:13]) for date, s in zip(d["time"], d["sunset"])})
        write_json(path, cached)
    except Exception as e:
        print(f"sunset: fetch failed ({e}), using {len(cached)} saved dates", file=sys.stderr)
    return cached


def rejudge_dunk_rows(rows, readings):
    """Re-mark saved Dunkeswell hours from the saved gauge readings (see judge_dunk_rain()).
    An hour whose reading can't be found keeps the mark it has."""
    times = [ob["_t"] for ob in readings]
    window = timedelta(minutes=MATCH_WINDOW_MIN)
    for row in rows:
        when = local_to_utc(row["valid"])
        ob = nearest(readings[bisect_left(times, when - window):bisect_right(times, when + window)], when)
        if not ob:
            continue
        iss = [i for i in str(row.get("ob_issues") or "").split("/") if i and i != "rain"]
        if ob["rain"]:
            iss.append("rain")
        row["ob_rain"] = int(ob["rain"])
        row["ob_rain_mm"] = ob["rain_hour_mm"]
        row["ob_issues"] = "/".join(iss)
        row["ob_jumpable"] = int(not iss)


def build_pairs(data_dir, now):
    obs = load_observations(data_dir)
    sunset = fetch_sunset_hours(data_dir)
    pairs_dir = data_dir / "pairs"
    existing = {}
    for path in pairs_dir.glob("*.csv"):
        for row in read_csv(path):
            if row["station"] in STATIONS:   # airports: re-judge on the current cloud rule
                iss = rejudge_cloud([i for i in str(row.get("ob_issues") or "").split("/") if i],
                                    row.get("ob_raw"), row["station"], row.get("ob_ceiling_ft"),
                                    row.get("ob_ws"), row.get("ob_wg"))
                row["ob_issues"] = "/".join(iss)
                row["ob_jumpable"] = int(not iss)
            existing[(row["issued"], row["valid"], row["station"])] = row
    rejudge_dunk_rows([r for r in existing.values() if r["station"] == DUNK], obs[DUNK])
    days_existing = {(r["issued"], r["date"], r["station"]): r for r in read_csv(data_dir / "days.csv")}

    new = 0
    for snap_path in sorted((data_dir / "snapshots").glob("*.json")):
        snap = read_json(snap_path, None)
        if not snap:
            continue
        issued = snap["issued"]
        issued_dt = datetime.fromisoformat(issued.replace("Z", "+00:00"))
        for h in snap["hours"]:
            valid_utc = local_to_utc(h["t"])
            if valid_utc > now - timedelta(minutes=40) or valid_utc < issued_dt:
                continue   # not happened yet, or already past when the forecast was taken
            for station in CHECK_STATIONS:
                key = (issued, h["t"], station)
                if key in existing:
                    continue
                ob = nearest(obs.get(station, []), valid_utc)
                if not ob:
                    continue
                row = {
                    "issued": issued, "revision": snap["revision"],
                    "lead_h": round((valid_utc - issued_dt).total_seconds() / 3600, 1),
                    "valid": h["t"], "station": station,
                    "fc_ws": h["ws"], "ob_ws": ob["ws"], "fc_wg": h["wg"], "ob_wg": ob["wg"],
                    "fc_dir": h["dir"], "ob_dir": ob["dir"],
                    "fc_base_state": h["baseState"], "fc_base_ft": h["baseFt"], "fc_base_est": int(bool(h["baseEstimated"])),
                    "ob_base_ft": ob.get("base"), "ob_ceiling_ft": ob["ceiling"], "ob_lowest_ft": ob["lowest"],
                    "fc_cloud": h.get("cloud", max(h["low"], h["mid"])), "ob_cloud": ob["cloud"],
                    "fc_rain_prob": h["rain"], "ob_rain": int(ob["rain"]),
                    "fc_vis": h["vis"], "ob_vis": ob["vis"], "fc_fog": int(bool(h["fog"])), "ob_fog": int(ob["fog"]),
                    "fc_score": h["score"], "fc_issues": "/".join(h["issues"]), "ob_issues": "/".join(ob["issues"]),
                    "fc_jumpable": int(h["score"] > 0), "ob_jumpable": int(not ob["issues"]),
                    "ob_raw": ob["raw"], "ob_base_est_ft": ob.get("base_est"),
                    "ob_rain_mm": ob.get("rain_hour_mm"),
                }
                for m in MODELS:
                    mv = (h.get("models") or {}).get(m)
                    row[f"m_{m}_ws"] = mv["ws"] if mv else ""
                    row[f"m_{m}_wg"] = mv["wg"] if mv else ""
                existing[key] = row
                new += 1

        # day level: JUMP % shown vs share of daylight hours that were actually jumpable
        today_local = now.astimezone(LOCAL_TZ).date().isoformat()
        issued_local_date = issued_dt.astimezone(LOCAL_TZ).date()
        for day in snap.get("days", []):
            date = day["date"]
            if date >= today_local or date not in sunset:
                continue
            for station in CHECK_STATIONS:
                key = (issued, date, station)
                if key in days_existing:
                    continue
                hours = [existing.get((issued, f"{date}T{hh:02d}:00", station)) for hh in range(8, min(18, sunset[date]) + 1)]
                hours = [r for r in hours if r]
                if len(hours) < 5:
                    continue
                days_existing[key] = {
                    "issued": issued, "revision": snap["revision"], "date": date,
                    "lead_days": (datetime.fromisoformat(date).date() - issued_local_date).days,
                    "station": station, "fc_likelihood": day["likelihood"],
                    "ob_pct": round(100 * sum(int(r["ob_jumpable"]) for r in hours) / len(hours)),
                    "ob_hours": len(hours),
                }

    # Re-score the actual side of every saved day from its (re-judged) hours, so a change of
    # rule reaches old days too. The forecast side (fc_likelihood) stays as it was shown.
    for d in days_existing.values():
        if d["station"] not in RESCORED or d["date"] not in sunset:
            continue
        hours = [existing.get((d["issued"], f"{d['date']}T{hh:02d}:00", d["station"]))
                 for hh in range(8, min(18, sunset[d["date"]]) + 1)]
        hours = [r for r in hours if r]
        if len(hours) >= 5:
            d["ob_pct"] = round(100 * sum(int(r["ob_jumpable"]) for r in hours) / len(hours))
            d["ob_hours"] = len(hours)

    # Daylight = 08:00 to the local sunset hour, the same hours the page scores. Hours after
    # dark are kept in pairs/ (daylight=0) but left out of every statistic: staff never use them.
    for row in existing.values():
        date, hour = row["valid"][:10], int(row["valid"][11:13])
        row["daylight"] = "" if date not in sunset else int(hour <= sunset[date])

    by_month = {}
    for row in existing.values():
        by_month.setdefault(row["valid"][:7], []).append(row)
    for month, rows in by_month.items():
        rows.sort(key=lambda r: (r["valid"], r["issued"], r["station"]))
        write_csv(pairs_dir / f"{month}.csv", PAIR_FIELDS, rows)
    write_csv(data_dir / "days.csv", DAY_FIELDS,
              sorted(days_existing.values(), key=lambda r: (r["date"], r["issued"], r["station"])))
    print(f"pair: {new} new hour pairs, {len(existing)} total; {len(days_existing)} day pairs")
    return list(existing.values()), list(days_existing.values())


# ----------------------------------------------------------------------------- 4. summarise
def err_stats(pairs, digits=1):
    """pairs of (forecast, observed) -> n, mean absolute error, bias (forecast minus observed)."""
    pairs = [(f, o) for f, o in pairs if f is not None and o is not None]
    if not pairs:
        return {"n": 0}
    errs = [f - o for f, o in pairs]
    r = (lambda v: round(v)) if digits == 0 else (lambda v: round(v, digits))
    return {"n": len(errs), "mae": r(mean(abs(e) for e in errs)),
            "bias": r(mean(errs)), "median_bias": r(median(errs))}


def verdict_stats(pairs):
    """pairs of (forecast_yes, observed_yes) booleans."""
    n = len(pairs)
    if not n:
        return {"n": 0}
    both = sum(1 for f, o in pairs if f and o)
    neither = sum(1 for f, o in pairs if not f and not o)
    said_yes_wasnt = sum(1 for f, o in pairs if f and not o)
    said_no_was = sum(1 for f, o in pairs if not f and o)
    return {"n": n, "accuracy_pct": round(100 * (both + neither) / n),
            "both_yes": both, "both_no": neither,
            "said_yes_but_no": said_yes_wasnt, "said_no_but_yes": said_no_was}


def fc_jump_call(r, min_score=JUMP_CALL_MIN_SCORE):
    """RichBot's jump call for this row: "yes" when the hour scored min_score or more.
    min_score=1 is the old count (any score above 0), kept in the summary as "jumpable_any_score".
    Dunkeswell's station only sees wind, gusts and rain, so there the forecast counts as
    "jumpable" when it had no wind or rain problem, whatever the score."""
    if r["station"] in WIND_RAIN_ONLY:
        return not ({"wind", "rain"} & set(str(r.get("fc_issues") or "").split("/")))
    return (num(r.get("fc_score")) or 0) >= min_score


def summarise_rows(rows):
    """Wind, gusts, direction, rain and the model ranking use every station, Dunkeswell
    included. The full jump call and cloud figures need cloud and visibility, so they use
    the airports; Dunkeswell's own (wind and rain) jump call is only used on its own."""
    f = lambda r, k: num(r.get(k))
    jump_rows = [r for r in rows if r["station"] not in WIND_RAIN_ONLY] or rows
    was_jumpable = lambda r: r["ob_jumpable"] == "1" or r["ob_jumpable"] == 1
    s = {
        "hours": len(rows),
        "jumpable": verdict_stats([(fc_jump_call(r), was_jumpable(r)) for r in jump_rows]),
        # the count used until 30 Dec 2026, so the change of count can't pass for a better forecast
        "jumpable_any_score": verdict_stats([(fc_jump_call(r, 1), was_jumpable(r)) for r in jump_rows]),
        "wind_mph": err_stats([(f(r, "fc_ws"), f(r, "ob_ws")) for r in rows]),
        "gust_mph_when_reported": err_stats([(f(r, "fc_wg"), f(r, "ob_wg")) for r in rows]),
        "wind_dir_deg_mae": None,
        # forecast base vs the airport's lowest layer of scattered (3+ oktas) or more
        "cloudbase_ft": err_stats([(f(r, "fc_base_ft"), f(r, "ob_base_ft")) for r in rows
                                   if r["fc_base_state"] == "ft" and r.get("ob_base_ft") not in ("", None)], digits=0),
        "low_base_under_2000": verdict_stats([
            (r["fc_base_state"] == "ft" and (f(r, "fc_base_ft") or 9e9) < LOW_BASE_FT,
             r.get("ob_ceiling_ft") not in ("", None) and f(r, "ob_ceiling_ft") < LOW_BASE_FT)
            for r in rows if r["station"] not in WIND_RAIN_ONLY]),   # the Dunkeswell feeds have no cloud
        "cloud_pct": err_stats([(f(r, "fc_cloud"), f(r, "ob_cloud")) for r in rows], digits=0),
        "rain": verdict_stats([((f(r, "fc_rain_prob") or 0) >= RAIN_PROB_PCT, str(r["ob_rain"]) == "1") for r in rows]),
        "models_wind_mph": {m: err_stats([(f(r, f"m_{m}_ws"), f(r, "ob_ws")) for r in rows]) for m in MODELS},
        "models_gust_mph_when_reported": {m: err_stats([(f(r, f"m_{m}_wg"), f(r, "ob_wg")) for r in rows]) for m in MODELS},
    }
    dirs = [angle_diff(f(r, "fc_dir"), f(r, "ob_dir")) for r in rows
            if f(r, "fc_dir") is not None and f(r, "ob_dir") is not None and (f(r, "ob_ws") or 0) >= 5]
    if dirs:
        s["wind_dir_deg_mae"] = round(mean(dirs))
    return s


CALIBRATION_BANDS = ((0, 0), (1, 19), (20, 39), (40, 59), (60, 79), (80, 100))


def calibration(rows):
    """Can the card's JUMP % be taken at face value? For each band of JUMP %, what share of
    daylight hours turned out jumpable on average, and how many of those days were jump days
    (half or more of the hours jumpable). Each forecast issue counts, so one date appears
    several times (different lead times and airports): "dates" says how many real days."""
    out = []
    for lo, hi in CALIBRATION_BANDS:
        b = [r for r in rows if num(r["fc_likelihood"]) is not None and num(r["ob_pct"]) is not None
             and lo <= num(r["fc_likelihood"]) <= hi]
        if not b:
            continue
        out.append({"band": f"{lo}-{hi}" if lo != hi else f"{lo}", "n": len(b), "dates": len({r["date"] for r in b}),
                    "said_pct": round(mean(num(r["fc_likelihood"]) for r in b)),
                    "actual_pct": round(mean(num(r["ob_pct"]) for r in b)),
                    "jump_days_pct": round(100 * sum(num(r["ob_pct"]) >= 50 for r in b) / len(b))})
    return out


BOLD_BANDS = (("0", 0, 0), ("90-99", 90, 99), ("100", 100, 100))
BOLD_LEADS = (("same_day", 0, 0), ("next_day", 1, 1), ("day_2", 2, 2), ("day_3_plus", 3, 99))


def bold_calls(rows):
    """Was RichBot right when a day card said 0% or 100% (Rich, 30 Dec 2026)? 90-99% is kept apart
    because exact 100s are rare. One call = one card (one forecast issue for one date), judged on
    the average of the airports. right = the day went that way: under half its daylight hours
    jumpable for a 0% card, half or more for a high one. spot_on = the literal claim held: no hour
    jumpable at any airport (0%), or every hour at every airport (90-99% and 100%). The same date is
    called many times, so "dates" says how many real days are behind the count."""
    cards = {}
    for r in rows:
        if num(r["fc_likelihood"]) is not None and num(r["ob_pct"]) is not None:
            cards.setdefault((r["issued"], r["date"]), []).append(r)

    def stats(sel, high):
        if not sel:
            return {"n": 0}
        obs = [[num(r["ob_pct"]) for r in rs] for rs in sel]
        right = [(mean(o) >= 50) == high for o in obs]
        return {"n": len(sel), "dates": len({rs[0]["date"] for rs in sel}),
                "right": sum(right), "wrong": len(sel) - sum(right),
                "spot_on": sum(all(v == (100 if high else 0) for v in o) for o in obs),
                "actual_pct": round(mean(mean(o) for o in obs)),
                "wrong_dates": sorted({rs[0]["date"] for rs, ok in zip(sel, right) if not ok})}

    out = {}
    for band, lo, hi in BOLD_BANDS:
        sel = [rs for rs in cards.values() if lo <= num(rs[0]["fc_likelihood"]) <= hi]
        out[band] = {"overall": stats(sel, lo > 0)}
        for name, a, b in BOLD_LEADS:
            out[band][name] = stats([rs for rs in sel if a <= int(rs[0]["lead_days"]) <= b], lo > 0)
    return out


def summarise_days(rows):
    pct = err_stats([(num(r["fc_likelihood"]), num(r["ob_pct"])) for r in rows])
    verdict = verdict_stats([(num(r["fc_likelihood"]) >= 50, num(r["ob_pct"]) >= 50) for r in rows])
    return {"jump_pct": pct, "day_verdict_50pct": verdict, "calibration": calibration(rows)}


def dunk_base_comparison(rows):
    """Dunkeswell's rough cloudbase (temperature / dew point spread at the airfield) against
    what Exeter and Yeovilton reported and what RichBot forecast, for the same hour.
    Comparison only: it is never scored as an actual. Every figure is in ft above
    Dunkeswell: the airport bases are already corrected for their lower elevation in
    parse_metar(), and the dew point estimate is height above the station itself.
    bias = estimate minus the other value (positive = the estimate reads higher)."""
    est, fc, obs = {}, {}, {s: {} for s in STATIONS}
    for r in sorted(rows, key=lambda r: r["issued"]):      # latest forecast issue wins
        v = r["valid"]
        if r["station"] == DUNK:
            if num(r.get("ob_base_est_ft")) is not None:
                est[v] = num(r["ob_base_est_ft"])
        elif num(r.get("ob_base_ft")) is not None:
            obs[r["station"]][v] = num(r["ob_base_ft"])
        if r["fc_base_state"] == "ft" and num(r.get("fc_base_ft")) is not None:
            fc[v] = num(r["fc_base_ft"])
    out = {st: err_stats([(e, obs[st][v]) for v, e in est.items() if v in obs[st]], digits=0) for st in STATIONS}
    out["forecast"] = err_stats([(e, fc[v]) for v, e in est.items() if v in fc], digits=0)
    out["hours_with_estimate"] = len(est)
    return out


DAVIS_RAW_RE = re.compile(r"^\s*[\d.]+\s*(knots|mph|km/h|m/s)\b.*?\bgust\s+([\d.]+)")
DAVIS_TO_MPH = {"knots": 1.15078, "mph": 1.0, "km/h": 1 / 1.609344, "m/s": 2.23694}


def davis_day_top_gust(raw):
    """The Flight School (Davis) feed only gives the day's top gust so far. Read it (mph) from the
    logged raw text, e.g. "9knots 238 gust 18 ...". None if it can't be read."""
    m = DAVIS_RAW_RE.match(raw or "")
    return round(float(m.group(2)) * DAVIS_TO_MPH[m.group(1)]) if m else None


def gust_check(rows):
    """Forecast gusts against both Dunkeswell stations, one row per daylight hour, using the latest
    forecast made before that hour. Met Office mast: a measured gust each hour. Flight School
    (Davis): only the day's top gust so far, so for an hour it gives "no more than X" (an upper
    limit), or an exact figure when the day's top was set within that hour.
    bias = forecast minus measured (positive = forecast too gusty)."""
    latest = {}
    for r in rows:
        if r["station"] not in (DKMO, DUNK) or num(r.get("fc_wg")) is None:
            continue
        k = (r["valid"], r["station"])
        if k not in latest or r["issued"] > latest[k]["issued"]:
            latest[k] = r
    mo = [(num(r["fc_wg"]), num(r["ob_wg"])) for (v, st), r in latest.items()
          if st == DKMO and num(r.get("ob_wg")) is not None]
    exact, capped = [], []
    for (v, st), r in latest.items():
        if st != DUNK:
            continue
        top = davis_day_top_gust(r.get("ob_raw"))
        if top is None:
            continue
        (exact if num(r.get("ob_wg")) is not None else capped).append((num(r["fc_wg"]), top))
    over = [(f, t) for f, t in capped if f > OPS_WIND_MPH]
    return {
        "metoffice": err_stats(mo),
        # forecast over the limit, measured over the limit (Met Office mast)
        "metoffice_over_limit": verdict_stats([(f > OPS_WIND_MPH, o > OPS_WIND_MPH) for f, o in mo]),
        "davis_exact": err_stats(exact),
        "davis_upper_limit_hours": len(capped),
        # forecast gust minus the day's top so far: the forecast was at least this much too high
        "davis_forecast_above_day_top": err_stats([(f, t) for f, t in capped if f > t]),
        "davis_forecast_over_limit_day_top_under": sum(1 for f, t in over if t <= OPS_WIND_MPH),
        "davis_forecast_over_limit_hours": len(over),
    }


def bucket_of(lead_h):
    for name, lo, hi in LEAD_BUCKETS:
        if lo <= lead_h < hi:
            return name
    return None


def is_daylight(row):
    return str(row.get("daylight", "")) != "0"   # unknown (no sunset time yet) counts


def build_summary(data_dir, now, pair_rows, day_rows):
    pair_rows = [r for r in pair_rows if is_daylight(r)]
    trial_rows = [r for r in pair_rows if r["station"] in OVERALL_EXCLUDE]
    pair_rows = [r for r in pair_rows if r["station"] not in OVERALL_EXCLUDE]
    # Every station counts for wind, gusts and rain (see summarise_rows). Day JUMP % needs
    # cloud and visibility, so day rows use the airports only.
    all_day_rows, day_rows = day_rows, [r for r in day_rows if r["station"] in STATIONS]
    windows = {"last_7_days": 7, "last_30_days": 30, "all_time": None}
    today = now.astimezone(LOCAL_TZ).date()
    out = {"generated": now.strftime("%Y-%m-%dT%H:%MZ"), "stations": CHECK_STATIONS,
           "airports": STATIONS, "wind_rain_only": sorted(WIND_RAIN_ONLY), "on_trial": sorted(OVERALL_EXCLUDE),
           "airfield_elev_ft": AIRFIELD_ELEV_FT, "rules": {
               "ops_wind_mph": OPS_WIND_MPH, "low_base_ft": LOW_BASE_FT, "poor_vis_km": POOR_VIS_KM,
               "heavy_cloud_pct": HEAVY_CLOUD_PCT, "rain_prob_pct": RAIN_PROB_PCT,
               "solid_base_ft": SOLID_BASE_FT, "solid_low_base_ft": SOLID_LOW_BASE_FT,
               "light_wind_mph": LIGHT_WIND_MPH, "scattered_low_ft": SCT_LOW_FT,
               "jump_call_min_score": JUMP_CALL_MIN_SCORE},
           "windows": {}}
    for wname, days in windows.items():
        since = None if days is None else (today - timedelta(days=days)).isoformat()
        rows = [r for r in pair_rows if since is None or r["valid"][:10] > since]
        trows = [r for r in trial_rows if since is None or r["valid"][:10] > since]
        drows = [r for r in day_rows if since is None or r["date"] > since]
        w = {"overall": summarise_rows(rows), "by_lead": {}, "by_station": {}, "days": {}}
        for name, _, _ in LEAD_BUCKETS:
            w["by_lead"][name] = summarise_rows([r for r in rows if bucket_of(float(r["lead_h"])) == name])
        for st in CHECK_STATIONS:
            w["by_station"][st] = summarise_rows([r for r in rows + trows if r["station"] == st])
        w["days"]["overall"] = summarise_days(drows)
        w["bold_calls"] = bold_calls(drows)
        w["dunkeswell_est_base"] = dunk_base_comparison(rows)
        w["gust_check"] = gust_check(rows + trows)
        try:
            from nearby_stations import nearby_summary
            w["nearby_stations"] = nearby_summary(data_dir, rows + trows, local_to_utc)
        except Exception as e:
            print(f"nearby summary FAILED: {e}", file=sys.stderr)
        for ld in sorted({int(r["lead_days"]) for r in drows}):
            w["days"][f"lead_{ld}_days"] = summarise_days([r for r in drows if int(r["lead_days"]) == ld])
        out["windows"][wname] = w

    out["by_revision"] = {}
    for rev in sorted({r["revision"] for r in pair_rows}):
        rr = [r for r in pair_rows if r["revision"] == rev]
        s = summarise_rows(rr)
        out["by_revision"][rev] = {"hours": s["hours"], "jumpable": s["jumpable"],
                                   "jumpable_any_score": s["jumpable_any_score"], "wind_mph": s["wind_mph"],
                                   "cloudbase_ft": s["cloudbase_ft"],
                                   "bold_calls": bold_calls([r for r in day_rows if r["revision"] == rev]),
                                   "first_valid": min(r["valid"] for r in rr), "last_valid": max(r["valid"] for r in rr)}

    snaps = sorted((data_dir / "snapshots").glob("*.json"))
    latest = read_json(snaps[-1], {}) if snaps else {}
    out["current_revision"] = latest.get("revision")
    out["current_tuning"] = latest.get("tuning")
    out["data_since"] = min((r["valid"] for r in pair_rows), default=None)
    out["reports"] = sorted(p.name for p in (data_dir / "reports").glob("*.md"))
    write_json(data_dir / "summary.json", out)
    print(f"summary: written ({len(pair_rows)} hour pairs, {sum(r['station'] == DUNK for r in pair_rows)} from Dunkeswell; "
          f"{len(day_rows)} airport day pairs)")


def prune_snapshots(data_dir, now):
    cutoff = (now - timedelta(days=KEEP_SNAPSHOT_DAYS)).strftime("%Y-%m-%d")
    for p in (data_dir / "snapshots").glob("*.json"):
        if p.name[:10] < cutoff:
            p.unlink()
            print(f"prune: removed {p.name}")


# ----------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", required=True, help="checkout of the forecast-data branch")
    ap.add_argument("--force-snapshot", action="store_true", help="take a snapshot now, whatever the time")
    ap.add_argument("--no-snapshot", action="store_true")
    args = ap.parse_args()

    data_dir = Path(args.data)
    now = datetime.now(timezone.utc)
    ok = True
    if not args.no_snapshot:
        try:
            take_snapshot(data_dir, now, force=args.force_snapshot)
        except Exception as e:
            ok = False
            print(f"snapshot FAILED: {e}", file=sys.stderr)
    try:
        collect_observations(data_dir)
    except Exception as e:
        ok = False
        print(f"observe FAILED: {e}", file=sys.stderr)
    try:
        collect_metoffice(data_dir)
        write_metoffice_latest(data_dir, now)
    except Exception as e:   # a Met Office outage must not fail the whole check
        print(f"metoffice FAILED: {e}", file=sys.stderr)
    try:
        from nearby_stations import collect_nearby
        collect_nearby(data_dir, now)
    except Exception as e:   # extra checkpoints only: never fail the check
        print(f"nearby FAILED: {e}", file=sys.stderr)
    pair_rows, day_rows = build_pairs(data_dir, now)
    build_summary(data_dir, now, pair_rows, day_rows)
    prune_snapshots(data_dir, now)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
