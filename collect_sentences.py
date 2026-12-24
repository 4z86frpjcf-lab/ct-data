"""Crimetracker Live - sentences and plea deals collector.

  Philadelphia  - District Attorney's dashboard (ArcGIS): how convictions came about (negotiated plea
                  deal, open plea, trial) from CASE_OUTCOMES_CITYWIDE, and the years of incarceration
                  and of supervision (probation/parole) imposed, from FUTURE_INCARCERATION_CITYWIDE and
                  FUTURE_SUPERVISION_CITYWIDE. About seven weeks behind. Totals only.
  San Francisco - District Attorney Case Resolutions (data.sf.gov ynfy-z5kt): the sentence type for
                  each conviction (state prison, county jail, jail then probation, probation).

Weeks end on the same day as the Verdicts tracker. Writes data/sentences.json and data/sentences-daily.csv.
"""

import datetime as dt
import json
import os
import sys

from collect_911 import DATA, parse_iso, socrata, tidy, update_history
from collect_verdicts import complete_through, day_of, phl_rows

DAYS = 120
HOW = ["Negotiated plea deal", "Open guilty plea", "Guilty at trial"]
SENT = ["State prison", "County jail", "Jail, then probation", "Probation only", "Other"]


def week_sets(day):
    return ({day - dt.timedelta(days=i) for i in range(7)}, {day - dt.timedelta(days=i) for i in range(7, 14)})


def base(day, this_week, last_week):
    week, prev = week_sets(day)
    return {
        "data_through": day.isoformat(),
        "week": {"start": min(week).isoformat(), "end": day.isoformat(), "convictions": this_week},
        "previous_week": {"start": min(prev).isoformat(), "end": max(prev).isoformat(), "convictions": last_week},
        "change_pct": round(100.0 * (this_week - last_week) / last_week, 1) if last_week else None,
    }


def philadelphia(start, end):
    all_days, how_daily = {}, {}
    for a in phl_rows("CASE_OUTCOMES_CITYWIDE", start, end, "day,disposition_type,dispo_sub_type,count_"):
        if a.get("day") is None:
            continue
        d, n = day_of(a["day"]), a.get("count_") or 0
        all_days[d] = all_days.get(d, 0) + n
        if a.get("disposition_type") != "Guilty":
            continue
        sub = a.get("dispo_sub_type") or ""
        k = ("Guilty at trial" if sub == "Guilty at Trial" else
             "Negotiated plea deal" if sub == "Negotiated Guilty Plea" else "Open guilty plea")
        how_daily.setdefault(d, {h: 0 for h in HOW})[k] += n
    day = complete_through(all_days, max(all_days))
    week, prev = week_sets(day)
    how = {h: sum(how_daily.get(d, {}).get(h, 0) for d in week) for h in HOW}
    tw = sum(how.values())
    lw = sum(sum(how_daily.get(d, {}).values()) for d in prev)
    inc_off, years = {}, {"prison_or_jail": 0.0, "probation_or_parole": 0.0}
    for layer, key in (("FUTURE_INCARCERATION_CITYWIDE", "prison_or_jail"), ("FUTURE_SUPERVISION_CITYWIDE", "probation_or_parole")):
        for a in phl_rows(layer, min(week), day + dt.timedelta(days=1), "day,offense_category,count_"):
            if a.get("day") is None or day_of(a["day"]) not in week:
                continue
            y = float(a.get("count_") or 0)
            years[key] += y
            if key == "prison_or_jail" and y:
                off = a.get("offense_category") or "Not recorded"
                inc_off[off] = inc_off.get(off, 0) + y
    out = base(day, tw, lw)
    out.update({
        "how_convicted": how,
        "plea_share": round(100.0 * (how["Negotiated plea deal"] + how["Open guilty plea"]) / tw) if tw else None,
        "sentences": None,
        "years": {k: round(v, 1) for k, v in years.items()},
        "years_by_offense": [{"offense": o, "years": round(y, 1)}
                             for o, y in sorted(inc_off.items(), key=lambda x: -x[1])[:6]]
                            + ([{"offense": "Everything else",
                                 "years": round(sum(sorted(inc_off.values(), reverse=True)[6:]), 1)}]
                               if len(inc_off) > 6 else []),
    })
    daily = {d.isoformat(): v for d, v in sorted(how_daily.items()) if d <= day}
    return out, daily


