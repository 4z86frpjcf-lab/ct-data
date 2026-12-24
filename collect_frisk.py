"""Crimetracker Live - daily stop-and-frisk collector.

Counts people stopped by police on suspicion (Terry stops / investigative
stops), whether they were frisked, what was found and what happened next.

  Seattle      - Terry Stops (one row per person stopped; frisk, arrest, weapon)
  Minneapolis  - Police Stop Data, suspicious person / vehicle stops (search, outcome)
  Philadelphia - Car and Pedestrian Stops, pedestrian stops (frisk, search, contraband,
                 arrest, ticket); published about two weeks behind.

Race is collected for the members' area but is not shown on the public page.

Writes:
  data/frisk.json       - summary read by the Stop and Frisk page
  data/frisk-daily.csv  - running daily counts by city and outcome (history)
"""

import datetime as dt
import json
import os
import sys
import urllib.parse

from collect_911 import DATA, get_json, parse_iso, place, socrata, tidy, update_history
from collect_stops import arcgis, local

DAYS = 45  # wide window, because Philadelphia publishes about two weeks behind
OUTCOMES = ["Arrest", "Citation", "Report written", "No arrest", "Not recorded"]


# Stop records: (local datetime, reason, area, outcome, frisked (True/False/None),
#                found (True/False/None), race)

def fetch_seattle(start, end):
    rows = socrata("data.seattle.gov", "28ny-9ts8", "reported_date", "final_call_type", "precinct", None,
                   start, end, extra_fields=("terry_stop_id", "stop_resolution", "frisk_flag", "arrest_flag",
                                             "weapon_type", "subject_perceived_race"))
    rows = list({r.get("terry_stop_id") or id(r): r for r in rows}.values())
    out = []
    for r in rows:
        res = (r.get("stop_resolution") or "").strip()
        if r.get("arrest_flag") == "Y" or res == "Arrest":
            cat = "Arrest"
        elif res == "Field Contact":
            cat = "No arrest"
        elif "Citation" in res:
            cat = "Citation"
        elif "Report" in res or "Referred" in res:
            cat = "Report written"
        else:
            cat = "Not recorded"
        frisk = {"Y": True, "N": False}.get(r.get("frisk_flag"))
        weapon = (r.get("weapon_type") or "-").strip()
        found = None if frisk is None else weapon not in ("-", "None/Not Applicable", "")
        prec = (r.get("precinct") or "-").strip()
        area = f"{prec} precinct" if prec not in ("-", "OOJ", "", "Unknown") else None
        reason = tidy((r.get("final_call_type") or "").lstrip("-").strip()) or "Terry stop"
        race = r.get("subject_perceived_race")
        out.append((parse_iso(r["reported_date"]), reason, area, cat, frisk, found,
                    None if race in (None, "-", "Unknown") else race))
    return out


MPLS_PROBLEMS = {"Suspicious Person (P)": "Suspicious person", "Suspicious Vehicle (P)": "Suspicious vehicle"}
# Outcomes where officers found nobody to stop; these are not stops of a person.
MPLS_NO_CONTACT = {"GOA", "UTL", "CNL", "UNF", "FAL", "AQT", "NOS", "INS", "SEC", "RFD"}
MPLS_OUT = {"BKG": "Arrest", "TAG": "Citation", "RPT": "Report written", "ADV": "No arrest", "AOK": "No arrest",
            "RPR": "No arrest", "AST": "No arrest", "INF": "No arrest", "SNT": "No arrest", "TOW": "No arrest",
            "TRN": "No arrest", "SCK": "No arrest"}


def fetch_minneapolis(start, end):
    base = ("https://services.arcgis.com/afSMGVsC7QlRK1kZ/arcgis/rest/services/"
            "Police_Stop_Data/FeatureServer/0/query")
    where = ("problem IN ('Suspicious Person (P)','Suspicious Vehicle (P)') AND personSearch IN ('YES','NO') "
             f"AND responseDate >= TIMESTAMP '{start:%Y-%m-%d %H:%M:%S}' "
             f"AND responseDate < TIMESTAMP '{end:%Y-%m-%d %H:%M:%S}'")
    out = []
    for a in arcgis(base, where, "responseDate,problem,callDisposition,citationIssued,personSearch,"
                                 "vehicleSearch,race,neighborhood"):
        code = (a.get("callDisposition") or "")[:3].upper()
        if not a.get("responseDate") or code in MPLS_NO_CONTACT:
            continue
        if (a.get("race") or "").upper() in ("NO CONTACT", "UNOCCUPIED VEHICLE"):
            continue  # nobody was actually stopped
        cat = "Citation" if a.get("citationIssued") == "YES" else MPLS_OUT.get(code, "Not recorded")
        if code == "BKG":
            cat = "Arrest"
        race = a.get("race")
        out.append((local(a["responseDate"]), MPLS_PROBLEMS.get(a.get("problem"), "Suspicious person"),
                    place(a.get("neighborhood")), cat, a.get("personSearch") == "YES", None,
                    None if race in (None, "", "Unknown") else race))
    return out


