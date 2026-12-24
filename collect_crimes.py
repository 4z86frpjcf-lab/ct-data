"""Crimetracker Live - reported crimes collector.

Counts crimes reported to police in cities that publish incident data daily, grouped into the
seven serious offenses used in national crime statistics:
murder, rape and sexual assault, robbery, aggravated assault, burglary, theft, vehicle theft.
Everything else (vandalism, simple assault, fraud, drugs and so on) is counted as "other offenses".

  Seattle       - SPD Crime Data (data.seattle.gov tazs-3rd5), NIBRS offense codes, by precinct
  San Francisco - Police Incident Reports (data.sf.gov wg3w-h783), by neighborhood
  Philadelphia  - Crime Incidents (phl.carto.com incidents_part1_part2), by police district
  Dallas        - Police Incidents (dallasopendata.com qv6i-rri7), NIBRS codes, by division
  Austin        - Crime Reports (data.austintexas.gov fdj4-gpfu), NIBRS codes, by council district
  Chicago       - Crimes 2001 to Present (data.cityofchicago.org ijzp-q8t2), FBI codes, by district
                  (published about a week behind)
  Denver        - Crime offenses (ArcGIS ODC_CRIME_OFFENSES_P), by police district
  Los Angeles   - LAPD NIBRS Offenses (data.lacity.org k7nn-b2ep), by area (about 10 days behind)
  Kansas City, Baton Rouge, Montgomery County MD, Colorado Springs - NIBRS offense codes
  Cincinnati    - Reported Crime (STARS categories), by neighborhood

Only counts, offense types and areas are published - never names, addresses or victims.
Writes data/crimes.json and data/crimes-daily.csv.
"""

import datetime as dt
import json
import os
import statistics
import sys
import urllib.parse

from collect_911 import DATA, get_json, parse_iso, socrata, tidy, update_history

DAYS = 45
GROUPS = ["Murder", "Rape and sexual assault", "Robbery", "Aggravated assault",
          "Burglary", "Theft", "Vehicle theft"]
VIOLENT = GROUPS[:4]
OTHER = "Other offenses"

NIBRS = {"09A": "Murder", "11A": "Rape and sexual assault", "11B": "Rape and sexual assault",
         "11C": "Rape and sexual assault", "11D": "Rape and sexual assault", "120": "Robbery",
         "13A": "Aggravated assault", "220": "Burglary", "240": "Vehicle theft"}


def nibrs_group(code):
    c = (code or "").strip().upper()
    if c in NIBRS:
        return NIBRS[c]
    if len(c) == 3 and c.startswith("23"):
        return "Theft"
    return OTHER


def fetch_seattle(start, end):
    rows = socrata("data.seattle.gov", "tazs-3rd5", "offense_date", "nibrs_offense_code", "precinct", None,
                   start, end, extra_fields=("offense_id", "nibrs_offense_code_description"))
    rows = list({r.get("offense_id") or id(r): r for r in rows}.values())
    out = []
    for r in rows:
        p = (r.get("precinct") or "").strip().capitalize()
        area = f"{p} precinct" if p and p not in ("-", "Ooj", "Unknown") else None
        out.append((parse_iso(r["offense_date"]), nibrs_group(r.get("nibrs_offense_code")),
                    tidy(r.get("nibrs_offense_code_description")), area))
    return out


SF_SKIP = {"Non-Criminal", "Lost Property", "Case Closure", "Missing Person", "Courtesy Report",
           "Suspicious Occ", "Suspicious", "Warrant", "Traffic Collision", "Fire Report",
           "Vehicle Misplaced", "Vehicle Impounded", "Recovered Vehicle", "Other Miscellaneous",
           "Miscellaneous Investigation", "Traffic Violation Arrest"}
SF_MAP = {"Homicide": "Murder", "Rape": "Rape and sexual assault", "Robbery": "Robbery",
          "Burglary": "Burglary", "Larceny Theft": "Theft", "Motor Vehicle Theft": "Vehicle theft"}


def fetch_sf(start, end):
    rows = socrata("data.sf.gov", "wg3w-h783", "incident_datetime", "incident_category", "analysis_neighborhood",
                   None, start, end, extra_fields=("incident_id", "incident_code", "incident_subcategory",
                                                   "incident_description"))
    rows = list({(r.get("incident_id"), r.get("incident_code")): r for r in rows}.values())
    out = []
    for r in rows:
        cat = (r.get("incident_category") or "").strip()
        if not cat or cat in SF_SKIP:
            continue
        g = SF_MAP.get(cat, OTHER)
        if cat == "Assault":
            g = "Aggravated assault" if "Aggravated" in (r.get("incident_subcategory") or "") else OTHER
        if cat.startswith("Motor Vehicle Theft"):
            g = "Vehicle theft"
        out.append((parse_iso(r["incident_datetime"]), g, tidy(r.get("incident_description")),
                    r.get("analysis_neighborhood") or None))
    return out


