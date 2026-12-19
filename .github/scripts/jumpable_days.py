#!/usr/bin/env python3
"""RichBot jumpable-days tally.

Counts how many days so far this year were actually jumpable at Dunkeswell, from the
weather reports (METARs) of the two nearest airports, Exeter (EGTE) and Yeovilton (EGDY).
The forecast page (richietaylor.net/forecast/) shows the tally and a weekday breakdown.

Run by .github/workflows/jumpable-days.yml. Each run:
  1. Works out which dates still need counting: every date this year (Europe/London) up to
     yesterday that is not in jumpable-days/<year>.json yet, plus the last 3 days again
     (late reports).
  2. Downloads those dates' METARs from the Iowa Environmental Mesonet archive, a month at
     a time (aviationweather.gov, used by forecast_verify.py, only keeps the last few days).
  3. Judges every report with parse_metar() from forecast_verify.py, so "jumpable" means
     exactly what it means on the accuracy page: no wind or gusts over 23 mph, no rain,
     fog or poor visibility, no ceiling under 2,000 ft, and overcast below 15,000 ft only
     with a ceiling of 3,500 ft (2,500 ft in light wind). Days counted before v5.7 used
     "no 90%+ cloud": recount with --recount to put old years on the new rule.
  4. For each daylight hour (08:00 to the local sunset hour, at most 18:00, the same hours
     the accuracy page uses) takes the report nearest the hour (within 30 min) at each
     airport. The hour counts as jumpable when every airport that reported says so.
  5. Saves, per date: daylight hours with a report ("h") and jumpable hours ("j"), plus
     each airport's own jumpable hours ("s") and hours it reported ("r"), and how many hours
     each problem (wind, rain, fog, vis, lowbase, cloud) was reported at either airport ("x").
     Past years: run with --year (and --recount to redo days saved before "r"/"x" existed). The page decides how many jumpable hours make a
     jumpable day (default 3), so that rule can change without re-downloading anything.

All data lives on the `forecast-data` branch (checked out into --data).
"""
import argparse
import csv
import io
import math
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from forecast_verify import (LAT, LON, LOCAL_TZ, MATCH_WINDOW_MIN, STATIONS,  # noqa: E402
                             parse_metar, read_json, write_json)

FIRST_HOUR, LAST_HOUR = 8, 18        # daylight window, capped at the sunset hour
REFRESH_DAYS = 3                     # always recount the last few days (late reports)
STATION_ELEV_M = {"EGTE": 31, "EGDY": 23}
IEM_URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"


# ----------------------------------------------------------------------------- sunset
def sunset_hour(d):
    """Local (Europe/London) hour of sunset at Dunkeswell, NOAA solar equations.
    Good to a minute or two, which is all the hour needs."""
    n = d.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1 + 0.5)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    lat = math.radians(LAT)
    ha = math.degrees(math.acos(math.cos(math.radians(90.833)) / (math.cos(lat) * math.cos(decl))
                                - math.tan(lat) * math.tan(decl)))
    minutes_utc = 720 - 4 * (LON - ha) - eqtime
    t = datetime(d.year, d.month, d.day, tzinfo=timezone.utc) + timedelta(minutes=minutes_utc)
    return t.astimezone(LOCAL_TZ).hour


# ----------------------------------------------------------------------------- download
def iem_rows(start, end, tries=3):
    """METAR rows for both airports, start <= date < end (UTC)."""
    params = [("station", s) for s in STATIONS] + [
        ("data", "all"), ("tz", "Etc/UTC"), ("format", "onlycomma"), ("latlon", "no"),
        ("elev", "no"), ("missing", "empty"), ("trace", "empty"), ("direct", "no"),
        ("report_type", "3"), ("report_type", "4"),
        ("year1", start.year), ("month1", start.month), ("day1", start.day),
        ("year2", end.year), ("month2", end.month), ("day2", end.day),
    ]
    url = f"{IEM_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "richbot-jumpable-days"})
    for attempt in range(1, tries + 1):
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return list(csv.DictReader(io.StringIO(r.read().decode("utf-8", "replace"))))
        except Exception as e:
            if attempt == tries:
                raise
            print(f"iem: {e} - retrying in {20 * attempt}s")
            time.sleep(20 * attempt)


