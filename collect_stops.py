"""Crimetracker Live - daily traffic stop collector.

Counts police traffic stops in the last 14 days for each city, using the
same dispatch logs as the 911 tracker (where officers log the stops they
make), plus Minneapolis's dedicated stop records, which add who was stopped
and whether anyone was searched. Writes:

  data/stops.json       - summary read by the Traffic Stops page
  data/stops-daily.csv  - running daily counts by city and outcome (history)
"""

import yearly_sources
import csv
import datetime as dt
import json
import os
import subprocess
import sys
import time
import urllib.parse

from collect_911 import DATA, UA, get_json, parse_iso, place, socrata, tidy, update_history

DAYS = 14
OUTCOMES = ["Citation", "Warning", "Arrest", "Report written", "No further action", "Not recorded"]


def outcome(text):
    """Map each city's own outcome wording onto a few plain categories."""
    t = " ".join((text or "").upper().replace("(", " ").replace(")", " ").split())
    if not t:
        return "Not recorded"
    if "NO ARREST" not in t and any(k in t for k in ("ARREST", "BOOKING", "BKG", "CUSTODY")):
        return "Arrest"
    if any(k in t for k in ("CITATION", "TAGGED", "TICKET", "SUMMONS")):
        return "Citation"
    if any(k in t for k in ("WARNING", "ADVISED", "REPRIMAND")):
        return "Warning"
    if "REPORT" in t:
        return "Report written"
    if any(k in t for k in ("NO ACTION", "NO POLICE ACTION", "ASSISTANCE RENDERED", "INTERACTION", "ASSIST", "DUPLICATE", "CANCEL",
                            "UNABLE TO LOCATE", "GONE ON ARRIVAL", "ALL OK", "STREET CHECK")):
        return "No further action"
    return "Not recorded"


# Stop records: (local datetime, reason, area, outcome text, extra dict)

def fetch_seattle(start, end):
    rows = socrata("data.seattle.gov", "33kz-ixgy", "cad_event_original_time_queued", "final_call_type",
                   "dispatch_neighborhood", "initial_call_type like 'TRAFFIC STOP%'", start, end,
                   extra_fields=("cad_event_clearance_description", "cad_event_number"))
    # One row per police unit sent, so keep each event once.
    rows = list({r.get("cad_event_number") or id(r): r for r in rows}.values())
    return [(parse_iso(r["cad_event_original_time_queued"]), r.get("final_call_type"),
             place(r.get("dispatch_neighborhood")), r.get("cad_event_clearance_description"), {}) for r in rows]


SF_DISP = {"CIT": "Citation", "ADV": "Warning", "ARR": "Arrest", "REP": "Report written",
           "HAN": "No further action", "ND": "No further action", "NOM": "No further action",
           "GOA": "No further action", "CAN": "No further action", "ADM": "No further action"}


def fetch_sf(start, end):
    rows = socrata("data.sf.gov", "2zdj-bwza", "received_datetime", "call_type_final_desc",
                   "analysis_neighborhood",
                   "agency='Police' AND onview_flag='Y' AND call_type_final_desc='TRAFFIC STOP'",
                   start, end, extra_fields=("disposition",))
    return [(parse_iso(r["received_datetime"]), "Traffic stop", r.get("analysis_neighborhood") or "",
             SF_DISP.get((r.get("disposition") or "").strip(), r.get("disposition")), {}) for r in rows]


PHX_CSV = {2026: "https://www.phoenixopendata.com/dataset/64a60154-3b2d-4583-8fb5-6d5e1b469c28/resource/"
                 "ed707785-26b6-4949-9b04-5700b8a0125c/download/"
                 "calls-for-service_2026-calls-for-service_callsforsrvc2026.csv"}