PHL_UCR = {"200": "Rape and sexual assault", "300": "Robbery", "400": "Aggravated assault",
           "500": "Burglary", "600": "Theft", "700": "Vehicle theft"}


def fetch_philadelphia(start, end):
    q = ("SELECT dispatch_date, dispatch_time, ucr_general, text_general_code, dc_dist "
         "FROM incidents_part1_part2 WHERE dispatch_date >= '%s' AND dispatch_date < '%s'"
         % (start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")))
    data = get_json("https://phl.carto.com/api/v2/sql?" + urllib.parse.urlencode({"q": q}))
    out = []
    for r in data.get("rows", []):
        text = (r.get("text_general_code") or "").strip()
        ucr = str(r.get("ucr_general") or "").strip()
        if ucr == "100":
            g = "Murder" if "Criminal" in text else OTHER
        else:
            g = PHL_UCR.get(ucr, OTHER)
        t = (r.get("dispatch_time") or "00:00:00")[:8]
        when = dt.datetime.fromisoformat(f"{r['dispatch_date']}T{t}")
        dist = (r.get("dc_dist") or "").lstrip("0")
        out.append((when, g, tidy(text), f"District {dist}" if dist else None))
    return out


def fetch_dallas(start, end):
    rows = socrata("www.dallasopendata.com", "qv6i-rri7", "date1", "nibrs_code", "division", None,
                   start, end, extra_fields=("incidentnum", "nibrs_crime", "time1"))
    rows = list({(r.get("incidentnum"), r.get("nibrs_code")): r for r in rows}.values())
    out = []
    for r in rows:
        when = dt.datetime.fromisoformat(r["date1"][:10] + "T" + (r.get("time1") or "00:00")[:5])
        div = (r.get("division") or "").strip().title()
        out.append((when, nibrs_group(r.get("nibrs_code")), tidy(r.get("nibrs_crime")),
                    f"{div} division" if div else None))
    return out


def fetch_austin(start, end):
    rows = socrata("data.austintexas.gov", "fdj4-gpfu", "occ_date", "ucr_category", "council_district", None,
                   start, end, extra_fields=("incident_report_number", "crime_type", "occ_time"))
    rows = list({(r.get("incident_report_number"), r.get("ucr_category"), r.get("crime_type")): r
                 for r in rows}.values())
    out = []
    for r in rows:
        t = (r.get("occ_time") or "0").zfill(4)
        when = parse_iso(r["occ_date"]).replace(hour=min(int(t[:2]), 23), minute=min(int(t[2:4]), 59))
        cd = (r.get("council_district") or "").strip()
        out.append((when, nibrs_group(r.get("ucr_category")), tidy(r.get("crime_type")),
                    f"Council district {cd}" if cd else None))
    return out


CHI_FBI = {"01A": "Murder", "02": "Rape and sexual assault", "03": "Robbery", "04A": "Aggravated assault",
           "04B": "Aggravated assault", "05": "Burglary", "06": "Theft", "07": "Vehicle theft"}


def fetch_chicago(start, end):
    rows = socrata("data.cityofchicago.org", "ijzp-q8t2", "date", "fbi_code", "district", None,
                   start, end, extra_fields=("case_number", "primary_type", "description"))
    rows = list({(r.get("case_number"), r.get("fbi_code")): r for r in rows}.values())
    out = []
    for r in rows:
        d = (r.get("district") or "").lstrip("0")
        out.append((parse_iso(r["date"]), CHI_FBI.get((r.get("fbi_code") or "").upper(), OTHER),
                    tidy(r.get("primary_type")), f"District {d}" if d else None))
    return out


# Some cities leave sex offenses out of their public crime data to protect victims.
NOT_PUBLISHED = {"dallas-tx": ["Rape and sexual assault"], "denver-co": ["Rape and sexual assault"]}

DEN_URL = ("https://services1.arcgis.com/zdB7qR0BtYrg0Xpl/arcgis/rest/services/"
           "ODC_CRIME_OFFENSES_P/FeatureServer/324/query")
DEN_MAP = {"murder": "Murder", "sexual-assault": "Rape and sexual assault", "robbery": "Robbery",
           "aggravated-assault": "Aggravated assault", "burglary": "Burglary", "larceny": "Theft",
           "theft-from-motor-vehicle": "Theft", "auto-theft": "Vehicle theft"}


def fetch_denver(start, end):
    where = (f"IS_CRIME=1 AND REPORTED_DATE >= timestamp '{start:%Y-%m-%d %H:%M:%S}' "
             f"AND REPORTED_DATE < timestamp '{end:%Y-%m-%d %H:%M:%S}'")
    out, offset = [], 0
    while True:
        q = urllib.parse.urlencode({
            "where": where, "outFields": "OFFENSE_ID,OFFENSE_TYPE_ID,OFFENSE_CATEGORY_ID,REPORTED_DATE,DISTRICT_ID",
            "orderByFields": "OBJECTID", "resultOffset": offset, "resultRecordCount": 2000,
            "returnGeometry": "false", "f": "json"})
        data = get_json(f"{DEN_URL}?{q}")
        if "error" in data:
            raise RuntimeError(data["error"])
        feats = data.get("features", [])
        for f in feats:
            a = f["attributes"]
            when = dt.datetime.fromtimestamp(a["REPORTED_DATE"] / 1000, dt.timezone.utc)
            when = (when - dt.timedelta(hours=7)).replace(tzinfo=None)  # Mountain time, near enough for daily counts
            d = str(a.get("DISTRICT_ID") or "").strip()
            out.append((when, DEN_MAP.get(a.get("OFFENSE_CATEGORY_ID"), OTHER),
                        tidy((a.get("OFFENSE_TYPE_ID") or "").replace("-", " ")),
                        f"District {d}" if d and d.isdigit() else None))
        if len(feats) < 2000 and not data.get("exceededTransferLimit"):
            return out
        offset += len(feats)



def fetch_los_angeles(start, end):
    rows = socrata("data.lacity.org", "k7nn-b2ep", "date_occ", "nibr_code", "area_name", None,
                   start, end, extra_fields=("uniquenibrno", "nibr_description", "time_occ"))
    rows = list({r.get("uniquenibrno") or id(r): r for r in rows}.values())
    out = []
    for r in rows:
        t = (r.get("time_occ") or "0").zfill(4)
        when = parse_iso(r["date_occ"]).replace(hour=min(int(t[:2]), 23), minute=min(int(t[2:4]), 59))
        desc = (r.get("nibr_description") or "")
        desc = max(desc.split(" - "), key=lambda x: sum(ch.isalpha() for ch in x)) if desc else desc
        a = (r.get("area_name") or "").strip()
        out.append((when, nibrs_group(r.get("nibr_code")), tidy(desc), f"{a} area" if a else None))
    return out


def _nibrs_city(domain, dataset, time_f, code_f, area_f, key_f, desc_f, area_fmt):
    def fetch(start, end):
        rows = socrata(domain, dataset, time_f, code_f, area_f, None, start, end,
                       extra_fields=tuple(f for f in (key_f, desc_f) if f))
        rows = list({(r.get(key_f), r.get(code_f)): r for r in rows}.values())
        out = []
        for r in rows:
            a = (r.get(area_f) or "").strip() if area_f else ""
            out.append((parse_iso(r[time_f]), nibrs_group(r.get(code_f)), tidy(r.get(desc_f)),
                        area_fmt(a) if a else None))
        return out
    return fetch


fetch_kansas_city = _nibrs_city("data.kcmo.org", "f7wj-ckmw", "from_date", "ibrs", "area", "report", "description",
                                lambda a: {"MPD": "Metro patrol", "CPD": "Central patrol", "EPD": "East patrol",
                                           "NPD": "North patrol", "SPD": "South patrol", "SCP": "Shoal Creek patrol"}
                                .get(a.upper(), f"{a} patrol"))
fetch_baton_rouge = _nibrs_city("data.brla.gov", "pbin-pcm7", "charge_date", "nibrs_code", "district",
                                "incident_number", "offense_description", lambda a: f"District {a}")
fetch_montgomery_md = _nibrs_city("data.montgomerycountymd.gov", "icn6-v9z3", "start_date", "nibrs_code", "district",
                                  "incident_id", "crimename3", lambda a: a.title())
fetch_colorado_springs = _nibrs_city("policedata.coloradosprings.gov", "bc88-hemr", "occurredfromdate", "crimecode",
                                     "patrol_division", "casenumber", "crimecodedescription",
                                     lambda a: f"{a.title()} division")

CIN_MAP = {"Homicide": "Murder", "Rape": "Rape and sexual assault", "Robbery": "Robbery",
           "Aggravated Assault": "Aggravated assault", "Burglary/BE": "Burglary", "Personal/Other Theft": "Theft",
           "Theft from Auto": "Theft", "Auto Theft": "Vehicle theft"}


def fetch_cincinnati(start, end):
    rows = socrata("data.cincinnati-oh.gov", "t9kw-3jfx", "eventdate", "starscategory", "snaneighborhood", None,
                   start, end, extra_fields=("reportnumber",))
    rows = list({(r.get("reportnumber"), r.get("starscategory")): r for r in rows}.values())
    out = []
    for r in rows:
        cat = (r.get("starscategory") or "").strip()
        out.append((parse_iso(r["eventdate"]), CIN_MAP.get(cat, OTHER), cat, r.get("snaneighborhood") or None))
    return out



def arcgis_rows(url, time_f, fields, start, end, extra_where=None):
    where = f"{time_f} >= timestamp '{start:%Y-%m-%d %H:%M:%S}' AND {time_f} < timestamp '{end:%Y-%m-%d %H:%M:%S}'"
    if extra_where:
        where += f" AND ({extra_where})"
    rows, offset = [], 0
    while True:
        q = urllib.parse.urlencode({"where": where, "outFields": ",".join([time_f] + list(fields)),
                                    "resultOffset": offset, "resultRecordCount": 2000,
                                    "returnGeometry": "false", "f": "json"})
        data = get_json(f"{url}/query?{q}")
        if "error" in data:
            raise RuntimeError(data["error"])
        feats = [f["attributes"] for f in data.get("features", [])]
        rows.extend(feats)
        if len(feats) < 2000 and not data.get("exceededTransferLimit"):
            return rows
        offset += len(feats)


def ms(v):
    return dt.datetime.fromtimestamp(v / 1000, dt.timezone.utc).replace(tzinfo=None)


def _arcgis_nibrs(url, time_f, code_f, area_f, key_f, desc_f, area_fmt, group=nibrs_group):
    def fetch(start, end):
        rows = arcgis_rows(url, time_f, [f for f in (code_f, area_f, key_f, desc_f) if f], start, end)
        rows = list({(r.get(key_f), r.get(code_f)): r for r in rows}.values())
        out = []
        for r in rows:
            if not r.get(time_f):
                continue
            a = str(r.get(area_f) or "").strip() if area_f else ""
            out.append((ms(r[time_f]), group(str(r.get(code_f) or "").strip()), tidy(str(r.get(desc_f) or "").strip()),
                        area_fmt(a) if a else None))
        return out
    return fetch


fetch_atlanta = _arcgis_nibrs(
    "https://services3.arcgis.com/Et5Qfajgiyosiw4d/arcgis/rest/services/OpenDataWebsite_Crime_view/FeatureServer/0",
    "OccurredFromDate", "NibrsUcrCode", "Zone", "IncidentNumber", "NIBRS_Offense",
    lambda a: a.title() if a.lower().startswith("zone") else f"Zone {a}")
fetch_baltimore = _arcgis_nibrs(
    "https://services1.arcgis.com/UWYHeuuJISiGmgXx/arcgis/rest/services/NIBRS_GroupA_Crime_Data/FeatureServer/0",
    "CrimeDateTime", "CrimeCode", "New_District", "CCNumber", "Description", lambda a: f"{a.title()} district")
fetch_minneapolis = _arcgis_nibrs(
    "https://services.arcgis.com/afSMGVsC7QlRK1kZ/arcgis/rest/services/Crime_Data/FeatureServer/0",
    "Occurred_Date", "NIBRS_Code", "Precinct", "Case_Number", "Offense", lambda a: f"Precinct {a}")
fetch_nashville = _arcgis_nibrs(
    "https://services2.arcgis.com/HdTo6HJqh92wn4D8/arcgis/rest/services/"
    "Metro_Nashville_Police_Department_Incidents_view/FeatureServer/0",
    "Incident_Occurred", "Offense_NIBRS", "Zone", "Incident_Number", "Offense_Description", lambda a: f"Zone {a}")
DET_MAP = {"HOMICIDE": "Murder", "SEXUAL ASSAULT": "Rape and sexual assault", "ROBBERY": "Robbery",
           "AGGRAVATED ASSAULT": "Aggravated assault", "BURGLARY": "Burglary", "LARCENY": "Theft",
           "STOLEN VEHICLE": "Vehicle theft"}
fetch_detroit = _arcgis_nibrs(
    "https://services2.arcgis.com/qvkbeam7Wirps6zC/arcgis/rest/services/RMS_Crime_Incidents/FeatureServer/0",
    "incident_occurred_at", "offense_category", "police_precinct", "crime_id", "offense_description",
    lambda a: f"Precinct {a.lstrip('0')}", group=lambda c: DET_MAP.get(c.upper(), OTHER))

CITIES = [
    ("seattle-wa", "Seattle, WA", fetch_seattle, "Seattle Police Department, SPD Crime Data",
     "https://data.seattle.gov/d/tazs-3rd5"),
    ("san-francisco-ca", "San Francisco, CA", fetch_sf, "San Francisco Police Department, Police Incident Reports",
     "https://data.sf.gov/d/wg3w-h783"),
    ("philadelphia-pa", "Philadelphia, PA", fetch_philadelphia, "Philadelphia Police Department, Crime Incidents",
     "https://opendataphilly.org/datasets/crime-incidents/"),
    ("dallas-tx", "Dallas, TX", fetch_dallas, "Dallas Police Department, Police Incidents",
     "https://www.dallasopendata.com/d/qv6i-rri7"),
    ("austin-tx", "Austin, TX", fetch_austin, "Austin Police Department, Crime Reports",
     "https://data.austintexas.gov/d/fdj4-gpfu"),
    ("chicago-il", "Chicago, IL", fetch_chicago, "Chicago Police Department, Crimes - 2001 to Present",
     "https://data.cityofchicago.org/d/ijzp-q8t2"),
    ("denver-co", "Denver, CO", fetch_denver, "Denver Police Department, Crime",
     "https://opendata-geospatialdenver.hub.arcgis.com/datasets/geospatialDenver::crime"),
    ("los-angeles-ca", "Los Angeles, CA", fetch_los_angeles, "Los Angeles Police Department, NIBRS Offenses",
     "https://data.lacity.org/d/k7nn-b2ep"),
    ("kansas-city-mo", "Kansas City, MO", fetch_kansas_city, "Kansas City Police Department, KCPD Crime Data",
     "https://data.kcmo.org/d/f7wj-ckmw"),
    ("baton-rouge-la", "Baton Rouge, LA", fetch_baton_rouge, "Baton Rouge Police Department, Crime Incidents",
     "https://data.brla.gov/d/pbin-pcm7"),
    ("montgomery-county-md", "Montgomery County, MD", fetch_montgomery_md, "Montgomery County Police, Crime",
     "https://data.montgomerycountymd.gov/d/icn6-v9z3"),
    ("colorado-springs-co", "Colorado Springs, CO", fetch_colorado_springs, "Colorado Springs Police, Crime Level Data",
     "https://policedata.coloradosprings.gov/d/bc88-hemr"),
    ("cincinnati-oh", "Cincinnati, OH", fetch_cincinnati, "Cincinnati Police Department, Reported Crime",
     "https://data.cincinnati-oh.gov/d/t9kw-3jfx"),
    ("atlanta-ga", "Atlanta, GA", fetch_atlanta, "Atlanta Police Department, Crime Data",
     "https://opendata.atlantapd.org/"),
    ("baltimore-md", "Baltimore, MD", fetch_baltimore, "Baltimore Police Department, NIBRS Group A Crime Data",
     "https://data.baltimorecity.gov/"),
    ("minneapolis-mn", "Minneapolis, MN", fetch_minneapolis, "Minneapolis Police Department, Crime Data",
     "https://opendata.minneapolismn.gov/"),
    ("detroit-mi", "Detroit, MI", fetch_detroit, "Detroit Police Department, RMS Crime Incidents",
     "https://data.detroitmi.gov/"),
]


def complete_through(daily, today):
    """Recent days fill in as late reports are filed. Use the last day whose serious-crime count reaches
    80% of a settled baseline (the median of the days 8 to 28 before the latest day)."""
    days = sorted(d for d in daily if d < today)
    if not days:
        return None
    serious = lambda d: sum(daily.get(d, {}).get(g, 0) for g in GROUPS)
    last = days[-1]
    base = [serious(last - dt.timedelta(days=k)) for k in range(8, 29)]
    med = statistics.median(base) if base else 0
    for d in reversed(days):
        if not med or serious(d) >= 0.8 * med:
            return d
    return last


def summarize(recs, today):
    if not recs:
        return None
    daily = {}
    for when, g, text, area in recs:
        daily.setdefault(when.date(), {k: 0 for k in GROUPS + [OTHER]})[g] += 1
    day = complete_through(daily, today)
    if not day:
        return None
    week = {day - dt.timedelta(days=i) for i in range(7)}
    prev = {day - dt.timedelta(days=i) for i in range(7, 14)}

    def serious(days):
        return sum(daily.get(d, {}).get(g, 0) for d in days for g in GROUPS)

    groups = {g: sum(daily.get(d, {}).get(g, 0) for d in week) for g in GROUPS}
    groups_prev = {g: sum(daily.get(d, {}).get(g, 0) for d in prev) for g in GROUPS}
    area = {}
    for when, g, text, a in recs:
        if when.date() in week and g != OTHER and a:
            area[a] = area.get(a, 0) + 1
    this_week, last_week = serious(week), serious(prev)
    shown = sorted((r for r in recs if r[1] != OTHER and r[0].date() <= day), key=lambda r: r[0], reverse=True)[:6]
    trend_days = [day - dt.timedelta(days=i) for i in range(27, -1, -1)]
    return {
        "data_through": day.isoformat(),
        "week": {"start": min(week).isoformat(), "end": day.isoformat(), "serious": this_week,
                 "violent": sum(groups[g] for g in VIOLENT), "property": this_week - sum(groups[g] for g in VIOLENT),
                 "other": sum(daily.get(d, {}).get(OTHER, 0) for d in week)},
        "previous_week": {"start": min(prev).isoformat(), "end": max(prev).isoformat(), "serious": last_week},
        "change_pct": round(100.0 * (this_week - last_week) / last_week, 1) if last_week else None,
        "groups": groups,
        "groups_previous": groups_prev,
        "trend": {"start": trend_days[0].isoformat(), "serious": [serious([d]) for d in trend_days]},
        "top_areas": [{"area": a, "crimes": n} for a, n in sorted(area.items(), key=lambda x: -x[1])[:5]],
        "latest": [{"date": r[0].strftime("%Y-%m-%d"), "offense": r[2] or r[1], "group": r[1], "area": r[3]}
                   for r in shown],
        "daily": {d.isoformat(): v for d, v in sorted(daily.items()) if d <= day},
    }


def main():
    os.makedirs(DATA, exist_ok=True)
    out_path = os.path.join(DATA, "crimes.json")
    previous = {}
    if os.path.exists(out_path):
        with open(out_path) as f:
            previous = json.load(f).get("cities", {})
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    end = dt.datetime(now.year, now.month, now.day) + dt.timedelta(days=1)
    start = end - dt.timedelta(days=DAYS)
    only = set(sys.argv[1:])
    result, failures = {}, []
    for key, name, fetch, src, url in CITIES:
        if only and key not in only:
            continue
        print(f"{name}: fetching reported crimes")
        try:
            s = summarize(fetch(start, end), now.date())
            if not s:
                raise RuntimeError("no crimes returned")
            s["not_published"] = NOT_PUBLISHED.get(key, [])
            s.update({"name": name, "source": src, "source_url": url,
                      "collected": now.strftime("%Y-%m-%dT%H:%MZ")})
            update_history(os.path.join(DATA, "crimes-daily.csv"), key, s["daily"])
            result[key] = s
            print(f"  through {s['data_through']}; week serious {s['week']['serious']} "
                  f"(violent {s['week']['violent']}, other {s['week']['other']}; {s['change_pct']}%); {s['groups']}; "
                  f"areas {s['top_areas'][:3]}")
        except Exception as e:  # noqa: BLE001
            failures.append(name)
            print(f"  FAILED: {e}", file=sys.stderr)
            if key in previous:
                result[key] = previous[key]
                result[key]["stale"] = True
    keys = {c[0] for c in CITIES}
    for k, v in previous.items():
        if k in keys:
            result.setdefault(k, v)
    for v in result.values():
        v.pop("daily", None)
    with open(out_path, "w") as f:
        json.dump({"updated": now.strftime("%Y-%m-%dT%H:%MZ"), "groups": GROUPS, "violent": VIOLENT,
                   "cities": result}, f, indent=1)
    print(f"Wrote {out_path} ({len(result)} cities)")
    if failures and len(failures) == len(CITIES):
        sys.exit(1)


if __name__ == "__main__":
    main()