def fetch_philadelphia(start, end):
    sql = ("SELECT datetimeoccur, districtoccur, individual_frisked, individual_searched, individual_arrested, "
           "individual_contraband, ticket_issued, race FROM car_ped_stops WHERE stoptype = 'pedestrian' "
           f"AND datetimeoccur >= '{start:%Y-%m-%d}' AND datetimeoccur < '{end:%Y-%m-%d}'")
    res = get_json("https://phl.carto.com/api/v2/sql?" + urllib.parse.urlencode({"q": sql}))
    if "rows" not in res:
        raise RuntimeError(res)
    out = []
    for r in res["rows"]:
        if not r.get("datetimeoccur"):
            continue
        # Times are local wall-clock time, labelled as UTC.
        when = dt.datetime.strptime(r["datetimeoccur"][:16], "%Y-%m-%dT%H:%M")
        if r.get("individual_arrested"):
            cat = "Arrest"
        elif r.get("ticket_issued"):
            cat = "Citation"
        else:
            cat = "No arrest"
        frisk = r.get("individual_frisked")
        frisk = None if frisk is None else bool(frisk)
        found = None
        if r.get("individual_frisked") or r.get("individual_searched"):
            found = bool(r.get("individual_contraband"))
        d = (r.get("districtoccur") or "").strip().lstrip("0")
        out.append((when, "Pedestrian stop", f"District {d}" if d else None, cat, frisk, found, r.get("race")))
    return out


CITIES = [
    ("seattle-wa", "Seattle, WA", fetch_seattle, "Seattle Police Department, Terry Stops",
     "https://data.seattle.gov/d/28ny-9ts8", "frisked", ("a weapon was found", "people stopped")),
    ("minneapolis-mn", "Minneapolis, MN", fetch_minneapolis,
     "Minneapolis Police Department, Police Stop Data (suspicious person and vehicle stops)",
     "https://opendata.minneapolismn.gov/datasets/police-stop-data", "searched", None),
    ("philadelphia-pa", "Philadelphia, PA", fetch_philadelphia,
     "Philadelphia Police Department, Car and Pedestrian Stops (pedestrian stops)",
     "https://opendataphilly.org/datasets/vehicle-pedestrian-investigations/", "frisked",
     ("contraband or a weapon was found", "people frisked or searched")),
]


def summarize(stops, frisk_word, found_words=None):
    if not stops:
        return None
    latest = max(s[0] for s in stops)
    day = latest.date() if latest.hour >= 23 else latest.date() - dt.timedelta(days=1)
    week = {day - dt.timedelta(days=i) for i in range(7)}
    prev = {day - dt.timedelta(days=i) for i in range(7, 14)}

    daily, by_out, by_race, area = {}, {k: 0 for k in OUTCOMES}, {}, {}
    frisked = frisk_rec = found = found_rec = 0
    for when, reason, where, cat, fr, fd, race in stops:
        d = when.date()
        if d > day:
            continue
        daily.setdefault(d, {k: 0 for k in OUTCOMES})[cat] += 1
        if d not in week:
            continue
        by_out[cat] += 1
        if where:
            area[where] = area.get(where, 0) + 1
        by_race[race or "Not recorded"] = by_race.get(race or "Not recorded", 0) + 1
        if fr is not None:
            frisk_rec += 1
            frisked += fr
        if fd is not None:
            found_rec += 1
            found += fd

    def total(days):
        return sum(sum(daily.get(d, {}).values()) for d in days)

    this_week, last_week = total(week), total(prev)
    shown = sorted((s for s in stops if s[0].date() <= day), key=lambda s: s[0], reverse=True)[:5]
    out = {
        "data_through": day.isoformat(),
        "latest_day": {"date": day.isoformat(), "stops": total([day])},
        "week": {"start": min(week).isoformat(), "end": day.isoformat(), "stops": this_week},
        "previous_week": {"start": min(prev).isoformat(), "end": max(prev).isoformat(), "stops": last_week},
        "change_pct": round(100.0 * (this_week - last_week) / last_week, 1) if last_week else None,
        "outcomes": by_out if by_out["Not recorded"] < this_week else None,
        "frisk": {"word": frisk_word, "yes": frisked, "recorded": frisk_rec} if frisk_rec else None,
        "found": ({"yes": found, "recorded": found_rec, "what": found_words[0], "of": found_words[1]}
                  if found_rec and found_words else None),
        "top_areas": [{"area": a, "stops": n} for a, n in sorted(area.items(), key=lambda x: -x[1])[:5]],
        "latest_stops": [{"time": s[0].strftime("%Y-%m-%dT%H:%M"), "reason": s[1], "area": s[2],
                          "outcome": s[3], "frisked": s[4]} for s in shown],
        # Collected for the members' area; the public page does not show it.
        "race_members_only": dict(sorted(by_race.items(), key=lambda x: -x[1])),
        "daily": {d.isoformat(): v for d, v in sorted(daily.items())},
    }
    return out


def main():
    os.makedirs(DATA, exist_ok=True)
    out_path = os.path.join(DATA, "frisk.json")
    previous = {}
    if os.path.exists(out_path):
        with open(out_path) as f:
            previous = json.load(f).get("cities", {})

    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    end = dt.datetime(now.year, now.month, now.day) + dt.timedelta(days=1)
    start = end - dt.timedelta(days=DAYS)

    result, failures = {}, []
    for key, name, fetch, src, url, word, found_words in CITIES:
        print(f"{name}: fetching stops")
        try:
            s = summarize(fetch(start, end), word, found_words)
            if not s:
                raise RuntimeError("no stops returned")
            s.update({"name": name, "source": src, "source_url": url,
                      "collected": now.strftime("%Y-%m-%dT%H:%MZ")})
            update_history(os.path.join(DATA, "frisk-daily.csv"), key, s["daily"])
            result[key] = s
            print(f"  data through {s['data_through']}; week {s['week']['stops']} ({s['change_pct']}%); "
                  f"frisk {s['frisk']}; found {s['found']}")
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
