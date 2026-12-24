"""Crimetracker Live - daily 911 call collector.

Downloads the last 14 days of police calls for service from each city's
open-data portal, keeps calls that came from the public (drops officer-
initiated activity such as traffic stops and patrol checks), sorts them
into five broad types, and writes:

  data/911.json        - summary read by the 911 Calls page
  data/911-daily.csv   - running daily counts by city and type (history)

Standard library only, so it runs on GitHub Actions with no installs.
"""

import yearly_sources
import csv
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
UA = "CrimetrackerLive/0.1 (Read-Me.Org; open-data collector)"
DAYS = 14  # this week + previous week

# --------------------------------------------------------------------------
# Call types
# --------------------------------------------------------------------------

CATEGORIES = ["Violence or threats", "Theft or break-in", "Disturbance", "Traffic", "Other"]

# Officer-initiated activity. Dropped for cities whose data has no flag for it.
OFFICER = re.compile(
    r"VEHICLE STOP|SUBJECT STOP|TRAFFIC STOP|PED(ESTRIAN)? STOP|BUSINESS CHECK|FOOT PATROL|"
    r"INTENSIVE PATROL|DIRECTED PATROL|PREMISE CHECK|AREA CHECK|PR CONTACT|COMMUNITY ENGAGEMENT|"
    r"WARRANT|BACK-?UP|WAGON WANTED|SUPPLEMENT|RETURN FOR ADDITIONAL|REPAIRS/SERVICE|"
    r"PERSONAL RELIEF|FOLLOW UP|PRIVATE TOW|TOW IMPOUND|TRANSPORT|EXTRADITION|PRISONER|CALL BY PHONE|"
    r"OFFICER INITIATED|ONVIEW|RADIO TEST|WARR\b|WANTED ON|UNFOUNDED|CLSD|SIGNAL OUT|POLICE NOTIFY|SUPV|"
    r"RA POLICE|EP +PAPERS|PICKUP ORDERS|INV STOP|SEARCH ?& ?SEIZURE|POLICE INFO|DEPT ACCIDENT|HOME DETENTION|"
    r"ESCORT|COMMUNITY MEET|LAB REQUEST|\bREPO\b|FIELD INTERVIEW|DETAIL|K9|SCOOTER +STOP|IMMEDIATE INC|"
    r"BIKE PATROL|INTENSIVE|SPECIAL ATTENTION"
)

# Calls about people's health, crises or abuse. Counted in the totals but never
# listed individually under "Latest calls".
SENSITIVE = re.compile(
    r"SUICID|MENTAL|PSYCH|CRISIS|MEDICAL|OVERDOSE|\bOD\b|INJURED|SICK|WELFARE|WELL[ -]?BEING|DEAD|DEATH|"
    r"MISSING|SEX|RAPE|CHILD|JUVENILE|DOMESTIC|\bDV\b|FAMILY|ABUSE|INDECENT|DOWN PERSON|"
    r"PASSED OUT|CUSTODIAL|PROTECTION|LANDLORD|CIVIL|\bDOA\b|BEHAV|LEWD|EXPART|PROT\b|PEAC|NONBREATH|SICK|OVERDOSE"
)

HEALTH = re.compile(
    r"SUICID|MENTAL|PSYCH|CRISIS|MEDICAL|OVERDOSE|INJURED/SICK|SICK PERSON|SICK CASE|INJURED PERSON|WELFARE|"
    r"WELL[ -]?BEING|DEAD BODY|DEATH|\bDOA\b|NONBREATH|MISSING|ANIMAL|FIRE\b|WATER RESCUE"
)
ALARM = re.compile(r"ALARM")
VIOLENCE = re.compile(
    r"ASSAULT|ASLT|BATTERY|FIGHT|SHOT|SHOOT|GUN|FIREARM|KNIFE|WEAPON|ROBBERY|HOLD ?UP|THREAT|HARASS|"
    r"DOMESTIC|\bDV\b|STAB|HOMICIDE|MURDER|KIDNAP|EXTORTION|SEXUAL|RAPE|CHILD ABUSE|ADW|PERSON W/|"
    r"CAR ?JACK|AGG|ARMED|CUTTING"
)
THEFT = re.compile(
    r"THEFT|BURGLAR|STOLEN|SHOPLIFT|LARCENY|BREAKING IN|BREAK-IN|CAR PROWL|FRAUD|AUTO BOOST|STRIP|"
    r"PICKPOCKET|PURSE SNATCH|EMBEZZ|FORGERY"
)
TRAFFIC = re.compile(
    r"ACCIDENT|ACC\b|PRKG|DWI|COLLISION|MVC|HIT ?(&|AND) ?RUN|TRAFFIC|TRAF\b|PARKING|PARKED|RECKLESS|SPEEDING|"
    r"RACING|D\.?U\.?I|DRUNK DRIV|MOTORIST|ABANDONED (VEH|CAR|AUTO)|DISABLED VEH|STRANDED|BLOCKING"
)
DISTURB = re.compile(
    r"DISTURB|NOISE|LOUD|TRESPASS|DISORDER|NUISANCE|SUSPICIOUS|PROWLER|UNWANTED|DISPUTE|DRUNK|"
    r"SCREAM|LOITER|FIREWORK|PANHANDL|JUVENILES|JUV |PARTY|FIGHT|INTOXICAT|SQUEEGEE|LEWD"
)


