"""Crimetracker Live - daily arrests collector.

  Seattle  - SPD Arrest Data (cos-data.seattle.gov 9bjs-7a7w): one row per charge;
             grouped by arrest number. Booked / released / diverted.
  Dallas   - Police Arrests (sdr7-6v3j) joined to Police Arrest Charges (9u3q-af6p)
             for the main charge and felony/misdemeanor. These files contain names and
             home addresses; we read only dates, charges, districts and outcomes.
  Chicago  - Arrests (dpt3-jri9): main charge and felony/misdemeanor; no location.

Only counts, charge groups and areas are published. No names, addresses or ages.
Race is kept for the members' area and is not shown on the public page.

Writes data/arrests.json and data/arrests-daily.csv (daily counts by charge group).
"""

import datetime as dt
import json
import os
import sys

from collect_911 import DATA, parse_iso, place, socrata, tidy, update_history

DAYS = 45
GROUPS = ["Violence", "Property", "Drugs", "Weapons", "Drunk or drugged driving", "Warrant",
          "Public order", "Traffic", "Other"]
RULES = [
    ("Warrant", ("WARRANT", "FUGITIVE FROM", "DETAINER")),
    ("Drunk or drugged driving", ("DRIVING UNDER", "DUI", "DWI", "DRIVING WHILE INTOX", "UNDER THE INFLUENCE")),
    ("Drugs", ("DRUG", "NARCOTIC", "PCS", "CONTROLLED SUB", "CONT SUB", "CANNABIS", "MARIJUANA", "POSS CS",
               "METH", "COCAINE", "HEROIN", "FENTANYL", "PARAPHERNALIA")),
    ("Violence", ("ASSAULT", "ASLT", "BATTERY", "BTRY", "ROBBERY", "HOMICIDE", "MURDER", "KIDNAP", "INTIMIDATION",
                  "RAPE", "SEX ", "SEXUAL", "DOMESTIC", "THREAT", "MANSLAUGHTER", "STRANGUL", "HARASS",
                  "INJURY", "AGG ASSAULT", "AGG BATTERY")),
    ("Weapons", ("WEAPON", "FIREARM", "GUN", "UUW", "AMMUNITION")),
    ("Property", ("THEFT", "BURGLARY", "BURG", "SHOPLIFT", "LARCENY", "STOLEN", "DAMAGE", "VANDAL", "ARSON",
                  "FRAUD", "FORGERY", "MOTOR VEHICLE", "EMBEZZ", "SWINDLE", "COUNTERFEIT", "MISCHIEF",
                  "RETAIL", "TAMPER", "PROPERTY", "IDENTITY", "UUMV", "UNAUTH USE")),
    ("Public order", ("TRESPASS", "DISORDERLY", "INTOX", "RESIST", "OBSTRUCT", "PROSTITUT", "LOITER",
                      "NOISE", "FAIL TO ID", "INTERFER", "ESCAPE", "ORDER", "SOLICIT", "EVADING ARREST",
                      "LIQUOR")),
    ("Traffic", ("LICENSE", "DRIVING", "TRAFFIC", "EVADING", "RECKLESS", "IVC")),
]


def group(text):
    t = " " + (text or "").upper() + " "
    for name, keys in RULES:
        if any(k in t for k in keys):
            return name
    return "Other"


# Arrest records: (local datetime, charge text, group, severity, outcome, area, race)

SEA_OUT = {
    "New Offense With Arrest-Booked": "Booked into jail", "Warrant / Detainer-Booked": "Booked into jail",
    "Follow Up Arrest-Booked": "Booked into jail", "Order Violation-Booked": "Booked into jail",
    "Arrest - Declined at Jail": "Jail would not accept", "CBO-not booked": "Released, not booked",
    "Identify and Release-Not Booked": "Released, not booked", "LEAD Diversion": "Diverted to services",
}
SEA_RANK = ["Booked into jail", "Jail would not accept", "Diverted to services", "Released, not booked"]


