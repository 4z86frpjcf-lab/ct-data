"""Crimetracker Live - crime by area and hot-spot forecasts (members).

For every city on the Crimes Reported tracker, gets monthly counts of serious and violent crimes by
police district, precinct or neighborhood for the last three years (counts only, grouped by the
city's own data portal), then forecasts next month's count for each area.

Forecast for an area = half the average of its last three months, plus half of the same month last
year scaled by how the area's last 12 months compare with the 12 before. The method is tested on the
last six months the city has published, and the average error is published with the forecasts.

Writes data/history/areas-monthly.json (raw counts) and data/history/hotspots.json.
"""

import datetime as dt
import json
import os
import statistics
import sys
import urllib.parse

from collect_911 import DATA, get_json
from collect_crimes import CHI_FBI, CIN_MAP, DEN_MAP, DET_MAP, GROUPS, OTHER, PHL_UCR, VIOLENT, nibrs_group
from history_crimes import months_from, sf_map

YEARS = 3
RAW = os.path.join(DATA, "history", "areas-monthly.json")
OUT = os.path.join(DATA, "history", "hotspots.json")


def add(out, m, area, g, n):
    if not area or g == OTHER or g is None:
        return
    a = out.setdefault(m, {}).setdefault(area, [0, 0])
    a[0] += n
    if g in VIOLENT:
        a[1] += n


def socrata_area(domain, dataset, time_f, area_f, fields, mapper, key, fmt):
    def fetch(start):
        cnt = f"count(distinct {key})" if key else "count(*)"
        params = {"$select": f"date_trunc_ym({time_f}) as m, {area_f}, " + ", ".join(fields) + f", {cnt} as n",
                  "$where": f"{time_f} >= '{start:%Y-%m-%d}T00:00:00'",
                  "$group": f"m, {area_f}, " + ", ".join(fields), "$limit": 50000, "$offset": 0}
        out = {}
        while True:
            data = get_json(f"https://{domain}/resource/{dataset}.json?" + urllib.parse.urlencode(params))
            for r in data:
                if r.get("m"):
                    a = (r.get(area_f) or "").strip()
                    add(out, r["m"][:7], fmt(a) if a else None, mapper(r), int(r["n"]))
            if len(data) < params["$limit"]:
                return out
            params["$offset"] += params["$limit"]
    return fetch


def fetch_dallas(start):
    out = {}
    for a, b in months_from(start):
        params = {"$select": "division, nibrs_code, count(distinct incidentnum) as n",
                  "$where": f"date1 >= '{a}' AND date1 < '{b}'", "$group": "division, nibrs_code", "$limit": 50000}
        for r in get_json("https://www.dallasopendata.com/resource/qv6i-rri7.json?" + urllib.parse.urlencode(params)):
            d = (r.get("division") or "").strip().title()
            add(out, f"{a:%Y-%m}", f"{d} division" if d else None, nibrs_group(r.get("nibrs_code")), int(r["n"]))
    return out


def fetch_philadelphia(start):
    q = ("SELECT left(dispatch_date, 7) AS m, dc_dist, ucr_general, text_general_code, count(*) AS n "
         "FROM incidents_part1_part2 WHERE dispatch_date >= '%s' GROUP BY 1, 2, 3, 4" % start.isoformat())
    data = get_json("https://phl.carto.com/api/v2/sql?" + urllib.parse.urlencode({"q": q}))
    out = {}
    for r in data.get("rows", []):
        ucr = str(r.get("ucr_general") or "").strip()
        text = r.get("text_general_code") or ""
        g = ("Murder" if "Criminal" in text else OTHER) if ucr == "100" else PHL_UCR.get(ucr, OTHER)
        d = str(r.get("dc_dist") or "").lstrip("0")
        add(out, r["m"], f"District {d}" if d else None, g, int(r["n"]))
    return out


def arcgis_area(url, time_f, code_f, area_f, key, fmt, mapper=nibrs_group, extra_where=None):
    def fetch(start):
        out = {}
        for a, b in months_from(start):
            where = f"{time_f} >= timestamp '{a} 00:00:00' AND {time_f} < timestamp '{b} 00:00:00'"
            if extra_where:
                where += f" AND ({extra_where})"
            offset, m = 0, f"{a:%Y-%m}"
            while True:
                q = urllib.parse.urlencode({
                    "where": where, "outFields": f"{key},{code_f},{area_f}", "returnDistinctValues": "true",
                    "returnGeometry": "false", "resultOffset": offset, "resultRecordCount": 2000, "f": "json"})
                data = get_json(f"{url}/query?{q}")
                if "error" in data:
                    raise RuntimeError(data["error"])
                feats = data.get("features", [])
                for f in feats:
                    at = f["attributes"]
                    ar = str(at.get(area_f) or "").strip()
                    add(out, m, fmt(ar) if ar else None, mapper(str(at.get(code_f) or "").strip()), 1)
                if len(feats) < 2000 and not data.get("exceededTransferLimit"):
                    break
                offset += len(feats)
        return out
    return fetch


def _cap(a):
    return a.title()


