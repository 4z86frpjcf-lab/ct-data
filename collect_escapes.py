"""Crimetracker Live - escapes collector.

Two kinds of source:

1. Official records
   - California CDCR monthly "Incident Report - Public" (PDF): statewide prison escapes, people involved
     and attempted escapes for the last 13 months.
   - New York DOCCS unusual incidents (Correctional Association of New York extract, CSV): escapes from
     state prisons, by year and month. Updated about every three months.
   - Montgomery County, MD Department of Correction security incidents (data.montgomerycountymd.gov
     ynuh-wkei): jail and pre-release escapes with capture dates. Updated twice a year.
   - "Escapee" lists on state prison websites (Nevada, Arkansas): people currently at large, with escape
     dates. We keep counts and dates only, never names.

2. News monitor (the open-source method of the Correctional Incident Database)
   - Each run searches Google News for escape stories from the last few days and adds new ones to
     data/escapes-candidates.json with status "new".
   - A daily review (a scheduled Claude task) reads the new candidates, confirms real escapes into
     data/escapes-log.csv (no names) and marks each candidate in data/escapes-review.json.
   - Only reviewed incidents in the log appear on the site.

Writes data/escapes.json.
"""

import csv
import datetime as dt
import email.utils
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from collect_911 import DATA, UA, get_json

NOW = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
TODAY = NOW.date()