def fetch_phoenix(start, end):
    out = []
    for year in sorted({start.year, (end - dt.timedelta(seconds=1)).year}):
        url = PHX_CSV.get(year) or yearly_sources.phoenix_csv(year)
        if not url:
            print(f"  Phoenix: no CSV address for {year} yet", file=sys.stderr)
            continue
        for attempt in range(4):
            try:
                proc = subprocess.Popen(["curl", "-sSfL", "--max-time", "600", "-A", UA, url],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                rows = []
                with proc.stdout as r:
                    for row in csv.DictReader(b.decode("utf-8-sig", "replace") for b in r):
                        t = (row.get("FINAL_CALL_TYPE") or "").strip().upper()
                        if not t.startswith("VEHICLE STOP"):
                            continue
                        try:
                            when = dt.datetime.strptime((row.get("CALL_RECEIVED") or "").strip(),
                                                        "%m/%d/%Y %I:%M:%S %p")
                        except ValueError:
                            continue
                        if start <= when < end:
                            rows.append((when, "Vehicle stop", place(row.get("HUNDREDBLOCKADDR")),
                                         row.get("DISPOSITION"), {}))
                if proc.wait() != 0:
                    raise RuntimeError(proc.stderr.read().decode()[:300])
                out += rows
                break
            except Exception as e:  # noqa: BLE001
                print(f"  Phoenix attempt {attempt + 1} failed: {e}", file=sys.stderr)
                if attempt == 3:
                    raise
                time.sleep(20 * (attempt + 1))
    return out


def arcgis(base, where, fields):
    out, offset = [], 0
    while True:
        q = urllib.parse.urlencode({"where": where, "outFields": fields, "returnGeometry": "false",
                                    "orderByFields": "OBJECTID" if "Police_Stop" in base else "ESRI_OID",
                                    "resultOffset": offset, "resultRecordCount": 2000, "f": "json"})
        res = get_json(f"{base}?{q}")
        if "error" in res:
            raise RuntimeError(res["error"])
        out += [f["attributes"] for f in res.get("features", [])]
        if not res.get("exceededTransferLimit"):
            return out
        offset += 2000


def local(ms):
    # These layers store local wall-clock time as if it were UTC.
    return dt.datetime(1970, 1, 1) + dt.timedelta(milliseconds=ms)


def fetch_baltimore(start, end):
    base = ("https://services1.arcgis.com/UWYHeuuJISiGmgXx/ArcGIS/rest/services/"
            "CallsForService_CurrentYear/FeatureServer/0/query")
    where = (f"description = 'Traffic Stop' AND callDateTime >= TIMESTAMP '{start:%Y-%m-%d %H:%M:%S}' "
             f"AND callDateTime < TIMESTAMP '{end:%Y-%m-%d %H:%M:%S}'")
    return [(local(a["callDateTime"]), "Traffic stop", place(a.get("Neighborhood")), None, {})
            for a in arcgis(base, where, "callDateTime,Neighborhood") if a.get("callDateTime")]


MPLS_OUT = {"TAG": "Citation", "BKG": "Arrest", "ADV": "Warning", "RPR": "Warning", "RPT": "Report written"}


def fetch_minneapolis(start, end):
    base = ("https://services.arcgis.com/afSMGVsC7QlRK1kZ/arcgis/rest/services/"
            "Police_Stop_Data/FeatureServer/0/query")
    where = (f"problem = 'Traffic Law Enforcement (P)' AND responseDate >= TIMESTAMP "
             f"'{start:%Y-%m-%d %H:%M:%S}' AND responseDate < TIMESTAMP '{end:%Y-%m-%d %H:%M:%S}'")
    out = []
    for a in arcgis(base, where, "responseDate,reason,callDisposition,citationIssued,personSearch,"
                                 "vehicleSearch,race,neighborhood"):
        if not a.get("responseDate"):
            continue
        code = (a.get("callDisposition") or "")[:3]
        res = "Citation" if a.get("citationIssued") == "YES" else MPLS_OUT.get(code, a.get("callDisposition"))
        searched = None
        if a.get("personSearch") or a.get("vehicleSearch"):
            searched = "YES" in (a.get("personSearch"), a.get("vehicleSearch"))
        out.append((local(a["responseDate"]), a.get("reason") or "Traffic stop", place(a.get("neighborhood")),
                    res, {"race": a.get("race"), "searched": searched}))
    return out


def fetch_cincinnati(start, end):
    rows = socrata("data.cincinnati-oh.gov", "y8vb-stgi", "calldatetime", "problemtypedescription",
                   "snaneighborhood", "problemtypedescription='Traffic Stop'", start, end)
    return [(parse_iso(r["calldatetime"]), "Traffic stop", r.get("snaneighborhood") or "", None, {}) for r in rows]


def fetch_los_angeles(start, end):
    rows = socrata("data.lacity.org", "xjgu-z4ju", "dispatch_date", "call_type_text", None,
                   "call_type_text like '902%'", start, end, extra_fields=("dispatch_time",))
    out = []
    for r in rows:
        when = parse_iso(r["dispatch_date"])
        try:
            hh, mm = (r.get("dispatch_time") or "0:0").split(":")[:2]
            when = when.replace(hour=int(hh), minute=int(mm))
        except ValueError:
            pass
        out.append((when, "Traffic stop", "", None, {}))
    return out


def fetch_montgomery(start, end):
    # One row per violation; rows with the same date, time and place are one stop.
    # We read only date, time, place (to group rows), district, violation and outcome.
    rows = socrata("data.montgomerycountymd.gov", "4mse-ku6q", "date_of_stop", "violation_type", "subagency", None,
                   start, end, extra_fields=("time_of_stop", "location", "description", "arrest_type"))
    by = {}
    for r in rows:
        by.setdefault((r.get("date_of_stop"), r.get("time_of_stop"), r.get("location")), []).append(r)
    out = []
    for rs in by.values():
        r0 = rs[0]
        when = parse_iso(r0["date_of_stop"])
        try:
            hh, mm = (r0.get("time_of_stop") or "0:0").split(":")[:2]
            when = when.replace(hour=int(hh), minute=int(mm))
        except ValueError:
            pass
        types = {(r.get("violation_type") or "").upper() for r in rs}
        res = "Citation" if "CITATION" in types else "Warning" if types else None
        sub = (r0.get("subagency") or "").split(",")[0].strip()
        out.append((when, tidy(r0.get("description")) or "Traffic stop", sub if "District" in sub else "", res, {}))
    return out


CITIES = [
    ("seattle-wa", "Seattle, WA", fetch_seattle, "Seattle Police Department, Call Data (officer-initiated traffic stops)",
     "https://data.seattle.gov/d/33kz-ixgy"),
    ("phoenix-az", "Phoenix, AZ", fetch_phoenix, "Phoenix Police Department, Calls for Service (vehicle stops)",
     "https://www.phoenixopendata.com/dataset/calls-for-service"),
    ("san-francisco-ca", "San Francisco, CA", fetch_sf, "SF Dept. of Emergency Management, Dispatched Calls (traffic stops)",
     "https://data.sf.gov/d/2zdj-bwza"),
    ("baltimore-md", "Baltimore, MD", fetch_baltimore, "Baltimore Police, 911 Calls for Service (traffic stops)",
     "https://data.baltimorecity.gov/"),
    ("minneapolis-mn", "Minneapolis, MN", fetch_minneapolis, "Minneapolis Police Department, Police Stop Data",
     "https://opendata.minneapolismn.gov/datasets/police-stop-data"),
    ("los-angeles-ca", "Los Angeles, CA", fetch_los_angeles, "Los Angeles Police Department, Calls for Service (traffic stops)",
     "https://data.lacity.org/d/xjgu-z4ju"),
    ("cincinnati-oh", "Cincinnati, OH", fetch_cincinnati, "Cincinnati Police Department, Calls for Service (traffic stops)",
     "https://data.cincinnati-oh.gov/d/y8vb-stgi"),
    ("montgomery-county-md", "Montgomery County, MD", fetch_montgomery,
     "Montgomery County Police, Traffic Violations (grouped into stops)", "https://data.montgomerycountymd.gov/d/4mse-ku6q"),
]


def summarize(stops):
    if not stops:
        return None
    latest = max(s[0] for s in stops)
    day = latest.date() if latest.hour >= 23 else latest.date() - dt.timedelta(days=1)
    week = {day - dt.timedelta(days=i) for i in range(7)}
    prev = {day - dt.timedelta(days=i) for i in range(7, 14)}

    daily, by_out, by_race, area = {}, {k: 0 for k in OUTCOMES}, {}, {}
    searched = recorded = 0
    for when, reason, where, res, extra in stops:
        d = when.date()
        if d > day:
            continue
        cat = res if res in OUTCOMES else outcome(res)
        daily.setdefault(d, {k: 0 for k in OUTCOMES})[cat] += 1
        if d in week:
            by_out[cat] += 1
            if where:
                area[where] = area.get(where, 0) + 1
            if "race" in extra:
                by_race[extra["race"] or "Not recorded"] = by_race.get(extra["race"] or "Not recorded", 0) + 1
            if extra.get("searched") is not None:
                recorded += 1
                searched += 1 if extra["searched"] else 0

    def total(days):
        return sum(sum(daily.get(d, {}).values()) for d in days)

    this_week, last_week = total(week), total(prev)
    shown = sorted((s for s in stops if s[0].date() <= day), key=lambda s: s[0], reverse=True)[:5]
    has_outcomes = by_out["Not recorded"] < this_week
    out = {
        "data_through": day.isoformat(),
        "latest_day": {"date": day.isoformat(), "stops": total([day])},
        "week": {"start": min(week).isoformat(), "end": day.isoformat(), "stops": this_week},
        "previous_week": {"start": min(prev).isoformat(), "end": max(prev).isoformat(), "stops": last_week},
        "change_pct": round(100.0 * (this_week - last_week) / last_week, 1) if last_week else None,
        "outcomes": by_out if has_outcomes else None,
        "top_areas": [{"area": a, "stops": n} for a, n in sorted(area.items(), key=lambda x: -x[1])[:5]],
        "latest_stops": [{"time": s[0].strftime("%Y-%m-%dT%H:%M"), "reason": tidy(s[1]),
                          "area": s[2], "outcome": s[3] if s[3] in OUTCOMES else outcome(s[3])} for s in shown],
        "daily": {d.isoformat(): v for d, v in sorted(daily.items())},
    }
    if by_race:
        out["race"] = dict(sorted(by_race.items(), key=lambda x: -x[1]))
    if recorded:
        out["searched"] = {"searched": searched, "recorded": recorded}
    return out


def main():
    os.makedirs(DATA, exist_ok=True)
    out_path = os.path.join(DATA, "stops.json")
    previous = {}
    if os.path.exists(out_path):
        with open(out_path) as f:
            previous = json.load(f).get("cities", {})

    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    end = dt.datetime(now.year, now.month, now.day) + dt.timedelta(days=1)
    start = end - dt.timedelta(days=DAYS + 14)

    result, failures = {}, []
    for key, name, fetch, src, url in CITIES:
        print(f"{name}: fetching traffic stops")
        try:
            s = summarize(fetch(start, end))
            if not s:
                raise RuntimeError("no stops returned")
            s.update({"name": name, "source": src, "source_url": url,
                      "collected": now.strftime("%Y-%m-%dT%H:%MZ")})
            update_history(os.path.join(DATA, "stops-daily.csv"), key, s["daily"])
            result[key] = s
            print(f"  data through {s['data_through']}; week {s['week']['stops']} ({s['change_pct']}%)")
        except Exception as e:  # noqa: BLE001
            failures.append(name)
            print(f"  FAILED: {e}", file=sys.stderr)
            if key in previous:
                result[key] = previous[key]
                result[key]["stale"] = True

    for v in result.values():
        v.pop("daily", None)
    with open(out_path, "w") as f:
        json.dump({"updated": now.strftime("%Y-%m-%dT%H:%MZ"), "outcomes": OUTCOMES, "cities": result}, f, indent=1)
    print(f"Wrote {out_path} ({len(result)} cities)")
    if failures and len(failures) == len(CITIES):
        sys.exit(1)


if __name__ == "__main__":
    main()