SOURCES = {
    "seattle-wa": socrata_area("data.seattle.gov", "tazs-3rd5", "offense_date", "precinct", ["nibrs_offense_code"],
                               lambda r: nibrs_group(r.get("nibrs_offense_code")), "offense_id",
                               lambda a: None if a.upper() in ("-", "OOJ", "UNKNOWN") else f"{a.capitalize()} precinct"),
    "san-francisco-ca": socrata_area("data.sf.gov", "wg3w-h783", "incident_datetime", "analysis_neighborhood",
                                     ["incident_category", "incident_subcategory"], sf_map, "incident_id", lambda a: a),
    "philadelphia-pa": fetch_philadelphia,
    "dallas-tx": fetch_dallas,
    "austin-tx": socrata_area("data.austintexas.gov", "fdj4-gpfu", "occ_date", "council_district", ["ucr_category"],
                              lambda r: nibrs_group(r.get("ucr_category")), "incident_report_number",
                              lambda a: f"Council district {a}"),
    "chicago-il": socrata_area("data.cityofchicago.org", "ijzp-q8t2", "date", "district", ["fbi_code"],
                               lambda r: CHI_FBI.get((r.get("fbi_code") or "").upper(), OTHER), "case_number",
                               lambda a: f"District {a.lstrip('0')}"),
    "denver-co": arcgis_area("https://services1.arcgis.com/zdB7qR0BtYrg0Xpl/arcgis/rest/services/"
                             "ODC_CRIME_OFFENSES_P/FeatureServer/324", "REPORTED_DATE", "OFFENSE_CATEGORY_ID",
                             "DISTRICT_ID", "OFFENSE_ID", lambda a: f"District {a}" if a.isdigit() else None,
                             mapper=lambda c: DEN_MAP.get(c, OTHER), extra_where="IS_CRIME=1"),
    "los-angeles-ca": socrata_area("data.lacity.org", "k7nn-b2ep", "date_occ", "area_name", ["nibr_code"],
                                   lambda r: nibrs_group(r.get("nibr_code")), "uniquenibrno", lambda a: f"{a} area"),
    "kansas-city-mo": socrata_area("data.kcmo.org", "f7wj-ckmw", "from_date", "area", ["ibrs"],
                                   lambda r: nibrs_group(r.get("ibrs")), "report",
                                   lambda a: {"MPD": "Metro patrol", "CPD": "Central patrol", "EPD": "East patrol",
                                              "NPD": "North patrol", "SPD": "South patrol",
                                              "SCP": "Shoal Creek patrol"}.get(a.upper(), f"{a} patrol")),
    "baton-rouge-la": socrata_area("data.brla.gov", "pbin-pcm7", "charge_date", "district", ["nibrs_code"],
                                   lambda r: nibrs_group(r.get("nibrs_code")), "incident_number",
                                   lambda a: f"District {a}"),
    "montgomery-county-md": socrata_area("data.montgomerycountymd.gov", "icn6-v9z3", "start_date", "district",
                                         ["nibrs_code"], lambda r: nibrs_group(r.get("nibrs_code")), "incident_id",
                                         _cap),
    "colorado-springs-co": socrata_area("policedata.coloradosprings.gov", "bc88-hemr", "occurredfromdate",
                                        "patrol_division", ["crimecode"], lambda r: nibrs_group(r.get("crimecode")),
                                        "casenumber", lambda a: f"{a.title()} division"),
    "cincinnati-oh": socrata_area("data.cincinnati-oh.gov", "t9kw-3jfx", "eventdate", "snaneighborhood",
                                  ["starscategory"],
                                  lambda r: CIN_MAP.get((r.get("starscategory") or "").strip(), OTHER),
                                  "reportnumber", lambda a: a),
    "atlanta-ga": arcgis_area("https://services3.arcgis.com/Et5Qfajgiyosiw4d/arcgis/rest/services/"
                              "OpenDataWebsite_Crime_view/FeatureServer/0", "OccurredFromDate", "NibrsUcrCode", "Zone",
                              "IncidentNumber", lambda a: a.title() if a.lower().startswith("zone") else f"Zone {a}"),
    "baltimore-md": arcgis_area("https://services1.arcgis.com/UWYHeuuJISiGmgXx/arcgis/rest/services/"
                                "NIBRS_GroupA_Crime_Data/FeatureServer/0", "CrimeDateTime", "CrimeCode",
                                "New_District", "CCNumber", lambda a: f"{a.title()} district"),
    "minneapolis-mn": arcgis_area("https://services.arcgis.com/afSMGVsC7QlRK1kZ/arcgis/rest/services/"
                                  "Crime_Data/FeatureServer/0", "Occurred_Date", "NIBRS_Code", "Precinct",
                                  "Case_Number", lambda a: f"Precinct {a}"),
    "detroit-mi": arcgis_area("https://services2.arcgis.com/qvkbeam7Wirps6zC/arcgis/rest/services/"
                              "RMS_Crime_Incidents/FeatureServer/0", "incident_occurred_at", "offense_category",
                              "police_precinct", "crime_id", lambda a: f"Precinct {a.lstrip('0')}",
                              mapper=lambda c: DET_MAP.get(c.upper(), OTHER)),
}


