"""Crimetracker Live - monthly crime history for members.

Builds month-by-month counts of reported crimes for every city on the Crimes Reported tracker,
back to January 2019 where the city's open data goes that far. It asks each city's data portal for
counts grouped by month and offense code (no individual records), then sorts the codes into the
same seven serious offenses the daily tracker uses.

The first run fetches the whole history; later runs refresh only the last three months, since
cities keep adding late reports.

Note: these are counts of offenses as recorded in each city's file. The daily tracker removes a
few duplicate rows that some cities publish, so the two can differ slightly.

Writes data/history/crimes-monthly.json.
"""

import datetime as dt
import json
import os
import sys
import urllib.parse

from collect_911 import DATA, get_json
from collect_crimes import (CHI_FBI, CIN_MAP, DEN_MAP, DET_MAP, GROUPS, NOT_PUBLISHED, OTHER, PHL_UCR, SF_MAP,
                            SF_SKIP, VIOLENT, nibrs_group)

START = dt.date(2019, 1, 1)
OUT = os.path.join(DATA, "history", "crimes-monthly.json")
RAW = os.path.join(DATA, "history", "crimes-monthly-raw-v2.json")  # month x group counts, used for refreshes


def month_key(s):
    return s[:7]


def soql(domain, dataset, time_f, fields, start, key=None):
    """Counts grouped by month and the given fields (distinct records when a record key is given,
    matching the duplicate removal in the daily tracker)."""
    cnt = f"count(distinct {key})" if key else "count(*)"
    sel = f"date_trunc_ym({time_f}) as m, " + ", ".join(fields) + f", {cnt} as n"
    params = {"$select": sel, "$where": f"{time_f} >= '{start:%Y-%m-%d}T00:00:00'",
              "$group": "m, " + ", ".join(fields), "$limit": 50000, "$offset": 0}
    rows = []
    while True:
        data = get_json(f"https://{domain}/resource/{dataset}.json?" + urllib.parse.urlencode(params))
        rows.extend(data)
        if len(data) < params["$limit"]:
            return rows
        params["$offset"] += params["$limit"]


def socrata_city(domain, dataset, time_f, fields, mapper, key=None):
    def fetch(start):
        out = {}
        for r in soql(domain, dataset, time_f, fields, start, key):
            if not r.get("m"):
                continue
            g = mapper(r)
            if g is None:
                continue
            m = month_key(r["m"])
            out.setdefault(m, {}).setdefault(g, 0)
            out[m][g] += int(r["n"])
        return out
    return fetch


def sf_map(r):
    cat = (r.get("incident_category") or "").strip()
    if not cat or cat in SF_SKIP:
        return None
    if cat == "Assault":
        return "Aggravated assault" if "Aggravated" in (r.get("incident_subcategory") or "") else OTHER
    if cat.startswith("Motor Vehicle Theft"):
        return "Vehicle theft"
    return SF_MAP.get(cat, OTHER)


def fetch_philadelphia(start):
    q = ("SELECT left(dispatch_date, 7) AS m, ucr_general, text_general_code, count(*) AS n "
         "FROM incidents_part1_part2 WHERE dispatch_date >= '%s' GROUP BY 1, 2, 3" % start.isoformat())
    data = get_json("https://phl.carto.com/api/v2/sql?" + urllib.parse.urlencode({"q": q}))
    out = {}
    for r in data.get("rows", []):
        ucr = str(r.get("ucr_general") or "").strip()
        text = r.get("text_general_code") or ""
        g = ("Murder" if "Criminal" in text else OTHER) if ucr == "100" else PHL_UCR.get(ucr, OTHER)
        out.setdefault(r["m"], {}).setdefault(g, 0)
        out[r["m"]][g] += int(r["n"])
    return out


def fetch_dallas(start):
    """Dallas stores dates as text, so ask month by month."""
    out = {}
    for a, b in months_from(start):
        params = {"$select": "nibrs_code, count(distinct incidentnum) as n",
                  "$where": f"date1 >= '{a}' AND date1 < '{b}'", "$group": "nibrs_code", "$limit": 50000}
        for r in get_json("https://www.dallasopendata.com/resource/qv6i-rri7.json?" + urllib.parse.urlencode(params)):
            g = nibrs_group(r.get("nibrs_code"))
            out.setdefault(f"{a:%Y-%m}", {}).setdefault(g, 0)
            out[f"{a:%Y-%m}"][g] += int(r["n"])
    return out


