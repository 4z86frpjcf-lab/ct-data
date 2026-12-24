"""Crimetracker Live - verdicts and case outcomes collector.

  San Francisco - District Attorney Case Resolutions (data.sf.gov ynfy-z5kt), one row per case;
                  updated about weekly.
  Philadelphia  - District Attorney's Office public dashboard, Case Outcomes (ArcGIS, daily counts
                  by offense and outcome; by police district in a second layer). Published about
                  seven weeks behind. Totals only, no individual cases.

Writes data/verdicts.json and data/verdicts-daily.csv.
"""

import datetime as dt
import json
import os
import statistics
import sys
import urllib.parse

from collect_911 import DATA, get_json, parse_iso, socrata, tidy, update_history

DAYS = 120
OUTCOMES = ["Guilty at trial", "Not guilty at trial", "Negotiated plea deal", "Other guilty plea",
            "Convicted (plea or trial)", "Dismissed or withdrawn", "Diversion", "Resolved with another case",
            "Exonerated or won on appeal", "Other"]

# Records: (date, offense, outcome, area, count)

SF_OUT = {"Acquittal": "Not guilty at trial", "Conviction": "Convicted (plea or trial)", "Dismissal": "Dismissed or withdrawn",
          "Successful Diversion": "Diversion", "Pled Guilty to Other Case or Other DA Action": "Resolved with another case"}


def fetch_san_francisco(start, end):
    rows = socrata("data.sf.gov", "ynfy-z5kt", "disposition_date", "case_status", None, None, start, end,
                   extra_fields=("crime_type", "court_number"))
    seen, out = set(), []
    for r in rows:
        k = (r.get("court_number"), r.get("disposition_date"))
        if k in seen:
            continue
        seen.add(k)
        out.append((parse_iso(r["disposition_date"]).date(), (tidy(r.get("crime_type")) or "Not recorded").replace("Dui", "DUI"),
                    SF_OUT.get(r.get("case_status"), "Other"), None, 1))
    return out


PHL = "https://services.arcgis.com/fLeGjb7u4uXqeF9q/arcgis/rest/services/{}/FeatureServer/0/query"


def phl_outcome(t, sub):
    t, sub = t or "", sub or ""
    if t == "Guilty":
        return {"Guilty at Trial": "Guilty at trial", "Negotiated Guilty Plea": "Negotiated plea deal"}.get(sub, "Other guilty plea")
    if t.startswith("Not Guilty"):
        return "Not guilty at trial"
    if t.startswith("Dismissed") or t.startswith("Withdrawn"):
        return "Dismissed or withdrawn"
    if t == "Diversion":
        return "Diversion"
    if t.startswith("Exonerated"):
        return "Exonerated or won on appeal"
    return "Other"


def phl_rows(layer, start, end, fields):
    where = f"day >= DATE '{start:%Y-%m-%d}' AND day < DATE '{end:%Y-%m-%d}'"
    out, offset = [], 0
    while True:
        q = urllib.parse.urlencode({"where": where, "outFields": fields, "returnGeometry": "false",
                                    "orderByFields": "objectid", "resultOffset": offset,
                                    "resultRecordCount": 2000, "f": "json"})
        res = get_json(PHL.format(layer) + "?" + q)
        if "error" in res:
            raise RuntimeError(res["error"])
        out += [f["attributes"] for f in res.get("features", [])]
        if not res.get("exceededTransferLimit"):
            return out
        offset += 2000


def day_of(ms):
    return (dt.datetime(1970, 1, 1) + dt.timedelta(milliseconds=ms)).date()


def fetch_philadelphia(start, end):
    out = []
    for a in phl_rows("CASE_OUTCOMES_CITYWIDE", start, end, "day,offense_category,disposition_type,dispo_sub_type,count_"):
        if a.get("day") is None:
            continue
        out.append((day_of(a["day"]), a.get("offense_category") or "Not recorded",
                    phl_outcome(a.get("disposition_type"), a.get("dispo_sub_type")), None, a.get("count_") or 0))
    return out


def phl_areas(days):
    start, end = min(days), max(days) + dt.timedelta(days=1)
    area = {}
    for a in phl_rows("CASE_OUTCOMES_PD", start, end, "day,police_district,count_"):
        d = (a.get("police_district") or "").strip()
        if d and d.lower() not in ("unknown", "none", "null"):
            k = f"Police district {d.lstrip('0')}"
            area[k] = area.get(k, 0) + (a.get("count_") or 0)
    return [{"area": k, "cases": n} for k, n in sorted(area.items(), key=lambda x: -x[1])[:5]]


