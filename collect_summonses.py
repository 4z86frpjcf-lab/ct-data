"""Crimetracker Live - daily summons collector.

  New York - OATH Hearings Division Case Status (data.cityofnewyork.us jz4z-kudi), tickets issued by
             the POLICE DEPARTMENT: civil "quality of life" summonses (open container, public urination,
             cycling on the sidewalk ...). Tickets reach this file over about two weeks, so the
             collector stops at the last day that looks fully reported. The file holds names and
             addresses; we read only date, offense, borough and fine.
  Seattle  - SPD Arrest Data (cos-data.seattle.gov 9bjs-7a7w), rows of type "Summons or Citation":
             people cited to appear in court instead of being arrested.

Writes data/summonses.json and data/summonses-daily.csv.
"""

import datetime as dt
import json
import os
import re
import statistics
import sys

from collect_911 import DATA, parse_iso, socrata, tidy, update_history

DAYS = 60


# Records: (local datetime, offense, area, fine or None)

def fetch_new_york(start, end):
    rows = socrata("data.cityofnewyork.us", "jz4z-kudi", "violation_date", "charge_1_code_description",
                   "violation_location_borough", "issuing_agency = 'POLICE DEPARTMENT'", start, end,
                   extra_fields=("ticket_number", "violation_time", "total_violation_amount"))
    out, seen = [], set()
    for r in rows:
        t = r.get("ticket_number")
        if t in seen:
            continue
        seen.add(t)
        when = parse_iso(r["violation_date"])
        try:
            hh, mm = (r.get("violation_time") or "00:00").split(":")[:2]
            when = when.replace(hour=int(hh) % 24, minute=int(mm))
        except ValueError:
            pass
        boro = (r.get("violation_location_borough") or "").strip().title().replace("Staten Is", "Staten Island")
        try:
            fine = float(r.get("total_violation_amount") or "")
        except ValueError:
            fine = None
        off = re.sub(r"\s+(1ST|2ND|3RD)( OFFENSE)?$", "", (r.get("charge_1_code_description") or "").strip())
        out.append((when, tidy(off) or "Not recorded", boro or None, fine))
    return out


def fetch_seattle(start, end):
    rows = socrata("cos-data.seattle.gov", "9bjs-7a7w", "arrest_occurred_date_time", "offense_type", "precinct",
                   "arrest_type like 'Summons%'", start, end, extra_fields=("arrest_number", "nibrs_description"))
    by = {}
    for r in rows:
        by.setdefault(r.get("arrest_number") or id(r), r)
    out = []
    for r in by.values():
        nib = r.get("nibrs_description") or ""
        if nib and "Not Reportable" not in nib and "All Other" not in nib:
            off = nib
        else:
            off = ((r.get("offense_type") or "").split("|")[-1].strip() or "Not recorded").split(" - ")[0].strip()
        prec = (r.get("precinct") or "").strip().capitalize()
        out.append((parse_iso(r["arrest_occurred_date_time"]), tidy(off.upper()).replace("Dui", "DUI"),
                    f"{prec} precinct" if prec and prec not in ("-", "Ooj", "Unknown") else None, None))
    return out


def fetch_colorado_springs(start, end):
    # Criminal tickets (summonses to municipal or county court). The file also holds addresses and
    # ages; we read only date, offense and patrol division.
    rows = socrata("policedata.coloradosprings.gov", "a4wa-a9rs", "ticketdatetime", "description", "patrol_division",
                   "tickettype='Criminal'", start, end, extra_fields=("ticketnumber",))
    by = {}
    for r in rows:
        by.setdefault(r.get("ticketnumber") or id(r), r)
    return [(parse_iso(r["ticketdatetime"]), tidy(r.get("description")) or "Not recorded",
             (tidy(r.get("patrol_division")) + " division") if r.get("patrol_division") else None, None)
            for r in by.values()]


CITIES = [
    ("new-york-ny", "New York, NY", fetch_new_york, True,
     "NYC Office of Administrative Trials and Hearings, Hearings Division Case Status (NYPD summonses)",
     "https://data.cityofnewyork.us/d/jz4z-kudi"),
    ("seattle-wa", "Seattle, WA", fetch_seattle, False,
     "Seattle Police Department, SPD Arrest Data (summons or citation)", "https://cos-data.seattle.gov/d/9bjs-7a7w"),
    ("colorado-springs-co", "Colorado Springs, CO", fetch_colorado_springs, False,
     "Colorado Springs Police Department, Ticket and Citation Data (criminal tickets)",
     "https://policedata.coloradosprings.gov/d/a4wa-a9rs"),
]