def fetch_seattle(start, end):
    rows = socrata("cos-data.seattle.gov", "9bjs-7a7w", "arrest_occurred_date_time", "arrest_type", "precinct",
                   None, start, end, extra_fields=("arrest_number", "nibrs_description", "offense_type",
                                                   "subject_race"))
    by = {}
    for r in rows:
        out = SEA_OUT.get(r.get("arrest_type"))
        if not out:
            continue  # citations and records-only entries are not arrests
        a = by.setdefault(r.get("arrest_number") or id(r), {"rows": [], "out": out})
        a["rows"].append(r)
        if SEA_RANK.index(out) < SEA_RANK.index(a["out"]):
            a["out"] = out
    res = []
    for a in by.values():
        r0 = a["rows"][0]
        charges = []
        for r in a["rows"]:
            d = r.get("nibrs_description") or ""
            if not d or "Not Reportable" in d:
                d = (r.get("offense_type") or "").split("|")[-1].strip()
            charges.append(d)
        groups = [group(c) for c in charges]
        # Main charge: the first that isn't a warrant if any, else the first.
        i = next((k for k, g in enumerate(groups) if g != "Warrant"), 0)
        prec = (r0.get("precinct") or "").strip().capitalize()
        area = f"{prec} precinct" if prec and prec not in ("-", "OOJ", "Unknown") else None
        race = r0.get("subject_race")
        res.append((parse_iso(r0["arrest_occurred_date_time"]), tidy(charges[i]) or "Arrest", groups[i], None,
                    a["out"], area, None if race in (None, "-", "Unknown") else race))
    return res


def fetch_dallas(start, end):
    rows = socrata("www.dallasopendata.com", "sdr7-6v3j", "ararrestdate", "araction", "arldistrict", None,
                   start, end, extra_fields=("arrestnumber", "ararresttime", "race", "ethnic"))
    charges = socrata("www.dallasopendata.com", "9u3q-af6p", "arbkdate", "chargedesc", None, None,
                      start - dt.timedelta(days=2), end + dt.timedelta(days=2),
                      extra_fields=("arrestnumber", "archgnumid", "severity", "nibrs_crime_category"))
    first = {}
    for c in sorted(charges, key=lambda c: c.get("archgnumid") or ""):
        first.setdefault(c.get("arrestnumber"), c)
    res, seen = [], set()
    for r in rows:
        n = r.get("arrestnumber")
        if n in seen:
            continue
        seen.add(n)
        day = parse_iso(r["ararrestdate"])
        try:
            hh, mm = (r.get("ararresttime") or "0:0").split(":")[:2]
            when = day.replace(hour=int(hh), minute=int(mm))
        except ValueError:
            when = day
        c = first.get(n, {})
        text = c.get("chargedesc") or ""
        g = group(text + " " + (c.get("nibrs_crime_category") or "")) if text else "Other"
        sev = {"F": "Felony", "M": "Misdemeanor"}.get((c.get("severity") or "")[:1])
        act = r.get("araction") or ""
        out = ("Booked into county jail" if "Sterrett" in act else "City detention (minor offenses)" if "CDC" in act
               else "Released to appear in court" if "Released" in act else "Not recorded")
        d = (r.get("arldistrict") or "").strip()
        area = f"Council district {d}" if d.isdigit() and 1 <= int(d) <= 14 else None
        race = r.get("race")
        if race and r.get("ethnic", "").startswith("Hispanic"):
            race = "Hispanic or Latino"
        res.append((when, tidy(text) or "Arrest", g, sev, out, area, race))
    return res


def fetch_chicago(start, end):
    rows = socrata("data.cityofchicago.org", "dpt3-jri9", "arrest_date", "charge_1_description", None, None,
                   start, end, extra_fields=("cb_no", "charge_1_type", "race"))
    res, seen = [], set()
    for r in rows:
        if r.get("cb_no") in seen:
            continue
        seen.add(r.get("cb_no"))
        text = r.get("charge_1_description") or ""
        sev = {"F": "Felony", "M": "Misdemeanor"}.get(r.get("charge_1_type"))
        res.append((parse_iso(r["arrest_date"]), tidy(text) or "Arrest", group(text), sev, None, None,
                    tidy(r.get("race")) or None))
    return res


def _by_case(rows, key, time_f, text_f):
    """One record per case: earliest time, first charge that isn't a warrant."""
    by = {}
    for r in rows:
        k = (r.get(key) or id(r), (r.get(time_f) or "")[:10])
        by.setdefault(k, []).append(r)
    return by.values()


def _main_charge(texts):
    groups = [group(t) for t in texts]
    i = next((k for k, g in enumerate(groups) if g != "Warrant"), 0)
    return tidy(texts[i]) or "Arrest", groups[i]