def fetch_text(url, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ----------------------------------------------------------------------------- official: California

def california():
    """Find the newest CDCR monthly incident report and read the statewide escape rows."""
    from pypdf import PdfReader
    tried = []
    for back in range(0, 4):
        y, m = TODAY.year, TODAY.month - back
        while m < 1:
            y, m = y - 1, m + 12
        dy, dm = (y, m - 1) if m > 1 else (y - 1, 12)
        for suffix in ("", "_REMEDIATION_FINAL", "_FINAL"):
            url = (f"https://www.cdcr.ca.gov/research/wp-content/uploads/sites/174/{y}/{m:02d}/"
                   f"Incident_Report_Public_d{dy % 100:02d}{dm:02d}{suffix}.pdf")
            tried.append(url)
            try:
                pdf = fetch_text(url)
            except Exception:  # noqa: BLE001
                continue
            reader = PdfReader(io.BytesIO(pdf))
            text = "\n".join((reader.pages[i].extract_text() or "") for i in range(min(4, len(reader.pages))))
            months = re.search(r"Incidents\s+((?:[A-Z][a-z]{2}\d{2}\s+){12}[A-Z][a-z]{2}\d{2})", text)
            esc = re.search(r"(?m)^\s*Escapes\s+((?:\d+\s+){12}\d+)", text)
            ppl = re.search(r"Escapes - Number of Inmates Involved\s+((?:\d+\s+){12}\d+)", text)
            att = re.search(r"Attempted Escapes\s+((?:\d+\s+){12}\d+)", text)
            if not (months and esc):
                raise RuntimeError(f"could not read escape rows from {url}")
            labels = months.group(1).split()
            nums = lambda mt: [int(x) for x in mt.group(1).split()] if mt else None  # noqa: E731
            return {"report_url": url, "months": labels, "escapes": nums(esc), "people": nums(ppl),
                    "attempted": nums(att)}
    raise RuntimeError("no CDCR incident report found; tried " + ", ".join(tried[-3:]))


# ----------------------------------------------------------------------------- official: New York

NY_CSV = "https://canystorage.blob.core.windows.net/cany-data-portal/unusual-incident-extract.csv"


def new_york():
    raw = subprocess.run(["curl", "-sSfL", "--max-time", "600", NY_CSV], check=True, capture_output=True).stdout
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8", "replace")))
    seen, by_year, by_month, kinds, latest = set(), {}, {}, {}, None
    for r in reader:
        if r.get("IS_DOCCS_CORRECTIONAL_FACILITY") != "1":
            continue
        text = f"{r.get('CATEGORY_DESCR', '')} {r.get('SUBCATEGORY_DESCR', '')}".upper()
        if "ESCAP" not in text and "ABSCOND" not in text and "WALK" not in text:
            continue
        key = r.get("CCC_NUMBER") or (r.get("FACILITY_CODE"), r.get("INCIDENT_DATETIME"))
        if key in seen:
            continue
        seen.add(key)
        d = (r.get("INCIDENT_DATETIME") or "")[:10]
        if len(d) != 10:
            continue
        by_year[d[:4]] = by_year.get(d[:4], 0) + 1
        by_month[d[:7]] = by_month.get(d[:7], 0) + 1
        k = (r.get("SUBCATEGORY_DESCR") or r.get("CATEGORY_DESCR") or "Escape").strip().capitalize()
        kinds[k] = kinds.get(k, 0) + 1
        latest = max(latest or d, d)
    if not seen:
        raise RuntimeError("no escape incidents found in the New York file")
    # Latest date in the whole file tells us how current it is.
    return {"by_year": dict(sorted(by_year.items())), "by_month": dict(sorted(by_month.items())[-24:]),
            "kinds": dict(sorted(kinds.items(), key=lambda x: -x[1])), "latest_escape": latest}


# ----------------------------------------------------------------------------- official: Montgomery County

def montgomery():
    q = urllib.parse.urlencode({"$where": "incident like '%Escape%'", "$order": "escape_date DESC", "$limit": 500})
    rows = get_json(f"https://data.montgomerycountymd.gov/resource/ynuh-wkei.json?{q}")
    out = []
    for r in rows:
        e, c = (r.get("escape_date") or r.get("month") or "")[:10], (r.get("capture_date") or "")[:10]
        days = None
        if e and c:
            days = (dt.date.fromisoformat(c) - dt.date.fromisoformat(e)).days
        out.append({"date": e, "type": r.get("incident"), "days_to_capture": days,
                    "n": int(float(r.get("occurrence") or 1))})
    by_year = {}
    for o in out:
        by_year[o["date"][:4]] = by_year.get(o["date"][:4], 0) + o["n"]
    caught = [o["days_to_capture"] for o in out if o["days_to_capture"] is not None]
    return {"by_year": dict(sorted(by_year.items())), "latest": out[:5],
            "median_days_to_capture": sorted(caught)[len(caught) // 2] if caught else None,
            "recaptured": len(caught), "total": len(out)}


# ----------------------------------------------------------------------------- official: escapee lists

AT_LARGE = [
    ("Nevada", "https://www.doc.nv.gov/offender-info/escapes-home/", r"Date of Escapee?\s*(\d{2}/\d{2}/\d{4})"),
    ("Arkansas", "https://app.ar.tylertech.com/doc/escapee/", r"Escaped On:\s*(\d{2}/\d{2}/\d{4})"),
]


def at_large():
    out = {}
    for state, url, pat in AT_LARGE:
        try:
            html = fetch_text(url, timeout=60).decode("utf-8", "replace")
            text = re.sub(r"<[^>]+>", " ", html)
            dates = sorted({dt.datetime.strptime(d, "%m/%d/%Y").date() for d in re.findall(pat, text)}, reverse=True)
            out[state] = {"at_large": len(re.findall(pat, text)), "source_url": url,
                          "newest": [d.isoformat() for d in dates[:3]],
                          "last_12_months": sum(1 for d in re.findall(pat, text)
                                                if dt.datetime.strptime(d, "%m/%d/%Y").date() >= TODAY - dt.timedelta(days=365))}
        except Exception as e:  # noqa: BLE001
            print(f"  {state} escapee list failed: {e}", file=sys.stderr)
    return out


# ----------------------------------------------------------------------------- news monitor

QUERIES = ['"escaped inmate"', '"inmate escaped"', '"escaped from jail"', '"escaped from prison"',
           '"escaped custody"', '"escaped from police custody"', '"jail escape"', '"prison escape"',
           '"walked away from" prison', '"walked away from" jail', '"escapee" captured', '"escaped" deputies hospital']
KEEP = re.compile(r"escap|walk(ed)? away|walkaway|broke out|breakout|on the run|fled custody|slipped (out of )?custody", re.I)
DROP = re.compile(r"escape room|great escape|escape the (heat|cold)|\btax(es)?\b|video game|\bmovie|\bfilm\b|novel|album|"
                  r"\bsong|netflix|season \d|episode|escapism|narrow(ly)? escape|escaped injury|escaped unhurt|"
                  r"escape velocity|\b(zoo|animal|dog|cat|horse|cow|bull|snake|tiger|monkey|bird|kangaroo|llama|pig)s?\b",
                  re.I)


def news():
    path = os.path.join(DATA, "escapes-candidates.json")
    cands = {}
    if os.path.exists(path):
        with open(path) as f:
            cands = {c["id"]: c for c in json.load(f)}
    added = 0
    for n, q in enumerate(QUERIES):
        if n:
            time.sleep(4)  # Google limits rapid searches
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
            {"q": f"{q} when:3d", "hl": "en-US", "gl": "US", "ceid": "US:en"})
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
                pub = email.utils.parsedate_to_datetime(it.findtext("pubDate")).astimezone(dt.timezone.utc).replace(tzinfo=None)
            except Exception:  # noqa: BLE001
                continue
            if pub < NOW - dt.timedelta(days=4) or not KEEP.search(title) or DROP.search(title):
                continue
            cid = hashlib.sha1(title.lower().encode()).hexdigest()[:12]
            if cid in cands:
                continue
            cands[cid] = {"id": cid, "title": title[:300], "source": src, "link": link,
                          "published": pub.strftime("%Y-%m-%dT%H:%MZ"), "found": NOW.strftime("%Y-%m-%dT%H:%MZ"),
                          "query": q}
            added += 1
    keep_after = NOW - dt.timedelta(days=45)
    cands = {k: v for k, v in cands.items() if dt.datetime.strptime(v["found"], "%Y-%m-%dT%H:%MZ") >= keep_after}
    with open(path, "w") as f:
        json.dump(sorted(cands.values(), key=lambda c: c["found"], reverse=True), f, indent=1)
    review = {}
    rpath = os.path.join(DATA, "escapes-review.json")
    if os.path.exists(rpath):
        with open(rpath) as f:
            review = json.load(f)
    pending = sum(1 for k in cands if k not in review)
    print(f"  news: {added} new candidates, {pending} awaiting review")
    return pending, review


LOG_FIELDS = ["incident_id", "escape_date", "state", "place", "custody", "number_escaped", "recaptured",
              "recapture_date", "summary", "source_url", "added"]
CUSTODY = ["State or federal prison", "County jail", "Police custody", "Court or transport", "Hospital",
           "Work release or halfway house", "Juvenile facility", "Other"]


def summarize_log(pending, review):
    path = os.path.join(DATA, "escapes-log.csv")
    if not os.path.exists(path):
        with open(path, "w", newline="") as f:
            csv.writer(f).writerow(LOG_FIELDS)
    with open(path, newline="") as f:
        rows = [r for r in csv.DictReader(f) if r.get("escape_date")]
    since = (TODAY - dt.timedelta(days=30)).isoformat()
    recent = [r for r in rows if r["escape_date"] >= since]
    people = lambda rs: sum(int(r.get("number_escaped") or 1) for r in rs)  # noqa: E731
    by_custody, by_state = {}, {}
    for r in recent:
        by_custody[r["custody"] or "Other"] = by_custody.get(r["custody"] or "Other", 0) + 1
        by_state[r["state"] or "Unknown"] = by_state.get(r["state"] or "Unknown", 0) + 1
    caught = sum(1 for r in recent if (r.get("recaptured") or "").lower() == "yes")
    latest = sorted(rows, key=lambda r: (r["escape_date"], r.get("added", "")), reverse=True)[:8]
    last_review = max((v.get("at", "") for v in review.values() if isinstance(v, dict)), default=None)
    return {
        "since": since, "incidents_30d": len(recent), "people_30d": people(recent),
        "recaptured_30d": caught, "by_custody": {k: by_custody[k] for k in CUSTODY if k in by_custody},
        "by_state": dict(sorted(by_state.items(), key=lambda x: -x[1])[:8]),
        "latest": [{k: r.get(k) for k in ("escape_date", "state", "place", "custody", "number_escaped",
                                          "recaptured", "summary", "source_url")} for r in latest],
        "total_logged": len(rows), "pending_review": pending, "last_review": last_review,
    }


def main():
    os.makedirs(DATA, exist_ok=True)
    out_path = os.path.join(DATA, "escapes.json")
    previous = {}
    if os.path.exists(out_path):
        with open(out_path) as f:
            previous = json.load(f)
    result = {"updated": NOW.strftime("%Y-%m-%dT%H:%MZ")}
    for key, fn in (("california", california), ("new_york", new_york), ("montgomery", montgomery),
                    ("at_large", at_large)):
        print(f"{key}: fetching")
        try:
            result[key] = fn()
            print(f"  ok: {json.dumps(result[key])[:300]}")
        except Exception as e:  # noqa: BLE001
            print(f"  FAILED: {e}", file=sys.stderr)
            if key in previous:
                result[key] = previous[key]
                result[key]["stale"] = True
    print("news: searching")
    try:
        pending, review = news()
    except Exception as e:  # noqa: BLE001
        print(f"  news FAILED: {e}", file=sys.stderr)
        pending, review = None, {}
    result["news"] = summarize_log(pending, review)
    print(f"  log: {json.dumps(result['news'])[:300]}")
    with open(out_path, "w") as f:
        json.dump(result, f, indent=1)
    print(f"Wrote {out_path}")


if __name__ == "__main__":
    main()
