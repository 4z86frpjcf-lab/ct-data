"""Crimetracker Live - murders and shootings log (from news reports).

Most murders and shootings are reported in local news within a day or two, in every part of the
country, including the many cities that publish no crime data. This script searches Google News
each day and saves new headlines as candidates (data/shootings-candidates.json). Claude reviews the
candidates every day: real U.S. incidents are added to data/shootings-log.csv (one row per incident,
never any names), repeats are marked as duplicates and everything else is rejected, all recorded in
data/shootings-review.json. The script then summarizes the log into data/shootings.json for the site.

The log is a sample of what the news reports, not a complete count.
"""

import csv
import datetime as dt
import email.utils
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET

from collect_escapes import fetch_text

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
NOW = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
TODAY = NOW.date()

NATIONAL = ['"shot and killed"', '"fatal shooting"', '"killed in a shooting"', '"shooting death"',
            '"homicide investigation"', '"stabbed to death"', '"found shot"', '"people shot"',
            '"shot and wounded"', '"mass shooting"', '"officer-involved shooting"', '"murder investigation"']
CITIES = ["New York", "Houston", "Phoenix", "San Antonio", "San Diego", "Jacksonville", "Fort Worth", "Columbus Ohio",
          "Charlotte", "Indianapolis", "Washington DC", "Boston", "Nashville", "Memphis", "Louisville", "Oklahoma City",
          "Las Vegas", "Milwaukee", "Albuquerque", "Tucson", "Fresno", "Sacramento", "New Orleans", "St. Louis",
          "Cleveland", "Birmingham Alabama", "Jackson Mississippi", "Shreveport", "Little Rock", "Tulsa", "Omaha",
          "Toledo", "Buffalo", "Rochester NY", "Albany NY", "Richmond Virginia", "Pittsburgh", "Miami", "Tampa",
          "Orlando", "Portland Oregon", "Raleigh", "Durham", "Savannah", "Mobile Alabama", "Dayton", "Akron",
          "Flint", "Gary Indiana", "Hartford", "Newark", "Wilmington Delaware", "Stockton", "Oakland"]
QUERIES = NATIONAL + [f'"{c}" (shooting OR homicide OR "shot")' for c in CITIES]

KEEP = re.compile(r"shot|shooting|gunfire|gunman|homicide|murder|killed|stabb|slain|dead|death", re.I)
DROP = re.compile(r"\bphoto ?shoot|shooting star|\bfilm(ing)?\b|movie|\bmovies\b|basketball|\bnba\b|\bnfl\b|"
                  r"three-point|free throw|shooting guard|hunting|\bdeer\b|\bbear\b|\bdog\b|\bvideo game|"
                  r"anniversary|years ago|year after|sentenced|trial|verdict|convicted|pleads?|plea deal|"
                  r"\bukraine|\bgaza\b|\bisrael|\bmexico\b|\bcanada\b|\blondon\b|\bindia\b|\bpakistan|"
                  r"lawsuit|\bsues?\b|wrongful death|funeral|vigil|indict|arraign|appeal|parole|death row|"
                  r"justified|cleared|grand jury|death penalty|closing arguments|jurors?|"
                  r"cortisone|flu shot|booster|vaccine|mugshot|screenshot|shot at (the )?\w+ (coach|record|title)|"
                  r"takes? (a )?shot at|no shot|shot clock|espresso|golf|hockey|\bgoals?\b|"
                  r"\brcmp\b|ontario|alberta|edmonton|calgary|toronto|\bbc\b|\buk\b|britain|england|scotland|"
                  r"ireland|australia|new zealand|south africa|nigeria|kenya|philippines|brazil|turkey|istanbul|"
                  r"iceland|bangladesh|hyderabad|mumbai|bihar|kolkata|\bmet police|\bmum\b", re.I)


