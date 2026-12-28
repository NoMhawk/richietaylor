#!/usr/bin/env python3
"""Extra weather stations around Dunkeswell, logged as checkpoints for the forecast's wind and gusts.

Rich (28 Dec 2026): use other stations nearby, personal ones included, and over time drop the
ones that read badly (sheltered, badly sited). So nothing here feeds the forecast: each station
is logged, then scored against the forecast and against the Met Office mast at Dunkeswell, and
the daily review says which ones agree.

Sources
- Met Office DataHub Land Observations (METOFFICE_API_KEY, the key Dunkeswell already uses):
  the official stations listed in MO_EXTRA. One call per station per run; the API keeps 48 hours.
- Windy Stations open data (WINDY_API_KEY): personal stations whose owners share them under an
  open licence, within WINDY_RADIUS_KM. The catalogue has no location filter, so it is read in
  pages once a day and cached in nearby/windy_catalogue.json.

Files on forecast-data
- nearby/stations.json      every station seen: source, name, position, height, distance
- nearby/YYYY-MM-DD.json    {station id: {"YYYY-MM-DDTHH:MMZ": {ws, wg, dir}}} (mph, UTC)
"""
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from forecast_verify import (MO_API, LAT, LON, err_stats, geohash_latlon, http_json,  # noqa: E402
                             num, read_json, write_json)

NEARBY_DIR = "nearby"
# Official Met Office stations near Dunkeswell (Merryfield was tried on 28 Dec 2026: the feed's
# nearest station to it is 21 km away, so it isn't in Land Observations) (approximate positions; the API's /nearest finds
# the station, and its geohash must land within MO_MATCH_KM of this point).
MO_EXTRA = {
    "MO-LISCOMBE": ("Liscombe, Exmoor (Met Office)", 51.09, -3.61),
}
MO_MATCH_KM = 5
WINDY_API = "https://stations.windy.com/api/v2/opendata"
WINDY_RADIUS_KM = 30
WINDY_MAX_STATIONS = 12          # nearest first; keeps the calls per run small
WINDY_CATALOGUE_MAX_AGE_H = 24
WINDY_HISTORY_H = 6              # observations asked for each run (runs can be hours apart)
MATCH_WINDOW_MIN = 30            # an observation this close to the forecast hour counts


def km_from_airfield(lat, lon):
    return math.hypot((lat - LAT) * 111.2, (lon - LON) * 111.2 * math.cos(math.radians(LAT)))


def store_obs(data_dir, sid, obs):
    """obs: list of (datetime UTC, ws, wg, dir). Returns how many were new."""
    added = 0
    by_day = {}
    for t, ws, wg, d in obs:
        by_day.setdefault(t.strftime("%Y-%m-%d"), []).append((t, ws, wg, d))
    for day, items in by_day.items():
        path = data_dir / NEARBY_DIR / f"{day}.json"
        store = read_json(path, {})
        st = store.setdefault(sid, {})
        for t, ws, wg, d in items:
            k = t.strftime("%Y-%m-%dT%H:%MZ")
            added += k not in st
            st[k] = {"ws": ws, "wg": wg, "dir": d}
        write_json(path, store)
    return added


def collect_metoffice_extra(data_dir, catalogue):
    key = os.environ.get("METOFFICE_API_KEY")
    if not key:
        print("nearby: no METOFFICE_API_KEY, Met Office stations skipped")
        return
    hdr = {"apikey": key, "accept": "application/json"}
    ms = lambda v: None if v is None else round(v * 2.23694)
    points = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    for sid, (name, lat, lon) in MO_EXTRA.items():
        try:
            site = catalogue.get(sid)
            if not site or not site.get("geohash"):
                near = http_json(f"{MO_API}/nearest?lat={lat:.2f}&lon={lon:.2f}", headers=hdr)
                near = near[0] if isinstance(near, list) else near
                la, lo = geohash_latlon(near["geohash"])
                off = math.hypot((la - lat) * 111.2, (lo - lon) * 111.2 * math.cos(math.radians(lat)))
                if off > MO_MATCH_KM:
                    print(f"nearby: {sid} nearest Met Office station is {off:.1f} km off, skipped", file=sys.stderr)
                    continue
                site = {"source": "metoffice", "name": name, "geohash": near["geohash"], "lat": round(la, 3),
                        "lon": round(lo, 3), "km": round(km_from_airfield(la, lo), 1)}
                catalogue[sid] = site
            obs = []
            for h in http_json(f"{MO_API}/{site['geohash']}", headers=hdr):
                t = datetime.fromisoformat(h["datetime"].replace("Z", "+00:00"))
                d = h.get("wind_direction")
                obs.append((t, ms(h.get("wind_speed")), ms(h.get("wind_gust")),
                            points.index(d) * 22.5 if d in points else None))
            print(f"nearby: {sid} {store_obs(data_dir, sid, obs)} new hours")
        except Exception as e:   # one station must not stop the others
            print(f"nearby: {sid} failed ({e})", file=sys.stderr)