def complete_through(daily, latest):
    """Last day whose count is at least 60% of the median of the 28 days before it."""
    d = latest
    while True:
        before = [daily.get(d - dt.timedelta(days=i), 0) for i in range(1, 29)]
        med = statistics.median(before)
        if med == 0 or daily.get(d, 0) >= 0.6 * med or (latest - d).days > 30:
            return d
        d -= dt.timedelta(days=1)


def summarize(recs, slow):
    if not recs:
        return None
    counts = {}
    for r in recs:
        counts[r[0].date()] = counts.get(r[0].date(), 0) + 1
    latest = max(r[0] for r in recs)
    day = latest.date() if latest.hour >= 23 else latest.date() - dt.timedelta(days=1)
    if slow:
        day = complete_through(counts, day)
    week = {day - dt.timedelta(days=i) for i in range(7)}
    prev = {day - dt.timedelta(days=i) for i in range(7, 14)}
    daily, offs, area, fines = {}, {}, {}, []
    for when, off, a, fine in recs:
        d = when.date()
        if d > day:
            continue
        daily.setdefault(d, {"Summonses": 0})["Summonses"] += 1
        if d not in week:
            continue
        offs[off] = offs.get(off, 0) + 1
        if a:
            area[a] = area.get(a, 0) + 1
        if fine:
            fines.append(fine)

    def total(days):
        return sum(daily.get(d, {}).get("Summonses", 0) for d in days)

    this_week, last_week = total(week), total(prev)
    top = sorted(offs.items(), key=lambda x: -x[1])
    offenses = dict(top[:6])
    rest = sum(n for _, n in top[6:])
    if rest:
        offenses["Everything else"] = rest
    shown = sorted((r for r in recs if r[0].date() <= day), key=lambda r: r[0], reverse=True)[:5]
    return {
        "data_through": day.isoformat(),
        "latest_day": {"date": day.isoformat(), "summonses": total([day])},
        "week": {"start": min(week).isoformat(), "end": day.isoformat(), "summonses": this_week},
        "previous_week": {"start": min(prev).isoformat(), "end": max(prev).isoformat(), "summonses": last_week},
        "change_pct": round(100.0 * (this_week - last_week) / last_week, 1) if last_week else None,
        "offenses": offenses,
        "typical_fine": round(statistics.median(fines)) if fines else None,
        "top_areas": [{"area": a, "summonses": n} for a, n in sorted(area.items(), key=lambda x: -x[1])[:5]],
        "latest_summonses": [{"time": r[0].strftime("%Y-%m-%dT%H:%M"), "offense": r[1], "area": r[2]} for r in shown],
        "daily": {d.isoformat(): v for d, v in sorted(daily.items())},
    }


def main():
    os.makedirs(DATA, exist_ok=True)
    out_path = os.path.join(DATA, "summonses.json")
    previous = {}
    if os.path.exists(out_path):
        with open(out_path) as f:
            previous = json.load(f).get("cities", {})
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    end = dt.datetime(now.year, now.month, now.day) + dt.timedelta(days=1)
    start = end - dt.timedelta(days=DAYS)
    result, failures = {}, []
    for key, name, fetch, slow, src, url in CITIES:
        print(f"{name}: fetching summonses")
        try:
            s = summarize(fetch(start, end), slow)
            if not s:
                raise RuntimeError("no summonses returned")
            s.update({"name": name, "source": src, "source_url": url,
                      "collected": now.strftime("%Y-%m-%dT%H:%MZ")})
            update_history(os.path.join(DATA, "summonses-daily.csv"), key, s["daily"])
            result[key] = s
            print(f"  data through {s['data_through']}; week {s['week']['summonses']} ({s['change_pct']}%); "
                  f"top {list(s['offenses'].items())[:4]}; fine {s['typical_fine']}; areas {s['top_areas'][:3]}")
        except Exception as e:  # noqa: BLE001
            failures.append(name)
            print(f"  FAILED: {e}", file=sys.stderr)
            if key in previous:
                result[key] = previous[key]
                result[key]["stale"] = True
    for v in result.values():
        v.pop("daily", None)
    with open(out_path, "w") as f:
        json.dump({"updated": now.strftime("%Y-%m-%dT%H:%MZ"), "cities": result}, f, indent=1)
    print(f"Wrote {out_path} ({len(result)} cities)")
    if failures and len(failures) == len(CITIES):
        sys.exit(1)


if __name__ == "__main__":
    main()