def sf_sentence(desc):
    t = (desc or "").upper()
    if "STATE PRISON" in t:
        return "State prison"
    if "PROBATION CONDITION" in t or "SPLIT" in t:
        return "Jail, then probation"
    if "COUNTY JAIL" in t:
        return "County jail"
    if "PROBATION" in t:
        return "Probation only"
    return "Other"


def san_francisco(start, end):
    rows = socrata("data.sf.gov", "ynfy-z5kt", "disposition_date", "case_status", None, None, start, end,
                   extra_fields=("disposition_description", "court_number"))
    all_days, sent_daily, offs = {}, {}, {}
    seen = set()
    for r in rows:
        k = (r.get("court_number"), r.get("disposition_date"))
        if k in seen:
            continue
        seen.add(k)
        d = parse_iso(r["disposition_date"]).date()
        all_days[d] = all_days.get(d, 0) + 1
        if r.get("case_status") == "Conviction":
            sent_daily.setdefault(d, {s: 0 for s in SENT})[sf_sentence(r.get("disposition_description"))] += 1
    day = complete_through(all_days, max(all_days))
    week, prev = week_sets(day)
    sent = {s: sum(sent_daily.get(d, {}).get(s, 0) for d in week) for s in SENT}
    tw = sum(sent.values())
    lw = sum(sum(sent_daily.get(d, {}).values()) for d in prev)
    out = base(day, tw, lw)
    out.update({"how_convicted": None, "plea_share": None,
                "sentences": {k: v for k, v in sent.items() if v}, "years": None, "years_by_offense": []})
    daily = {d.isoformat(): v for d, v in sorted(sent_daily.items()) if d <= day}
    return out, daily


CITIES = [
    ("philadelphia-pa", "Philadelphia, PA", philadelphia,
     "Philadelphia District Attorney's Office, Public Data Dashboard (case outcomes, future years of incarceration and supervision)",
     "https://data.philadao.com/"),
    ("san-francisco-ca", "San Francisco, CA", san_francisco,
     "San Francisco District Attorney's Office, Case Resolutions", "https://data.sf.gov/d/ynfy-z5kt"),
]


def main():
    os.makedirs(DATA, exist_ok=True)
    out_path = os.path.join(DATA, "sentences.json")
    previous = {}
    if os.path.exists(out_path):
        with open(out_path) as f:
            previous = json.load(f).get("cities", {})
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    end = dt.datetime(now.year, now.month, now.day) + dt.timedelta(days=1)
    start = end - dt.timedelta(days=DAYS)
    result, failures = {}, []
    for key, name, fn, src, url in CITIES:
        print(f"{name}: fetching sentences")
        try:
            s, daily = fn(start, end)
            s.update({"name": name, "source": src, "source_url": url, "collected": now.strftime("%Y-%m-%dT%H:%MZ")})
            update_history(os.path.join(DATA, "sentences-daily.csv"), key, daily)
            result[key] = s
            print(f"  week to {s['data_through']}: {s['week']['convictions']} convictions ({s['change_pct']}%); "
                  f"how {s['how_convicted']}; pleas {s['plea_share']}%; sentences {s['sentences']}; years {s['years']}; "
                  f"by offense {s['years_by_offense'][:3]}")
        except Exception as e:  # noqa: BLE001
            failures.append(name)
            print(f"  FAILED: {e}", file=sys.stderr)
            if key in previous:
                result[key] = previous[key]
                result[key]["stale"] = True
    with open(out_path, "w") as f:
        json.dump({"updated": now.strftime("%Y-%m-%dT%H:%MZ"), "how": HOW, "sentence_types": SENT, "cities": result},
                  f, indent=1)
    print(f"Wrote {out_path} ({len(result)} cities)")
    if failures and len(failures) == len(CITIES):
        sys.exit(1)


if __name__ == "__main__":
    main()