def news():
    path = os.path.join(DATA, "shootings-candidates.json")
    cands = {}
    if os.path.exists(path):
        with open(path) as f:
            cands = {c["id"]: c for c in json.load(f)}
    added = 0
    for n, q in enumerate(QUERIES):
        if n:
            time.sleep(3)  # Google limits rapid searches
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
            {"q": f"{q} when:1d", "hl": "en-US", "gl": "US", "ceid": "US:en"})
        try:
            root = ET.fromstring(fetch_text(url, timeout=60))
        except Exception as e:  # noqa: BLE001
            print(f"  news query {q} failed: {e}", file=sys.stderr)
            continue
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            src = (it.findtext("source") or "").strip()
            try:
                pub = email.utils.parsedate_to_datetime(it.findtext("pubDate")).astimezone(dt.timezone.utc)
                pub = pub.replace(tzinfo=None)
            except Exception:  # noqa: BLE001
                continue
            if pub < NOW - dt.timedelta(days=2) or not KEEP.search(title) or DROP.search(title):
                continue
            cid = hashlib.sha1(title.lower().encode()).hexdigest()[:12]
            if cid in cands:
                continue
            cands[cid] = {"id": cid, "title": title[:300], "source": src, "link": link,
                          "published": pub.strftime("%Y-%m-%dT%H:%MZ"), "found": NOW.strftime("%Y-%m-%dT%H:%MZ"),
                          "query": q}
            added += 1
    keep_after = NOW - dt.timedelta(days=21)
    cands = {k: v for k, v in cands.items() if dt.datetime.strptime(v["found"], "%Y-%m-%dT%H:%MZ") >= keep_after}
    with open(path, "w") as f:
        json.dump(sorted(cands.values(), key=lambda c: c["found"], reverse=True), f, indent=1)
    review = {}
    rpath = os.path.join(DATA, "shootings-review.json")
    if os.path.exists(rpath):
        with open(rpath) as f:
            review = json.load(f)
    pending = sum(1 for k in cands if k not in review)
    print(f"  news: {added} new candidates, {pending} awaiting review")
    return pending, review


LOG_FIELDS = ["incident_id", "incident_date", "state", "city", "type", "killed", "injured", "summary",
              "source_url", "added"]
TYPES = ["Fatal shooting", "Non-fatal shooting", "Killing by other means", "Police shooting"]


def summarize_log(pending, review):
    path = os.path.join(DATA, "shootings-log.csv")
    if not os.path.exists(path):
        with open(path, "w", newline="") as f:
            csv.writer(f).writerow(LOG_FIELDS)
    with open(path, newline="") as f:
        rows = [r for r in csv.DictReader(f) if r.get("incident_date")]
    num = lambda v: int(v) if str(v or "").isdigit() else 0  # noqa: E731

    def window(days):
        since = (TODAY - dt.timedelta(days=days)).isoformat()
        rs = [r for r in rows if r["incident_date"] >= since]
        return {"since": since, "incidents": len(rs), "killed": sum(num(r["killed"]) for r in rs),
                "injured": sum(num(r["injured"]) for r in rs)}, rs

    w7, _ = window(7)
    w30, recent = window(30)
    by_type, by_state, by_city = {}, {}, {}
    for r in recent:
        t = r["type"] if r["type"] in TYPES else "Fatal shooting"
        by_type[t] = by_type.get(t, 0) + 1
        by_state[r["state"] or "Unknown"] = by_state.get(r["state"] or "Unknown", 0) + 1
        if r.get("city"):
            c = f"{r['city']}, {r['state']}"
            by_city[c] = by_city.get(c, 0) + 1
    latest = sorted(rows, key=lambda r: (r["incident_date"], r.get("added", "")), reverse=True)[:20]
    last_review = max((v.get("at", "") for v in review.values() if isinstance(v, dict)), default=None)
    return {
        "updated": NOW.strftime("%Y-%m-%dT%H:%MZ"), "last_7_days": w7, "last_30_days": w30,
        "by_type": {k: by_type[k] for k in TYPES if k in by_type},
        "by_state": dict(sorted(by_state.items(), key=lambda x: -x[1])[:10]),
        "top_cities": [{"city": k, "incidents": v} for k, v in sorted(by_city.items(), key=lambda x: -x[1])[:8]],
        "latest": [{k: r.get(k) for k in ("incident_date", "state", "city", "type", "killed", "injured", "summary",
                                          "source_url")} for r in latest],
        "total_logged": len(rows), "pending_review": pending, "last_review": last_review,
        "log_started": min((r["incident_date"] for r in rows), default=None),
    }


def main():
    os.makedirs(DATA, exist_ok=True)
    print("news: searching")
    try:
        pending, review = news()
    except Exception as e:  # noqa: BLE001
        print(f"  news FAILED: {e}", file=sys.stderr)
        pending, review = None, {}
        rpath = os.path.join(DATA, "shootings-review.json")
        if os.path.exists(rpath):
            with open(rpath) as f:
                review = json.load(f)
    result = summarize_log(pending, review)
    with open(os.path.join(DATA, "shootings.json"), "w") as f:
        json.dump(result, f, indent=1)
    print(f"  log: {json.dumps(result)[:300]}")


if __name__ == "__main__":
    main()