def to_metar(row):
    """IEM CSV row -> the aviationweather.gov JSON shape that parse_metar() reads."""
    def f(key):
        v = (row.get(key) or "").strip()
        try:
            return float(v) if v not in ("", "M") else None
        except ValueError:
            return None
    clouds = []
    for i in range(1, 5):
        cover = (row.get(f"skyc{i}") or "").strip()
        if cover and cover != "M":
            clouds.append({"cover": cover, "base": f(f"skyl{i}")})
    drct = f("drct")
    return {
        "icaoId": row["station"],
        "rawOb": row.get("metar") or "",
        "reportTime": row["valid"].replace(" ", "T") + ":00Z",
        "elev": STATION_ELEV_M.get(row["station"], 0),
        "wdir": drct,
        "wspd": f("sknt"),
        "wgst": f("gust"),
        "visib": f("vsby"),
        "clouds": clouds,
        "wxString": (row.get("wxcodes") or "").strip(),
    }


# ----------------------------------------------------------------------------- count
def count_day(d, reports):
    """reports: {station: {utc hour key 'YYYY-mm-ddTHH': [parsed reports]}}"""
    last = min(LAST_HOUR, sunset_hour(d))
    out = {"h": 0, "j": 0, "s": {s: 0 for s in STATIONS}, "r": {s: 0 for s in STATIONS},
           "x": {}, "last_hour": last}
    for hh in range(FIRST_HOUR, last + 1):
        when = datetime(d.year, d.month, d.day, hh, tzinfo=LOCAL_TZ).astimezone(timezone.utc)
        verdicts, reasons = [], set()
        for st in STATIONS:
            best = None
            for k in (when - timedelta(hours=1), when):
                for ob in reports.get(st, {}).get(k.strftime("%Y-%m-%dT%H"), []):
                    gap = abs((ob["_t"] - when).total_seconds()) / 60
                    if gap <= MATCH_WINDOW_MIN and (best is None or gap < best[0]):
                        best = (gap, ob)
            if best:
                ok = not best[1]["issues"]
                verdicts.append(ok)
                out["s"][st] += int(ok)
                out["r"][st] += 1
                reasons.update(best[1]["issues"])
        if verdicts:
            for why in reasons:     # hours each problem was reported at either airport
                out["x"][why] = out["x"].get(why, 0) + 1
            out["h"] += 1
            out["j"] += int(all(verdicts))
    return out


def month_chunks(first, last):
    """(start, end) UTC date pairs covering first..last, one per month, with a day either side
    so local hours near midnight still find their report."""
    d = first
    while d <= last:
        nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
        yield d - timedelta(days=1), min(nxt, last + timedelta(days=1)) + timedelta(days=1)
        d = nxt


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", required=True, help="checkout of the forecast-data branch")
    ap.add_argument("--year", type=int, help="year to count (default: this year)")
    ap.add_argument("--recount", action="store_true", help="recount every date, not just new ones")
    args = ap.parse_args()

    today = datetime.now(LOCAL_TZ).date()
    year = args.year or today.year
    path = Path(args.data) / "jumpable-days" / f"{year}.json"
    store = read_json(path, {"days": {}})
    days = store.setdefault("days", {})

    last = min(today - timedelta(days=1), date(year, 12, 31))
    if last < date(year, 1, 1):
        print(f"jumpable-days: nothing to count yet for {year}")
        return 0
    want, d = [], date(year, 1, 1)
    while d <= last:
        if args.recount or d.isoformat() not in days or (last - d).days < REFRESH_DAYS:
            want.append(d)
        d += timedelta(days=1)
    if not want:
        print("jumpable-days: up to date")
        return 0

    ok = True
    for start, end in month_chunks(want[0], want[-1]):
        try:
            rows = iem_rows(start, end)
        except Exception as e:
            print(f"jumpable-days: download {start}..{end} FAILED: {e}", file=sys.stderr)
            ok = False
            continue
        reports = {}
        for row in rows:
            try:
                ob = parse_metar(to_metar(row))
            except Exception as e:  # one bad report must not stop the run
                print(f"jumpable-days: skipped report ({e}): {row.get('metar')}")
                continue
            ob["_t"] = datetime.strptime(ob["time"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
            reports.setdefault(ob["station"], {}).setdefault(ob["time"][:13], []).append(ob)
        counted = 0
        for d in want:
            if start < d < end - timedelta(days=1):
                res = count_day(d, reports)
                if res["h"]:
                    days[d.isoformat()] = res
                    counted += 1
        print(f"jumpable-days: {start}..{end}: {len(rows)} reports, {counted} days counted")
        time.sleep(5)   # be gentle with the free archive

    store.update({
        "year": year,
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
        "stations": STATIONS,
        "hours": f"{FIRST_HOUR:02d}:00 to the sunset hour, at most {LAST_HOUR:02d}:00 (Europe/London)",
        "source": "METARs from the Iowa Environmental Mesonet archive; judged by forecast_verify.parse_metar()",
    })
    write_json(path, store)
    print(f"jumpable-days: {len(days)} days saved to {path}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