def categorize(t):
    t = (t or "").upper()
    if HEALTH.search(t) or ALARM.search(t):
        return "Other"
    if VIOLENCE.search(t):
        return "Violence or threats"
    if THEFT.search(t):
        return "Theft or break-in"
    if TRAFFIC.search(t):
        return "Traffic"
    if DISTURB.search(t):
        return "Disturbance"
    return "Other"


def place(s):
    """'41XX E CHANDLER BL' -> '41XX E Chandler Bl'; 'S  33RD AV' -> 'S 33rd Av'."""
    s = re.sub(r"\s+", " ", (s or "").strip()).title()
    s = re.sub(r"(\d)Xx\b", r"\1XX", s)
    return re.sub(r"(\d)(St|Nd|Rd|Th)\b", lambda m: m.group(1) + m.group(2).lower(), s)


def tidy(s):
    """'LOUD NOISE DISTURBANCE  ' -> 'Loud noise disturbance'."""
    s = re.sub(r"\s+", " ", (s or "").strip())
    return s[:1].upper() + s[1:].lower() if s.isupper() else s


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------

def get_json(url, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            if i == tries - 1:
                raise
            print(f"  retry {i + 1} after error: {e}", file=sys.stderr)
            time.sleep(5 * (i + 1))


def parse_iso(s):
    return dt.datetime.fromisoformat(s[:19])


# --------------------------------------------------------------------------
# Fetchers. Each returns a list of (local datetime, call type, area, sensitive_flag)
# for calls from the public between start (inclusive) and end (exclusive).
# --------------------------------------------------------------------------

def socrata(domain, dataset, time_f, type_f, area_f, extra_where, start, end, extra_fields=()):
    fields = [time_f, type_f] + ([area_f] if area_f else []) + list(extra_fields)
    where = f"{time_f} >= '{start:%Y-%m-%dT%H:%M:%S}' AND {time_f} < '{end:%Y-%m-%dT%H:%M:%S}'"
    if extra_where:
        where += f" AND ({extra_where})"
    rows, offset, page = [], 0, 50000
    while True:
        q = urllib.parse.urlencode({
            "$select": ",".join(fields), "$where": where, "$order": f"{time_f} ASC",
            "$limit": page, "$offset": offset,
        })
        batch = get_json(f"https://{domain}/resource/{dataset}.json?{q}")
        rows.extend(batch)
        if len(batch) < page:
            return rows
        offset += page


def fetch_seattle(start, end):
    rows = socrata(
        "data.seattle.gov", "33kz-ixgy", "cad_event_original_time_queued", "final_call_type",
        "dispatch_neighborhood",
        "call_type in ('911','TELEPHONE OTHER, NOT 911','TEXT MESSAGE','ALARM CALL (NOT POLICE ALARM)')",
        start, end, extra_fields=("cad_event_number",),
    )
    # Seattle lists one row per police unit sent, so one call can appear several times.
    rows = list({r.get("cad_event_number") or id(r): r for r in rows}.values())
    return [(parse_iso(r["cad_event_original_time_queued"]), r.get("final_call_type"),
             place(r.get("dispatch_neighborhood")), False) for r in rows]


def fetch_sf(start, end):
    rows = socrata(
        "data.sf.gov", "2zdj-bwza", "received_datetime", "call_type_final_desc",
        "analysis_neighborhood", "agency='Police' AND onview_flag='N'", start, end,
        extra_fields=("sensitive_call",),
    )
    return [(parse_iso(r["received_datetime"]), r.get("call_type_final_desc"),
             r.get("analysis_neighborhood") or "", bool(r.get("sensitive_call"))) for r in rows]


def fetch_nola(start, end):
    # One dataset per year; ask for every year the window touches.
    ids = {2026: "es9j-6y5d"}
    out = []
    for year in sorted({start.year, (end - dt.timedelta(seconds=1)).year}):
        ds = ids.get(year) or yearly_sources.nola_dataset(year)
        if not ds:
            print(f"  New Orleans: no dataset id for {year} yet - add it to ids", file=sys.stderr)
            continue
        rows = socrata("data.nola.gov", ds, "timecreate", "typetext", "policedistrict",
                       "selfinitiated='N'", start, end)
        out += [(parse_iso(r["timecreate"]), r.get("typetext"),
                 f"Police District {r['policedistrict']}" if r.get("policedistrict") else "", False)
                for r in rows]
    return out


PHX_CSV = {2026: "https://www.phoenixopendata.com/dataset/64a60154-3b2d-4583-8fb5-6d5e1b469c28/resource/"
                 "ed707785-26b6-4949-9b04-5700b8a0125c/download/"
                 "calls-for-service_2026-calls-for-service_callsforsrvc2026.csv"}


def fetch_phoenix(start, end):
    """Phoenix's query service times out, so stream the year's CSV file instead."""
    out = []
    for year in sorted({start.year, (end - dt.timedelta(seconds=1)).year}):
        url = PHX_CSV.get(year) or yearly_sources.phoenix_csv(year)
        if not url:
            print(f"  Phoenix: no CSV address for {year} yet - add it to PHX_CSV", file=sys.stderr)
            continue
        for attempt in range(4):
            try:
                # curl follows the redirect to the storage link without altering it
                # (Python's urllib re-encodes it and breaks the link's signature).
                proc = subprocess.Popen(["curl", "-sSfL", "--max-time", "600", "-A", UA, url],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                with proc.stdout as r:
                    lines = (b.decode("utf-8-sig", "replace") for b in r)
                    rows = []
                    for row in csv.DictReader(lines):
                        try:
                            when = dt.datetime.strptime((row.get("CALL_RECEIVED") or "").strip(),
                                                        "%m/%d/%Y %I:%M:%S %p")
                        except ValueError:
                            continue
                        if not (start <= when < end):
                            continue
                        t = (row.get("FINAL_CALL_TYPE") or "").strip()
                        if OFFICER.search(t.upper()):
                            continue
                        rows.append((when, t, place(row.get("HUNDREDBLOCKADDR")), False))
                if proc.wait() != 0:
                    raise RuntimeError(proc.stderr.read().decode()[:300])
                out += rows
                break
            except Exception as e:  # noqa: BLE001
                print(f"  Phoenix CSV attempt {attempt + 1} failed: {e}", file=sys.stderr)
                if attempt == 3:
                    raise
                time.sleep(20 * (attempt + 1))
    return out


def fetch_baltimore(start, end):
    base = ("https://services1.arcgis.com/UWYHeuuJISiGmgXx/ArcGIS/rest/services/"
            "CallsForService_CurrentYear/FeatureServer/0/query")
    # Times in this layer are local wall-clock times stored as if they were UTC.
    where = (f"callDateTime >= TIMESTAMP '{start:%Y-%m-%d %H:%M:%S}' AND "
             f"callDateTime < TIMESTAMP '{end:%Y-%m-%d %H:%M:%S}'")
    out, offset = [], 0
    while True:
        q = urllib.parse.urlencode({
            "where": where, "outFields": "callDateTime,description,Neighborhood",
            "returnGeometry": "false", "orderByFields": "ESRI_OID", "resultOffset": offset,
            "resultRecordCount": 2000, "f": "json",
        })
        res = get_json(f"{base}?{q}")
        if "error" in res:
            raise RuntimeError(res["error"])
        for f in res.get("features", []):
            a = f["attributes"]
            t = a.get("description") or ""
            # Baltimore writes officer-initiated activity in mixed case
            # ("Business Check", "Foot Patrol") and public calls in capitals.
            if t != t.upper() or OFFICER.search(t.upper()) or not a.get("callDateTime"):
                continue
            when = dt.datetime(1970, 1, 1) + dt.timedelta(milliseconds=a["callDateTime"])
            out.append((when, t, place(a.get("Neighborhood")), False))
        if not res.get("exceededTransferLimit"):
            return out
        offset += 2000


def fetch_cincinnati(start, end):
    rows = socrata("data.cincinnati-oh.gov", "y8vb-stgi", "calldatetime", "problemtypedescription",
                   "snaneighborhood", "responsetype = 'Unit Dispatched'", start, end)
    return [(parse_iso(r["calldatetime"]), r.get("problemtypedescription"), r.get("snaneighborhood") or "", False)
            for r in rows]


KC_DIV = {"CPD": "Central Patrol", "EPD": "East Patrol", "MPD": "Metro Patrol", "NPD": "North Patrol",
          "SCP": "South Patrol", "SPD": "South Patrol", "SHO": "Shoal Creek Patrol", "SCPD": "Shoal Creek Patrol"}


def fetch_kansas_city(start, end):
    rows = socrata("data.kcmo.org", "4cef-rqti", "incident_date", "type_description", "division",
                   "type_description != 'KCFD INCIDENT'", start, end)
    return [(parse_iso(r["incident_date"]), r.get("type_description"),
             KC_DIV.get((r.get("division") or "").strip().upper(), ""), False) for r in rows]


def fetch_montgomery(start, end):
    # Calls with no call-routing time are officer-initiated; leave them out.
    rows = socrata("data.montgomerycountymd.gov", "98cc-bc7d", "start_time", "initial_type",
                   "police_district_number", "calltime_callroute != '0'", start, end)
    out = []
    for r in rows:
        d = re.match(r"(\d)D", (r.get("police_district_number") or "").strip().upper())
        out.append((parse_iso(r["start_time"]), r.get("initial_type"), f"District {d.group(1)}" if d else "", False))
    return out


def fetch_los_angeles(start, end):
    # Officer-initiated activity (CODE 6, CODE 7 and the like, traffic stops) is left out.
    rows = socrata("data.lacity.org", "xjgu-z4ju", "dispatch_date", "call_type_text", None,
                   "call_type_text not like 'CODE %' AND call_type_text not like '902%'",
                   start, end, extra_fields=("dispatch_time",))
    out = []
    for r in rows:
        when = parse_iso(r["dispatch_date"])
        try:
            hh, mm = (r.get("dispatch_time") or "0:0").split(":")[:2]
            when = when.replace(hour=int(hh), minute=int(mm))
        except ValueError:
            pass
        out.append((when, re.sub(r"^\d+\w?\s+", "", r.get("call_type_text") or ""), "", False))
    return out


CITIES = [
    # key, display name, fetcher, source label, source url
    ("seattle-wa", "Seattle, WA", fetch_seattle, "Seattle Police Department, Call Data",
     "https://data.seattle.gov/d/33kz-ixgy"),
    ("phoenix-az", "Phoenix, AZ", fetch_phoenix, "Phoenix Police Department, Calls for Service",
     "https://www.phoenixopendata.com/dataset/calls-for-service"),
    ("san-francisco-ca", "San Francisco, CA", fetch_sf,
     "SF Dept. of Emergency Management, Dispatched Calls for Service (Closed)",
     "https://data.sf.gov/d/2zdj-bwza"),
    ("baltimore-md", "Baltimore, MD", fetch_baltimore, "Baltimore Police, 911 Calls for Service",
     "https://data.baltimorecity.gov/"),
    ("new-orleans-la", "New Orleans, LA", fetch_nola, "New Orleans Police Department, Calls for Service",
     "https://data.nola.gov/d/es9j-6y5d"),
    ("los-angeles-ca", "Los Angeles, CA", fetch_los_angeles, "Los Angeles Police Department, Calls for Service",
     "https://data.lacity.org/d/xjgu-z4ju"),
    ("cincinnati-oh", "Cincinnati, OH", fetch_cincinnati, "Cincinnati Police Department, Calls for Service",
     "https://data.cincinnati-oh.gov/d/y8vb-stgi"),
    ("kansas-city-mo", "Kansas City, MO", fetch_kansas_city, "Kansas City Police Department, 911 Calls for Service",
     "https://data.kcmo.org/d/4cef-rqti"),
    ("montgomery-county-md", "Montgomery County, MD", fetch_montgomery,
     "Montgomery County Police, Dispatched Incidents", "https://data.montgomerycountymd.gov/d/98cc-bc7d"),
]


# --------------------------------------------------------------------------
# Summaries
# --------------------------------------------------------------------------

def summarize(calls):
    if not calls:
        return None
    latest = max(c[0] for c in calls)
    # Last complete day in the data: if the newest call is before 11pm,
    # that day is probably still being filled in, so use the day before.
    day = latest.date() if latest.hour >= 23 else latest.date() - dt.timedelta(days=1)
    week = [day - dt.timedelta(days=i) for i in range(7)]
    prev = [day - dt.timedelta(days=i) for i in range(7, 14)]

    daily = {}
    for when, t, area, sens in calls:
        d = when.date()
        if d > day:
            continue
        cat = categorize(t)
        daily.setdefault(d, {k: 0 for k in CATEGORIES})[cat] += 1

    def total(days):
        return sum(sum(daily.get(d, {}).values()) for d in days)

    by_type = {k: sum(daily.get(d, {}).get(k, 0) for d in week) for k in CATEGORIES}
    this_week, last_week = total(week), total(prev)
    change = round(100.0 * (this_week - last_week) / last_week, 1) if last_week else None

    shown = [c for c in calls
             if c[0].date() <= day and not c[3] and not SENSITIVE.search((c[1] or "").upper())]
    shown.sort(key=lambda c: c[0], reverse=True)
    latest_calls = [{"time": c[0].strftime("%Y-%m-%dT%H:%M"), "type": tidy(c[1]),
                     "category": categorize(c[1]), "area": c[2]} for c in shown[:5]]

    return {
        "data_through": day.isoformat(),
        "latest_day": {"date": day.isoformat(), "calls": total([day])},
        "week": {"start": week[-1].isoformat(), "end": day.isoformat(), "calls": this_week},
        "previous_week": {"start": prev[-1].isoformat(), "end": prev[0].isoformat(), "calls": last_week},
        "change_pct": change,
        "by_type": by_type,
        "latest_calls": latest_calls,
        "daily": {d.isoformat(): v for d, v in sorted(daily.items())},
    }


def update_history(path, key, daily):
    rows = {}
    if os.path.exists(path):
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                rows[(r["city"], r["date"], r["type"])] = r["calls"]
    for d, cats in daily.items():
        for cat, n in cats.items():
            rows[(key, d, cat)] = str(n)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["city", "date", "type", "calls"])
        for (c, d, t), n in sorted(rows.items()):
            w.writerow([c, d, t, n])


def main():
    os.makedirs(DATA, exist_ok=True)
    out_path = os.path.join(DATA, "911.json")
    previous = {}
    if os.path.exists(out_path):
        with open(out_path) as f:
            previous = json.load(f).get("cities", {})

    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    end = dt.datetime(now.year, now.month, now.day) + dt.timedelta(days=1)
    start = end - dt.timedelta(days=DAYS + 21)  # extra margin for cities that publish late

    result, failures = {}, []
    for key, name, fetch, src, url in CITIES:
        print(f"{name}: fetching {start:%Y-%m-%d} to {end:%Y-%m-%d}")
        try:
            calls = fetch(start, end)
            s = summarize(calls)
            if not s:
                raise RuntimeError("no calls returned")
            s.update({"name": name, "source": src, "source_url": url,
                      "collected": now.strftime("%Y-%m-%dT%H:%MZ")})
            update_history(os.path.join(DATA, "911-daily.csv"), key, s["daily"])
            result[key] = s
            print(f"  {len(calls)} public calls; data through {s['data_through']}; "
                  f"week {s['week']['calls']} ({s['change_pct']}%)")
        except Exception as e:  # noqa: BLE001
            failures.append(name)
            print(f"  FAILED: {e}", file=sys.stderr)
            if key in previous:
                result[key] = previous[key]
                result[key]["stale"] = True

    for v in result.values():
        v.pop("daily", None)

    with open(out_path, "w") as f:
        json.dump({"updated": now.strftime("%Y-%m-%dT%H:%MZ"), "categories": CATEGORIES,
                   "cities": result}, f, indent=1)
    print(f"Wrote {out_path} ({len(result)} cities)")
    if failures and len(failures) == len(CITIES):
        sys.exit(1)


if __name__ == "__main__":
    main()