def months_from(start):
    d = dt.date(start.year, start.month, 1)
    today = dt.date.today()
    while d <= today:
        nxt = dt.date(d.year + (d.month == 12), d.month % 12 + 1, 1)
        yield d, nxt
        d = nxt


def arcgis_city(url, time_f, code_f, mapper=nibrs_group, extra_where=None, key=None):
    def fetch(start):
        out = {}
        for a, b in months_from(start):
            where = f"{time_f} >= timestamp '{a} 00:00:00' AND {time_f} < timestamp '{b} 00:00:00'"
            if extra_where:
                where += f" AND ({extra_where})"
            if key:  # count distinct (record, offense) pairs, as the daily tracker does
                offset, m = 0, f"{a:%Y-%m}"
                while True:
                    q = urllib.parse.urlencode({
                        "where": where, "outFields": f"{key},{code_f}", "returnDistinctValues": "true",
                        "returnGeometry": "false", "resultOffset": offset, "resultRecordCount": 2000, "f": "json"})
                    data = get_json(f"{url}/query?{q}")
                    if "error" in data:
                        raise RuntimeError(data["error"])
                    feats = data.get("features", [])
                    for f in feats:
                        g = mapper(str(f["attributes"].get(code_f) or "").strip())
                        out.setdefault(m, {}).setdefault(g, 0)
                        out[m][g] += 1
                    if len(feats) < 2000 and not data.get("exceededTransferLimit"):
                        break
                    offset += len(feats)
                continue
            q = urllib.parse.urlencode({
                "where": where, "groupByFieldsForStatistics": code_f,
                "outStatistics": json.dumps([{"statisticType": "count", "onStatisticField": code_f,
                                              "outStatisticFieldName": "n"}]),
                "returnGeometry": "false", "f": "json"})
            data = get_json(f"{url}/query?{q}")
            if "error" in data:
                raise RuntimeError(data["error"])
            for f in data.get("features", []):
                at = f["attributes"]
                g = mapper(str(at.get(code_f) or "").strip())
                out.setdefault(f"{a:%Y-%m}", {}).setdefault(g, 0)
                out[f"{a:%Y-%m}"][g] += int(at.get("n") or 0)
        return out
    return fetch


SOURCES = {
    "seattle-wa": socrata_city("data.seattle.gov", "tazs-3rd5", "offense_date", ["nibrs_offense_code"],
                               lambda r: nibrs_group(r.get("nibrs_offense_code")), key="offense_id"),
    "san-francisco-ca": socrata_city("data.sf.gov", "wg3w-h783", "incident_datetime",
                                     ["incident_category", "incident_subcategory"], sf_map, key="incident_id"),
    "philadelphia-pa": fetch_philadelphia,
    "dallas-tx": fetch_dallas,
    "austin-tx": socrata_city("data.austintexas.gov", "fdj4-gpfu", "occ_date", ["ucr_category"],
                              lambda r: nibrs_group(r.get("ucr_category")), key="incident_report_number"),
    "chicago-il": socrata_city("data.cityofchicago.org", "ijzp-q8t2", "date", ["fbi_code"],
                               lambda r: CHI_FBI.get((r.get("fbi_code") or "").upper(), OTHER), key="case_number"),
    "denver-co": arcgis_city("https://services1.arcgis.com/zdB7qR0BtYrg0Xpl/arcgis/rest/services/"
                             "ODC_CRIME_OFFENSES_P/FeatureServer/324", "REPORTED_DATE", "OFFENSE_CATEGORY_ID",
                             mapper=lambda c: DEN_MAP.get(c, OTHER), extra_where="IS_CRIME=1"),
    "los-angeles-ca": socrata_city("data.lacity.org", "k7nn-b2ep", "date_occ", ["nibr_code"],
                                   lambda r: nibrs_group(r.get("nibr_code")), key="uniquenibrno"),
    "kansas-city-mo": socrata_city("data.kcmo.org", "f7wj-ckmw", "from_date", ["ibrs"],
                                   lambda r: nibrs_group(r.get("ibrs")), key="report"),
    "baton-rouge-la": socrata_city("data.brla.gov", "pbin-pcm7", "charge_date", ["nibrs_code"],
                                   lambda r: nibrs_group(r.get("nibrs_code")), key="incident_number"),
    "montgomery-county-md": socrata_city("data.montgomerycountymd.gov", "icn6-v9z3", "start_date", ["nibrs_code"],
                                         lambda r: nibrs_group(r.get("nibrs_code")), key="incident_id"),
    "colorado-springs-co": socrata_city("policedata.coloradosprings.gov", "bc88-hemr", "occurredfromdate",
                                        ["crimecode"], lambda r: nibrs_group(r.get("crimecode")), key="casenumber"),
    "cincinnati-oh": socrata_city("data.cincinnati-oh.gov", "t9kw-3jfx", "eventdate", ["starscategory"],
                                  lambda r: CIN_MAP.get((r.get("starscategory") or "").strip(), OTHER), key="reportnumber"),
    "atlanta-ga": arcgis_city("https://services3.arcgis.com/Et5Qfajgiyosiw4d/arcgis/rest/services/"
                              "OpenDataWebsite_Crime_view/FeatureServer/0", "OccurredFromDate", "NibrsUcrCode", key="IncidentNumber"),
    "baltimore-md": arcgis_city("https://services1.arcgis.com/UWYHeuuJISiGmgXx/arcgis/rest/services/"
                                "NIBRS_GroupA_Crime_Data/FeatureServer/0", "CrimeDateTime", "CrimeCode", key="CCNumber"),
    "minneapolis-mn": arcgis_city("https://services.arcgis.com/afSMGVsC7QlRK1kZ/arcgis/rest/services/"
                                  "Crime_Data/FeatureServer/0", "Occurred_Date", "NIBRS_Code", key="Case_Number"),
    "detroit-mi": arcgis_city("https://services2.arcgis.com/qvkbeam7Wirps6zC/arcgis/rest/services/"
                              "RMS_Crime_Incidents/FeatureServer/0", "incident_occurred_at", "offense_category",
                              mapper=lambda c: DET_MAP.get(c.upper(), OTHER), key="crime_id"),
}


