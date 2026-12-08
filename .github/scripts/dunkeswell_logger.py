#!/usr/bin/env python3
"""Log one reading from Dunkeswell's own Davis weather station.

The WeatherLink feed behind https://www.dunkeswell.co.uk/weather only gives the current
reading, with no history, so it has to be read often. GitHub drops most scheduled runs,
so .github/workflows/dunkeswell-logger.yml runs this every 10 minutes inside one long job
and starts its next job itself when it finishes.

Readings go to dunkeswell/YYYY-MM-DD.json (UTC date) on the `forecast-data` branch, keyed
by the station's report time. forecast_verify.py pairs them with the forecast, and
richietaylor.net/forecast/accuracy/ shows the latest one.
"""
import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from forecast_verify import collect_dunkeswell  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", required=True, help="checkout of the forecast-data branch")
    args = ap.parse_args()
    try:
        collect_dunkeswell(Path(args.data), datetime.now(timezone.utc))
    except Exception as e:  # an undocumented feed: report it, keep the loop going
        print(f"dunkeswell: feed failed ({e})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
