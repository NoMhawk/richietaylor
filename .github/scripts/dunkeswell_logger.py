#!/usr/bin/env python3
"""Log one reading from Dunkeswell's own Davis weather station.

The WeatherLink feed behind https://www.dunkeswell.co.uk/weather only gives the current
reading, with no history, so it has to be read often. GitHub drops most scheduled runs,
so .github/workflows/dunkeswell-logger.yml runs this every 10 minutes inside one long job
and starts its next job itself when it finishes.

Readings go to dunkeswell/YYYY-MM-DD.json (UTC date) on the `forecast-data` branch, keyed
by the station's report time. forecast_verify.py pairs them with the forecast, and
richietaylor.net/forecast/accuracy/ shows the latest one.

It also saves the newest Exeter and Yeovilton airport reports to airports/latest.json
(v5.8). The forecast page uses them for the next few hours' cloud ("blue showing or not"),
so they need to be fresher than forecast-verify's runs, which GitHub often delays by hours.
"""
import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from forecast_verify import STATIONS, collect_dunkeswell, http_json, parse_metar, write_json  # noqa: E402


def save_latest_airports(data_dir, now):
    """airports/latest.json: the newest parsed report from each airport, for the forecast page.
    Only this job writes airports/, so its pushes never clash with forecast-verify's."""
    url = f"https://aviationweather.gov/api/data/metar?ids={','.join(STATIONS)}&hours=3&format=json"
    newest = {}
    for m in http_json(url):
        try:
            ob = parse_metar(m)
        except Exception as e:
            print(f"airports: skipped report ({e}): {m.get('rawOb')}", file=sys.stderr)
            continue
        if ob["station"] not in newest or ob["time"] > newest[ob["station"]]["time"]:
            newest[ob["station"]] = ob
    if not newest:
        print("airports: no reports", file=sys.stderr)
        return
    write_json(data_dir / "airports" / "latest.json", {"written": now.strftime("%Y-%m-%dT%H:%MZ"), **newest})
    print("airports: " + ", ".join(f"{k} {v['time']}" for k, v in sorted(newest.items())))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", required=True, help="checkout of the forecast-data branch")
    args = ap.parse_args()
    now = datetime.now(timezone.utc)
    ok = True
    try:
        save_latest_airports(Path(args.data), now)
    except Exception as e:  # never let the airports stop the Davis logging
        print(f"airports: failed ({e})", file=sys.stderr)
    try:
        collect_dunkeswell(Path(args.data), now)
    except Exception as e:  # an undocumented feed: report it, keep the loop going
        print(f"dunkeswell: feed failed ({e})", file=sys.stderr)
        ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