def shape(months_counts, today):
    """Turn {month: {group: n}} into aligned lists, dropping the thin first month and the current month."""
    ms = sorted(m for m in months_counts if m >= f"{START:%Y-%m}")
    this_month = f"{today:%Y-%m}"
    ms = [m for m in ms if m < this_month]
    if not ms:
        return None
    serious = [sum(months_counts[m].get(g, 0) for g in GROUPS) for m in ms]
    # A city's current system starts at some point; before that its file holds only a trickle of old
    # records. Start the history at the first month with at least a third of the recent monthly level.
    recent = sorted(serious[-12:])[len(serious[-12:]) // 2]
    first = next((i for i, v in enumerate(serious) if v >= recent / 3), 0)
    ms, serious = ms[first:], serious[first:]
    by_group = {g: [months_counts[m].get(g, 0) for m in ms] for g in GROUPS}
    return {"months": ms, "serious": serious,
            "violent": [sum(by_group[g][i] for g in VIOLENT) for i in range(len(ms))],
            "property": [sum(by_group[g][i] for g in GROUPS[4:]) for i in range(len(ms))],
            "by_group": by_group, "other": [months_counts[m].get(OTHER, 0) for m in ms]}


def main():
    from collect_crimes import CITIES
    names = {k: (n, src, url) for k, n, _f, src, url in CITIES}
    try:
        with open(OUT) as f:
            old = json.load(f)
    except (OSError, ValueError):
        old = {"cities": {}}
    raw_old = {}
    try:
        with open(RAW) as f:
            raw_old = json.load(f)
    except (OSError, ValueError):
        pass
    today = dt.date.today()
    raw, cities = {}, {}
    for key, fetch in SOURCES.items():
        if key not in names:
            continue
        have = raw_old.get(key) or {}
        start = START
        if have:
            last = max(have)
            y, m = map(int, last.split("-"))
            m -= 3
            while m < 1:
                m += 12
                y -= 1
            start = dt.date(y, m, 1)
        try:
            fresh = fetch(start)
        except Exception as e:  # noqa: BLE001
            print(f"{key}: FAILED ({e}); keeping previous history", file=sys.stderr)
            fresh = {}
        merged = {m: v for m, v in have.items() if m < f"{start:%Y-%m}"}
        merged.update(fresh)
        if not fresh:
            merged = have
        raw[key] = merged
        s = shape(merged, today)
        if s:
            n, src, url = names[key]
            s.update({"name": n, "source": src, "source_url": url, "not_published": NOT_PUBLISHED.get(key, [])})
            cities[key] = s
            print(f"{key}: {s['months'][0]} to {s['months'][-1]}, last month {s['serious'][-1]} serious")
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w") as f:
        json.dump({"updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
                   "groups": GROUPS, "violent": VIOLENT, "since": f"{START:%Y-%m}",
                   "cities": cities}, f, separators=(",", ":"))
    with open(RAW, "w") as f:
        json.dump(raw, f, separators=(",", ":"))


if __name__ == "__main__":
    main()
