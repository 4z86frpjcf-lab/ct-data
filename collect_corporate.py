"""Crimetracker Live - Corporate Crime collector.

Crimes committed by companies, or by executives in running them, almost never appear in police statistics.
This tracker follows the cases instead, the same way as the Crime in Sports log:

1. Sources searched every day (candidates only; nothing is published from them directly)
   - U.S. Department of Justice press releases (justice.gov news API): Main Justice divisions and all 94
     U.S. Attorney offices, kept when they describe a company or its executives facing criminal charges, or
     a corporate crime topic (bribery abroad, pollution, price-fixing, sanctions, workplace deaths...).
   - Google News searches for corporate criminal cases.
   New finds go to data/corporate-candidates.json.

2. Daily review (a scheduled Claude task) checks each candidate against its source and, when it is a real
   criminal case against a company or its executives, adds a row to data/corporate-log.csv and marks the
   candidate in data/corporate-review.json. Only reviewed rows appear on the site. Company names may be
   shown; names of individual people never are.

Civil settlements on their own (False Claims Act, SEC civil actions, regulatory fines) are not counted.

Writes data/corporate.json.
"""

import csv
import datetime as dt
import email.utils
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
UA = "Mozilla/5.0 (compatible; crimetracker.live data collector)"
NOW = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
TODAY = NOW.date()

CATEGORIES = ["Fraud", "Money laundering", "Environmental crime", "Safety crimes", "Bribery and corruption",
              "Price-fixing and bid-rigging", "Sanctions, export and customs"]
STAGES = ["Charged", "Deferred or non-prosecution agreement", "Pleaded guilty", "Convicted at trial", "Sentenced"]
OFFENDERS = ["Company", "Executives", "Company and executives"]
LOG_FIELDS = ["event_id", "case", "date", "stage", "category", "offender", "company", "industry", "state", "place",
              "people", "penalty_usd", "summary", "source_url", "added"]

ENT = (r"(Inc\.?|LLC|L\.L\.C\.|Corp\.?|Corporation|Company|Co\.|Ltd\.?|LLP|PLC|Holdings|Pharmaceuticals?|"
       r"Companies|Group|Partners|Industries|Enterprises|Technologies|Labs?|Laboratories|firm|manufacturer|"
       r"conglomerate|corporations?)")
COMPANY = re.compile(ENT + r"[\s,]{0,3}.{0,80}?\b(plead|pleads|pled|agree|agrees|admit|admits|charged|indicted|"
                     r"sentenced|convicted|fined|enters|ordered|to pay|resolve)", re.I)
TOPIC = re.compile(
    r"deferred prosecution|non-prosecution agreement|Foreign Corrupt Practices|\bFCPA\b|Clean Water Act|"
    r"Clean Air Act|hazardous waste|\bRCRA\b|antitrust|price[- ]fixing|bid[- ]rigging|Sherman Act|"
    r"export control|sanctions|\bIEEPA\b|customs duties|tariff|\bOSHA\b|worker.{0,30}(death|died|killed)|"
    r"workplace (death|fatality)|pollut|illegal(ly)? dump|Bank Secrecy Act|anti-money laundering|"
    r"Safe Drinking Water|Toxic Substances|pesticide", re.I)
EXEC = re.compile(r"\b(CEO|CFO|COO|chief \w+ officer|executive|founder|co-founder|president)\b", re.I)
AMOUNT = re.compile(r"\$\s?(\d+(?:\.\d+)?)\s?(million|billion)", re.I)
CRIME = re.compile(r"charg|indict|plead|pled|guilty|convict|sentenc|prison|criminal|prosecut|deferred|"
                   r"non-prosecution|admit|penalty", re.I)
CIVIL = re.compile(r"False Claims Act|civil (settlement|penalt|complaint|action|lawsuit|suit)|"
                   r"to resolve (civil )?allegations|consent decree|injunction|forfeiture complaint|"
                   r"\bsettles?\b|settlement", re.I)