def windy_catalogue(data_dir, key, now):
    """Open Windy stations within WINDY_RADIUS_KM, nearest first (cached for a day)."""
    path = data_dir / NEARBY_DIR / "windy_catalogue.json"
    cached = read_json(path, {})
    if cached.get("fetched"):
        age = now - datetime.fromisoformat(cached["fetched"])
        if age < timedelta(hours=WINDY_CATALOGUE_MAX_AGE_H):
            return cached["stations"]
    hdr = {"windy-api-key": key}
    near, page, pages = [], 1, 1
    while page <= pages and page <= 100:
        res = http_json(f"{WINDY_API}/station?page={page}", headers=hdr)
        pages = (res.get("pagination") or {}).get("totalPages") or 1
        for s in res.get("data") or []:
            if s.get("lat") is None or s.get("lon") is None:
                continue
            km = km_from_airfield(s["lat"], s["lon"])
            if km <= WINDY_RADIUS_KM:
                near.append({"id": s["id"], "name": s.get("name"), "lat": s["lat"], "lon": s["lon"],
                             "elev_m": s.get("elev_m"), "agl_wind": s.get("agl_wind"),
                             "station_type": s.get("station_type"), "km": round(km, 1)})
        page += 1
    near.sort(key=lambda s: s["km"])
    write_json(path, {"fetched": now.isoformat(), "pages": pages, "stations": near})
    print(f"nearby: Windy catalogue read ({pages} pages), {len(near)} open stations within {WINDY_RADIUS_KM} km")
    return near


def collect_windy(data_dir, catalogue, now):
    key = os.environ.get("WINDY_API_KEY")
    if not key:
        print("nearby: no WINDY_API_KEY, Windy stations skipped")
        return
    hdr = {"windy-api-key": key}
    from_s = int((now - timedelta(hours=WINDY_HISTORY_H)).timestamp())   # the API wants seconds
    for s in windy_catalogue(data_dir, key, now)[:WINDY_MAX_STATIONS]:
        sid = f"WINDY-{s['id']}"
        try:
            catalogue[sid] = {"source": "windy", "name": s["name"], "lat": s["lat"], "lon": s["lon"],
                              "elev_m": s.get("elev_m"), "agl_wind": s.get("agl_wind"),
                              "station_type": s.get("station_type"), "km": s["km"]}
            res = http_json(f"{WINDY_API}/station/{s['id']}/observation?fromTs={from_s}", headers=hdr)
            d = res.get("data") or {}
            ts, wind, gust, wdir = d.get("ts") or [], d.get("wind") or [], d.get("wind_gust") or [], d.get("wind_dir") or []
            at = lambda arr, i: arr[i] if i < len(arr) else None
            mph = lambda v: None if v is None else round(v * 2.23694)   # Windy gives m/s
            secs = lambda t: t / 1000 if t > 1e11 else t                       # ms or s
            obs = [(datetime.fromtimestamp(secs(t), timezone.utc), mph(at(wind, i)), mph(at(gust, i)), at(wdir, i))
                   for i, t in enumerate(ts)]
            # keep one reading per 10 minutes (stations can send every minute)
            obs = [o for o in obs if o[0].minute % 10 == 0] or obs
            print(f"nearby: {sid} {store_obs(data_dir, sid, obs)} new readings")
        except Exception as e:
            print(f"nearby: {sid} failed ({e})", file=sys.stderr)


def collect_nearby(data_dir, now):
    cat_path = data_dir / NEARBY_DIR / "stations.json"
    catalogue = read_json(cat_path, {})
    collect_metoffice_extra(data_dir, catalogue)
    collect_windy(data_dir, catalogue, now)
    write_json(cat_path, catalogue)


def load_nearby(data_dir):
    """{station id: sorted [(datetime, ws, wg)]}"""
    out = {}
    for path in sorted((data_dir / NEARBY_DIR).glob("20*.json")):
        for sid, obs in read_json(path, {}).items():
            for k, o in obs.items():
                t = datetime.strptime(k, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
                out.setdefault(sid, []).append((t, o.get("ws"), o.get("wg")))
    for v in out.values():
        v.sort(key=lambda x: x[0])
    return out


def nearby_summary(data_dir, rows, valid_utc):
    """Score each nearby station: its wind and gusts against the latest forecast for that hour,
    and against the Met Office mast at Dunkeswell (DKMO). rows: daylight pair rows for the window.
    valid_utc: function turning a pair's local "valid" time into a UTC datetime.
    bias = forecast (or Dunkeswell) minus the station: positive = the station reads lighter."""
    catalogue = read_json(data_dir / NEARBY_DIR / "stations.json", {})
    obs = load_nearby(data_dir)
    if not obs:
        return {}
    fc, dkmo = {}, {}
    for r in rows:
        v = r["valid"]
        if num(r.get("fc_ws")) is not None and (v not in fc or r["issued"] > fc[v]["issued"]):
            fc[v] = r
        if r["station"] == "DKMO" and num(r.get("ob_ws")) is not None:
            dkmo[v] = (num(r["ob_ws"]), num(r.get("ob_wg")))
    out = {}
    for sid, readings in obs.items():
        times = [t for t, _, _ in readings]
        pick = {}
        for v in fc:
            when = valid_utc(v)
            best = min(range(len(times)), key=lambda i: abs(times[i] - when), default=None)
            if best is not None and abs(times[best] - when) <= timedelta(minutes=MATCH_WINDOW_MIN):
                pick[v] = readings[best]
        meta = catalogue.get(sid, {})
        out[sid] = {
            "name": meta.get("name"), "source": meta.get("source"), "km": meta.get("km"),
            "elev_m": meta.get("elev_m"), "hours": len(pick),
            "wind_vs_forecast": err_stats([(num(fc[v]["fc_ws"]), o[1]) for v, o in pick.items()]),
            "gust_vs_forecast": err_stats([(num(fc[v]["fc_wg"]), o[2]) for v, o in pick.items()]),
            "wind_vs_dunkeswell_mo": err_stats([(dkmo[v][0], o[1]) for v, o in pick.items() if v in dkmo]),
            "gust_vs_dunkeswell_mo": err_stats([(dkmo[v][1], o[2]) for v, o in pick.items() if v in dkmo]),
        }
    return out