def shift(m, k):
    y, mo = map(int, m.split("-"))
    mo += k
    while mo < 1:
        mo += 12
        y -= 1
    while mo > 12:
        mo -= 12
        y += 1
    return f"{y:04d}-{mo:02d}"


def forecast(series, target):
    """series: {month: count}. Forecast the count for target month from the months before it."""
    last3 = [series.get(shift(target, -k)) for k in (1, 2, 3)]
    if any(v is None for v in last3):
        return None
    recent = sum(last3) / 3
    ly = series.get(shift(target, -12))
    l12 = [series.get(shift(target, -k)) for k in range(1, 13)]
    p12 = [series.get(shift(target, -k)) for k in range(13, 25)]
    if ly is None or None in l12 or None in p12 or not sum(p12) or not ly:
        return recent
    ratio = sum(l12) / sum(p12)
    if not 0.5 <= ratio <= 2:  # the area's records changed too much to compare years
        return recent
    return 0.5 * recent + 0.5 * ly * ratio


def city_forecasts(raw, name):
    months = sorted(raw)
    if len(months) < 6:
        return None
    # Use only complete, settled months: drop the current month.
    this_month = f"{dt.date.today():%Y-%m}"
    months = [m for m in months if m < this_month]
    # Leave out months before the city's current records began (only a trickle of old records).
    tot_m = [sum(v[0] for v in raw[m].values()) for m in months]
    recent = sorted(tot_m[-12:])[len(tot_m[-12:]) // 2]
    first = next((i for i, v in enumerate(tot_m) if v >= recent / 3), 0)
    months = months[first:]
    raw = {m: raw[m] for m in months}
    if len(months) < 4:
        return None
    last = months[-1]
    target = shift(last, 1)
    areas = sorted({a for m in months for a in raw[m]})
    # Drop areas too small to forecast (on average under 5 serious crimes a month), and odd codes.
    tot = {a: sum(raw[m].get(a, [0, 0])[0] for m in months[-12:]) / min(12, len(months)) for a in areas}
    areas = [a for a in areas if tot[a] >= 5]
    rows, errs = [], []
    for a in areas:
        s = {m: raw[m].get(a, [0, 0])[0] for m in months}
        v = {m: raw[m].get(a, [0, 0])[1] for m in months}
        f, fv = forecast(s, target), forecast(v, target)
        if f is None:
            continue
        # Back-test: forecast each of the last six published months from the months before it.
        for k in range(6):
            tm = shift(last, -k)
            if tm not in s:
                continue
            hist = {m: x for m, x in s.items() if m < tm}
            p = forecast(hist, tm)
            if p is not None and s[tm] >= 10:
                errs.append(abs(p - s[tm]) / s[tm])
        avg12 = sum(s[m] for m in months[-12:]) / min(12, len(months))
        rows.append({"area": a, "forecast": round(f), "forecast_violent": round(fv or 0),
                     "last_month": s[last], "avg_12": round(avg12, 1),
                     "vs_avg_pct": round(100 * (f - avg12) / avg12) if avg12 else None})
    if not rows:
        return None
    rows.sort(key=lambda r: -r["forecast"])
    total = sum(r["forecast"] for r in rows)
    for r in rows:
        r["share_pct"] = round(100 * r["forecast"] / total, 1) if total else None
    return {"name": name, "based_on": last, "forecast_month": target, "areas": rows,
            "typical_error_pct": round(100 * statistics.median(errs)) if errs else None,
            "area_kind": rows[0]["area"].split()[-1] if rows else ""}


def main():
    from collect_crimes import CITIES
    names = {k: n for k, n, *_ in CITIES}
    try:
        with open(RAW) as f:
            old = json.load(f)
    except (OSError, ValueError):
        old = {}
    today = dt.date.today()
    start_full = dt.date(today.year - YEARS, today.month, 1)
    raw_all, out = {}, {}
    for key, fetch in SOURCES.items():
        if key not in names:
            continue
        have = old.get(key) or {}
        start = start_full
        if have:
            y, m = map(int, shift(max(have), -3).split("-"))
            start = dt.date(y, m, 1)
        try:
            fresh = fetch(start)
        except Exception as e:  # noqa: BLE001
            print(f"{key}: FAILED ({e}); keeping previous", file=sys.stderr)
            fresh = {}
        merged = {m: v for m, v in have.items() if m < f"{start:%Y-%m}" and m >= f"{start_full:%Y-%m}"}
        merged.update(fresh)
        if not fresh:
            merged = have
        raw_all[key] = merged
        fc = city_forecasts(merged, names[key])
        if fc:
            out[key] = fc
            top = ", ".join(f"{r['area']} {r['forecast']}" for r in fc["areas"][:3])
            print(f"{key}: {fc['forecast_month']} forecast, typical error {fc['typical_error_pct']}%: {top}")
    os.makedirs(os.path.dirname(RAW), exist_ok=True)
    with open(RAW, "w") as f:
        json.dump(raw_all, f, separators=(",", ":"))
    with open(OUT, "w") as f:
        json.dump({"updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "cities": out},
                  f, separators=(",", ":"))


if __name__ == "__main__":
    main()