DROP = re.compile(r"\bopinion\b|\bpodcast\b|\bwebinar\b|job fair|outreach|\bremarks\b|statement on|"
                  r"announces new|guidance|robber|robbery|\bATM\b|carjack|firearm|drug trafficking|fentanyl|"
                  r"child (sexual|pornography|exploitation)|murder", re.I)


def _big(text):
    for m in AMOUNT.finditer(text):
        v = float(m.group(1)) * (1000 if m.group(2).lower() == "billion" else 1)
        if v >= 10:
            return True
    return False


def keep(title, teaser):
    """Narrow DOJ releases to likely corporate criminal cases: a company as defendant, a corporate crime topic,
    or an executive in a scheme of $10 million or more. The review makes the decision."""
    head = title + " " + teaser
    if DROP.search(title):
        return None
    if CIVIL.search(title) and not re.search(r"criminal|plead|guilty|sentenc|indict|charged", title, re.I):
        return None
    if not CRIME.search(head):
        return None
    m = TOPIC.search(head) or COMPANY.search(title)
    if m:
        return m
    e = EXEC.search(title)
    if e and _big(head):
        return e
    return None


def fetch(url, timeout=90):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json, */*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def load_json(name, default):
    p = os.path.join(DATA, name)
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    return default


def strip_html(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


# ----------------------------------------------------------------------------- DOJ press releases

def _cand(r, when, backfill=False):
    title = strip_html(r.get("title"))
    teaser = strip_html(r.get("teaser"))
    m = keep(title, teaser)
    if not m:
        return None
    link = r.get("url") or ""
    cid = "doj-" + (r.get("uuid") or hashlib.sha1(link.encode()).hexdigest())[:12]
    office = ", ".join(c.get("name", "") for c in (r.get("component") or []) if isinstance(c, dict))
    c = {"id": cid, "kind": "DOJ press release", "title": title[:300], "source": office or "U.S. DOJ",
         "link": link, "published": when.strftime("%Y-%m-%d"), "found": NOW.strftime("%Y-%m-%dT%H:%MZ"),
         "match": m.group(0), "teaser": teaser[:500], "body": strip_html(r.get("body"))[:3000]}
    if backfill:
        c["backfill"] = True
    return c


def doj(cands, since, max_pages=14, backfill=False, start_page=0):
    """DOJ press releases newest first, back to `since` (a datetime)."""
    added, seen = 0, 0
    for page in range(start_page, start_page + max_pages):
        url = ("https://www.justice.gov/api/v1/press_releases.json?"
               + urllib.parse.urlencode({"sort": "created", "direction": "DESC", "pagesize": 50, "page": page}))
        d = None
        for attempt in range(3):
            try:
                d = json.loads(fetch(url))
                break
            except Exception as e:  # noqa: BLE001
                print(f"  DOJ page {page} attempt {attempt + 1} failed: {e}", file=sys.stderr)
                time.sleep(5)
        if d is None:
            break
        res = d.get("results") or []
        if not res:
            break
        newer = 0
        for r in res:
            seen += 1
            try:
                when = dt.datetime.utcfromtimestamp(int(r.get("date") or 0))
            except Exception:  # noqa: BLE001
                continue
            if when < since:
                continue
            newer += 1
            c = _cand(r, when, backfill)
            if not c or c["id"] in cands:
                continue
            cands[c["id"]] = c
            added += 1
        if newer == 0:  # a whole page older than `since` (single old items can appear anywhere)
            break
        time.sleep(1)
    print(f"  DOJ: {seen} releases read, {added} new corporate candidates")
    return added


# ----------------------------------------------------------------------------- news monitor

QUERIES = ['company "pleaded guilty" fraud', 'company "pleads guilty"', '"deferred prosecution agreement"',
           '"non-prosecution agreement" company', '"Foreign Corrupt Practices Act" charged OR guilty',
           '"Clean Water Act" guilty OR sentenced OR charged', '"Clean Air Act" criminal',
           'hazardous waste criminal charges company', 'price-fixing indicted OR guilty', 'bid-rigging guilty OR indicted',
           '"export controls" company charged', 'sanctions violations company guilty', 'tariff evasion charged company',
           'worker death criminal charges employer', 'executive indicted fraud company', 'CEO charged securities fraud',
           'CEO sentenced fraud company', '"Bank Secrecy Act" guilty', 'company indicted manslaughter']
NEWS_CRIME = re.compile(r"charg|indict|plead|pled|guilty|convict|sentenc|prison|criminal|prosecut|deferred|"
                        r"non-prosecution", re.I)


def news(cands):
    added = 0
    for n, q in enumerate(QUERIES):
        if n:
            time.sleep(4)  # Google limits rapid searches
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
            {"q": f"{q} when:3d", "hl": "en-US", "gl": "US", "ceid": "US:en"})
        try:
            root = ET.fromstring(fetch(url, timeout=60))
        except Exception as e:  # noqa: BLE001
            print(f"  news query {q} failed: {e}", file=sys.stderr)
            continue
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            src = (it.findtext("source") or "").strip()
            try:
                pub = email.utils.parsedate_to_datetime(it.findtext("pubDate")).astimezone(
                    dt.timezone.utc).replace(tzinfo=None)
            except Exception:  # noqa: BLE001
                continue
            if pub < NOW - dt.timedelta(days=4) or not NEWS_CRIME.search(title) or DROP.search(title):
                continue
            cid = "news-" + hashlib.sha1(title.lower().encode()).hexdigest()[:12]
            if cid in cands:
                continue
            cands[cid] = {"id": cid, "kind": "News", "title": title[:300], "source": src, "link": link,
                          "published": pub.strftime("%Y-%m-%d"), "found": NOW.strftime("%Y-%m-%dT%H:%MZ"),
                          "query": q}
            added += 1
    print(f"  news: {added} new candidates")
    return added


# ----------------------------------------------------------------------------- summary of the reviewed log

def read_log():
    path = os.path.join(DATA, "corporate-log.csv")
    if not os.path.exists(path):
        with open(path, "w", newline="") as f:
            csv.writer(f).writerow(LOG_FIELDS)
    with open(path, newline="") as f:
        return [r for r in csv.DictReader(f) if r.get("date")]


def count(rows, key, order=None):
    c = {}
    for r in rows:
        k = (r.get(key) or "Other").strip() or "Other"
        c[k] = c.get(k, 0) + 1
    if order:
        return {k: c[k] for k in order if k in c} | {k: v for k, v in c.items() if k not in order}
    return dict(sorted(c.items(), key=lambda x: -x[1]))


def money(r):
    try:
        return float(r.get("penalty_usd") or 0)
    except ValueError:
        return 0.0


def summarize(rows, review, pending):
    since = (TODAY - dt.timedelta(days=365)).isoformat()
    year = [r for r in rows if r["date"] >= since]
    months, pen = {}, {}
    for i in range(11, -1, -1):
        y, m = TODAY.year, TODAY.month - i
        while m <= 0:
            m += 12
            y -= 1
        months[f"{y}-{m:02d}"] = {c: 0 for c in CATEGORIES}
        pen[f"{y}-{m:02d}"] = 0.0
    for r in year:
        mk = r["date"][:7]
        if mk in months and r["category"] in months[mk]:
            months[mk][r["category"]] += 1
            pen[mk] += money(r)
    companies = {r.get("company") or r.get("case") for r in year
                 if r.get("offender") in ("Company", "Company and executives")}
    people = sum(int(r.get("people") or 0) for r in year if r["stage"] == "Charged")
    keys = ("date", "stage", "category", "offender", "company", "industry", "state", "place", "people",
            "penalty_usd", "summary", "source_url")
    ordered = sorted(year, key=lambda r: (r["date"], r.get("added", "")), reverse=True)
    last_review = max((v.get("at", "") for v in review.values() if isinstance(v, dict)), default=None)
    pcat = {}
    for r in year:
        pcat[r["category"]] = pcat.get(r["category"], 0) + money(r)
    return {
        "since": since,
        "events_12m": len(year),
        "cases_12m": len({r.get("case") or r["event_id"] for r in year}),
        "companies_12m": len(companies),
        "people_charged_12m": people,
        "penalties_12m": round(sum(money(r) for r in year)),
        "penalties_by_category": {k: round(v) for k, v in pcat.items()},
        "by_category": count(year, "category", CATEGORIES),
        "by_stage": count(year, "stage", STAGES),
        "by_offender": count(year, "offender", OFFENDERS),
        "by_industry": dict(list(count(year, "industry").items())[:10]),
        "by_state": dict(list(count(year, "state").items())[:10]),
        "by_month": months,
        "penalties_by_month": {k: round(v) for k, v in pen.items()},
        "latest_all": [{k: r.get(k) for k in keys} for r in ordered],
        "total_logged": len(rows), "pending_review": pending, "last_review": last_review,
        "categories": CATEGORIES, "stages": STAGES,
    }


def write_summary():
    """Rebuild data/corporate.json from the log and review file without searching (used after a review)."""
    cands = load_json("corporate-candidates.json", [])
    review = load_json("corporate-review.json", {})
    pending = sum(1 for c in cands if c["id"] not in review)
    result = {"updated": NOW.strftime("%Y-%m-%dT%H:%MZ"), "log": summarize(read_log(), review, pending)}
    with open(os.path.join(DATA, "corporate.json"), "w") as f:
        json.dump(result, f, indent=1)
    print(f"Wrote corporate.json ({pending} awaiting review)")


def main():
    if "--summary-only" in sys.argv:
        return write_summary()
    os.makedirs(DATA, exist_ok=True)
    cpath = os.path.join(DATA, "corporate-candidates.json")
    cands = {c["id"]: c for c in load_json("corporate-candidates.json", [])}
    back = os.environ.get("CORP_BACKFILL_SINCE")
    if os.environ.get("CORP_REFILTER"):
        before = len(cands)
        cands = {k: v for k, v in cands.items() if v["kind"] != "DOJ press release" or keep(v["title"], v.get("teaser", ""))}
        print(f"refilter: {before} -> {len(cands)}")
    if back:
        print(f"DOJ catch-up back to {back}")
        doj(cands, dt.datetime.fromisoformat(back), max_pages=int(os.environ.get("CORP_BACKFILL_PAGES", "400")),
            backfill=True, start_page=int(os.environ.get("CORP_BACKFILL_START", "0")))
    else:
        print("DOJ press releases: searching")
        try:
            doj(cands, NOW - dt.timedelta(days=int(os.environ.get("CORP_DAYS", "4"))),
                max_pages=int(os.environ.get("CORP_DOJ_PAGES", "14")))
        except Exception as e:  # noqa: BLE001
            print(f"  DOJ FAILED: {e}", file=sys.stderr)
        print("news: searching")
        try:
            news(cands)
        except Exception as e:  # noqa: BLE001
            print(f"  news FAILED: {e}", file=sys.stderr)
    keep_after = NOW - dt.timedelta(days=45)
    cands = {k: v for k, v in cands.items()
             if v.get("backfill") or dt.datetime.strptime(v["found"], "%Y-%m-%dT%H:%MZ") >= keep_after}
    with open(cpath, "w") as f:
        json.dump(sorted(cands.values(), key=lambda c: (c.get("published", ""), c["found"]), reverse=True), f,
                  indent=1)
    write_summary()


if __name__ == "__main__":
    main()