CITIES = [
    ("san-francisco-ca", "San Francisco, CA", fetch_san_francisco, None,
     "San Francisco District Attorney's Office, Case Resolutions", "https://data.sf.gov/d/ynfy-z5kt"),
    ("philadelphia-pa", "Philadelphia, PA", fetch_philadelphia, phl_areas,
     "Philadelphia District Attorney's Office, Public Data Dashboard (case outcomes)", "https://data.philadao.com/"),
]


def complete_through(daily, latest):
    """Last weekday whose count is at least half the median of the 20 weekdays before it."""
    d = latest
    for _ in range(30):
        prev, k = [], d - dt.timedelta(days=1)
        while len(prev) < 20:
            if k.weekday() < 5:
                prev.append(daily.get(k, 0))
            k -= dt.timedelta(days=1)
        med = statistics.median(prev)
        if d.weekday() < 5 and (med == 0 or daily.get(d, 0) >= 0.5 * med):
            return d
        d -= dt.timedelta(days=1)
    return latest


def summarize(recs, areas_fn):
    if not recs:
        return None
    counts = {}
    for r in recs:
        counts[r[0]] = counts.get(r[0], 0) + r[4]
    day = complete_through(counts, max(counts))
    week = {day - dt.timedelta(days=i) for i in range(7)}
    prev = {day - dt.timedelta(days=i) for i in range(7, 14)}
    daily, outs, offs = {}, {k: 0 for k in OUTCOMES}, {}
    for d, off, o, a, n in recs:
        if d > day:
            continue
        daily.setdefault(d, {k: 0 for k in OUTCOMES})[o] += n
        if d in week:
            outs[o] += n
            offs[off] = offs.get(off, 0) + n

    def total(days):
        return sum(sum(daily.get(d, {}).values()) for d in days)

    this_week, last_week = total(week), total(prev)
    top = sorted(offs.items(), key=lambda x: -x[1])
    offenses = dict(top[:6])
    if sum(n for _, n in top[6:]):
        offenses["Everything else"] = sum(n for _, n in top[6:])
    trial = None
    if outs["Guilty at trial"] or outs["Not guilty at trial"]:
        trial = {"guilty": outs["Guilty at trial"] if outs["Guilty at trial"] or areas_fn else None,
                 "not_guilty": outs["Not guilty at trial"]}
    out = {
        "data_through": day.isoformat(),
        "week": {"start": min(week).isoformat(), "end": day.isoformat(), "cases": this_week},
        "previous_week": {"start": min(prev).isoformat(), "end": max(prev).isoformat(), "cases": last_week},
        "change_pct": round(100.0 * (this_week - last_week) / last_week, 1) if last_week else None,
        "outcomes": {k: v for k, v in outs.items() if v},
        "trial": trial,
        "offenses": offenses,
        "top_areas": areas_fn(week) if areas_fn else [],
        "daily": {d.isoformat(): v for d, v in sorted(daily.items())},
    }
    return out


def main():
    os.makedirs(DATA, exist_ok=True)
    out_path = os.path.join(DATA, "verdicts.json")
    previous = {}
    if os.path.exists(out_path):
        with open(out_path) as f:
            previous = json.load(f).get("cities", {})
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    end = dt.datetime(now.year, now.month, now.day) + dt.timedelta(days=1)
    start = end - dt.timedelta(days=DAYS)
    result, failures = {}, []
    for key, name, fetch, areas_fn, src, url in CITIES:
        print(f"{name}: fetching case outcomes")
        try:
            s = summarize(fetch(start, end), areas_fn)
            if not s:
                raise RuntimeError("no cases returned")
            s.update({"name": name, "source": src, "source_url": url,
                      "collected": now.strftime("%Y-%m-%dT%H:%MZ")})
            update_history(os.path.join(DATA, "verdicts-daily.csv"), key, s["daily"])
            result[key] = s
            print(f"  data through {s['data_through']}; week {s['week']['cases']} ({s['change_pct']}%); "
                  f"outcomes {s['outcomes']}; trial {s['trial']}; areas {s['top_areas'][:3]}")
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