def fetch_austin(start, end):
    rows = socrata("datahub.austintexas.gov", "9tem-ywan", "occurred_date", "arrest_charges", "arrest_sector", None,
                   start, end, extra_fields=("arrest_type_description", "subject_race_ethnicity"))
    res = []
    for r in rows:
        texts = [t.strip() for t in (r.get("arrest_charges") or "").split(";") if t.strip()] or [""]
        text, g = _main_charge(texts)
        t = (r.get("arrest_type_description") or "").upper()
        out = "Cited and released" if "CITE" in t else "Booked into jail" if t else None
        sec = (r.get("arrest_sector") or "").strip()
        res.append((parse_iso(r["occurred_date"]), text, g, None, out,
                    f"Sector {sec}" if sec and len(sec) <= 3 else None, tidy(r.get("subject_race_ethnicity")) or None))
    return res


def fetch_montgomery(start, end):
    # The file also holds names and addresses; we ask only for the date and the offense.
    rows = socrata("data.montgomerycountymd.gov", "xhwt-7h2h", "arrest_date", "offense", None, None, start, end)
    return [(parse_iso(r["arrest_date"]), tidy(r.get("offense")) or "Arrest", group(r.get("offense")), None, None,
             None, None) for r in rows]


def fetch_providence(start, end):
    rows = socrata("data.providenceri.gov", "vank-fyx9", "arrest_date", "statute_desc", None, None, start, end,
                   extra_fields=("case_number", "statute_type", "race"))
    res = []
    for rs in _by_case(rows, "case_number", "arrest_date", "statute_desc"):
        text, g = _main_charge([r.get("statute_desc") or "" for r in rs])
        types = " ".join((r.get("statute_type") or "") for r in rs).upper()
        sev = "Felony" if "FELONY" in types else "Misdemeanor" if "MISDEMEANOR" in types else None
        res.append((min(parse_iso(r["arrest_date"]) for r in rs), text, g, sev, None, None,
                    tidy(rs[0].get("race")) or None))
    return res


def fetch_gainesville(start, end):
    # Ask only for case number, date and charge (the file also has names and ages).
    rows = socrata("data.cityofgainesville.org", "aum6-79zv", "arrest_date", "chrgdesc", None, None, start, end,
                   extra_fields=("case_number", "race"))
    res = []
    for rs in _by_case(rows, "case_number", "arrest_date", "chrgdesc"):
        text, g = _main_charge([r.get("chrgdesc") or "" for r in rs])
        res.append((parse_iso(rs[0]["arrest_date"]), text, g, None, None, None, tidy(rs[0].get("race")) or None))
    return res


def fetch_richmond_ca(start, end):
    rows = socrata("www.transparentrichmond.org", "spqp-2m4t", "eventstartutc", "offense_description", None, None,
                   start, end, extra_fields=("reportnumber",))
    res = []
    for rs in _by_case(rows, "reportnumber", "eventstartutc", "offense_description"):
        text, g = _main_charge([r.get("offense_description") or "" for r in rs])
        when = parse_iso(rs[0]["eventstartutc"]) - dt.timedelta(hours=8)  # UTC to Pacific time
        res.append((when, text, g, None, None, None, None))
    return res


CITIES = [
    ("seattle-wa", "Seattle, WA", fetch_seattle, "Seattle Police Department, SPD Arrest Data",
     "https://cos-data.seattle.gov/d/9bjs-7a7w"),
    ("dallas-tx", "Dallas, TX", fetch_dallas, "Dallas Police Department, Police Arrests and Arrest Charges",
     "https://www.dallasopendata.com/d/sdr7-6v3j"),
    ("chicago-il", "Chicago, IL", fetch_chicago, "Chicago Police Department, Arrests",
     "https://data.cityofchicago.org/d/dpt3-jri9"),
    ("austin-tx", "Austin, TX", fetch_austin, "Austin Police Department, APD Arrests",
     "https://datahub.austintexas.gov/d/9tem-ywan"),
    ("montgomery-county-md", "Montgomery County, MD", fetch_montgomery, "Montgomery County Police, Daily Arrests",
     "https://data.montgomerycountymd.gov/d/xhwt-7h2h"),
    ("providence-ri", "Providence, RI", fetch_providence,
     "Providence Police Department, Arrests and Citations (past 180 days)",
     "https://data.providenceri.gov/d/vank-fyx9"),
    ("gainesville-fl", "Gainesville, FL", fetch_gainesville, "Gainesville Police Department, Arrests",
     "https://data.cityofgainesville.org/d/aum6-79zv"),
    ("richmond-ca", "Richmond, CA", fetch_richmond_ca, "Richmond Police Department, Arrest Reports",
     "https://www.transparentrichmond.org/d/spqp-2m4t"),
]


def summarize(recs):
    if not recs:
        return None
    latest = max(r[0] for r in recs)
    day = latest.date() if latest.hour >= 23 else latest.date() - dt.timedelta(days=1)
    week = {day - dt.timedelta(days=i) for i in range(7)}
    prev = {day - dt.timedelta(days=i) for i in range(7, 14)}
    daily, groups, sev, outs, area, race = {}, {g: 0 for g in GROUPS}, {}, {}, {}, {}
    for when, text, g, s, o, a, rc in recs:
        d = when.date()
        if d > day:
            continue
        daily.setdefault(d, {k: 0 for k in GROUPS})[g] += 1
        if d not in week:
            continue
        groups[g] += 1
        sev[s or "Not recorded"] = sev.get(s or "Not recorded", 0) + 1
        if o:
            outs[o] = outs.get(o, 0) + 1
        if a:
            area[a] = area.get(a, 0) + 1
        race[rc or "Not recorded"] = race.get(rc or "Not recorded", 0) + 1

    def total(days):
        return sum(sum(daily.get(d, {}).values()) for d in days)

    this_week, last_week = total(week), total(prev)
    shown = sorted((r for r in recs if r[0].date() <= day), key=lambda r: r[0], reverse=True)[:5]
    has_sev = sev.get("Not recorded", 0) < this_week
    return {
        "data_through": day.isoformat(),
        "latest_day": {"date": day.isoformat(), "arrests": total([day])},
        "week": {"start": min(week).isoformat(), "end": day.isoformat(), "arrests": this_week},
        "previous_week": {"start": min(prev).isoformat(), "end": max(prev).isoformat(), "arrests": last_week},
        "change_pct": round(100.0 * (this_week - last_week) / last_week, 1) if last_week else None,
        "charges": groups,
        "severity": {k: sev.get(k, 0) for k in ("Felony", "Misdemeanor", "Not recorded")} if has_sev else None,
        "outcomes": dict(sorted(outs.items(), key=lambda x: -x[1])) or None,
        "top_areas": [{"area": a, "arrests": n} for a, n in sorted(area.items(), key=lambda x: -x[1])[:5]],
        "latest_arrests": [{"time": r[0].strftime("%Y-%m-%dT%H:%M"), "charge": r[1], "group": r[2],
                            "area": r[5], "outcome": r[4]} for r in shown],
        "race_members_only": dict(sorted(race.items(), key=lambda x: -x[1])),
        "daily": {d.isoformat(): v for d, v in sorted(daily.items())},
    }


def main():
    os.makedirs(DATA, exist_ok=True)
    out_path = os.path.join(DATA, "arrests.json")
    previous = {}
    if os.path.exists(out_path):
        with open(out_path) as f:
            previous = json.load(f).get("cities", {})
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    end = dt.datetime(now.year, now.month, now.day) + dt.timedelta(days=1)
    start = end - dt.timedelta(days=DAYS)
    result, failures = {}, []
    for key, name, fetch, src, url in CITIES:
        print(f"{name}: fetching arrests")
        try:
            s = summarize(fetch(start, end))
            if not s:
                raise RuntimeError("no arrests returned")
            s.update({"name": name, "source": src, "source_url": url,
                      "collected": now.strftime("%Y-%m-%dT%H:%MZ")})
            update_history(os.path.join(DATA, "arrests-daily.csv"), key, s["daily"])
            result[key] = s
            print(f"  data through {s['data_through']}; week {s['week']['arrests']} ({s['change_pct']}%); "
                  f"charges {s['charges']}; severity {s['severity']}; outcomes {s['outcomes']}")
        except Exception as e:  # noqa: BLE001
            failures.append(name)
            print(f"  FAILED: {e}", file=sys.stderr)
            if key in previous:
                result[key] = previous[key]
                result[key]["stale"] = True
    for v in result.values():
        v.pop("daily", None)
    with open(out_path, "w") as f:
        json.dump({"updated": now.strftime("%Y-%m-%dT%H:%MZ"), "charge_groups": GROUPS, "cities": result},
                  f, indent=1)
    print(f"Wrote {out_path} ({len(result)} cities)")
    if failures and len(failures) == len(CITIES):
        sys.exit(1)


if __name__ == "__main__":
    main()
