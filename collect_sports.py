"""Crimetracker Live - Crime in Sports collector.

Sport-related crime has no police open-data category, so this tracker works like the escapes log:

1. Sources searched every day (candidates only, nothing is published from them directly)
   - U.S. Department of Justice press releases (justice.gov news API): the newest releases from Main
     Justice and all 94 U.S. Attorney offices, kept when they mention sport.
   - Google News searches for sport-related arrests, charges, pleas and sentences.
   New finds go to data/sports-candidates.json.

2. Daily review (a scheduled Claude task) checks each candidate against its source and, when it is a
   real criminal case connected with sport, adds a row to data/sports-log.csv (no names) and marks
   the candidate in data/sports-review.json. Only reviewed rows appear on the site.

Only the criminal track is logged: arrests, charges, guilty pleas, convictions and sentences. League
or federation discipline on its own (bans, fines, stripped titles) is not counted.

Writes data/sports.json.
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

CATEGORIES = ["Betting and game-fixing", "Doping and drug trafficking", "Fraud and corruption",
              "Violence at games", "Abuse in sport"]
STAGES = ["Arrested or charged", "Pleaded guilty", "Convicted at trial", "Sentenced"]
LEVELS = ["Professional", "College", "High school", "Youth", "Amateur or other", "Not specific"]
LOG_FIELDS = ["event_id", "case", "date", "stage", "category", "sport", "level", "state", "place",
              "people", "summary", "source_url", "added"]

# Words that make a release or story worth a look. The review decides; this only narrows the pile.
SPORT = re.compile(
    r"sports? ?bet|sports? wager|sportsbook|point[- ]shav|game[- ]fix|match[- ]fix|fix(ed|ing)? (games|bets|matches)|"
    r"rig(ged|ging)? (games|bets|matches)|\bNBA\b|\bNFL\b|\bMLB\b|\bNHL\b|\bMLS\b|\bWNBA\b|\bNCAA\b|\bUFC\b|\bPGA\b|"
    r"olympi|paralympi|athlet|stadium|ballpark|\barena\b|referee|umpire|horse ?rac|racehorse|jockey|thoroughbred|"
    r"harness rac|doping|anabolic|steroid|performance[- ]enhancing|rodchenkov|boxer|boxing|wrestl|esports|"
    r"football|basketball|baseball|softball|hockey|soccer|tennis|golf|lacrosse|volleyball|gymnast|swim coach|"
    r"track and field|sports agent|booster club|athletic (director|department)|youth sports|little league|"
    r"(head|assistant|youth|team) coach|ticket (fraud|scalp)|counterfeit (tickets|jerseys|merchandise)",
    re.I)
CRIME = re.compile(r"charg|indict|arrest|plead|pled|guilty|convict|sentenc|prison|jail|federal|prosecut|"
                   r"complaint|accused|alleg|police|felony|misdemeanor|scheme|fraud|brib|launder|assault|abuse",
                   re.I)
DROP = re.compile(r"\bDUI\b|\bOWI\b|\bDWI\b|domestic (violence|incident)|police chase|\d+ ?mph|fantasy football|\bdraft pick|trade rumor|injury report|box score|highlights|"
                  r"\bpreview\b|predictions?|odds,? picks|betting odds|best bets|player props|"
                  r"video game|\bmovie|\bfilm\b|\bpodcast\b", re.I)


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

def doj(cands, days=4, max_pages=12):
    """Newest DOJ press releases (Main Justice and U.S. Attorney offices), newest first."""
    since = NOW - dt.timedelta(days=days)
    added, seen = 0, 0
    for page in range(max_pages):
        url = ("https://www.justice.gov/api/v1/press_releases.json?"
               + urllib.parse.urlencode({"sort": "created", "direction": "DESC", "pagesize": 50, "page": page}))
        try:
            d = json.loads(fetch(url))
        except Exception as e:  # noqa: BLE001
            print(f"  DOJ page {page} failed: {e}", file=sys.stderr)
            break
        res = d.get("results") or []
        if not res:
            break
        oldest = None
        for r in res:
            seen += 1
            try:
                when = dt.datetime.utcfromtimestamp(int(r.get("date") or 0))
            except Exception:  # noqa: BLE001
                continue
            oldest = when if oldest is None or when < oldest else oldest
            if when < since:
                continue
            title = strip_html(r.get("title"))
            text = " ".join([title, strip_html(r.get("teaser")), strip_html(r.get("body"))[:6000]])
            if not SPORT.search(text) or DROP.search(title):
                continue
            link = r.get("url") or ""
            cid = "doj-" + (r.get("uuid") or hashlib.sha1(link.encode()).hexdigest())[:12]
            if cid in cands:
                continue
            office = ", ".join(c.get("name", "") for c in (r.get("component") or []) if isinstance(c, dict))
            m = SPORT.search(text)
            cands[cid] = {"id": cid, "kind": "DOJ press release", "title": title[:300], "source": office or "U.S. DOJ",
                          "link": link, "published": when.strftime("%Y-%m-%d"),
                          "found": NOW.strftime("%Y-%m-%dT%H:%MZ"),
                          "match": text[max(0, m.start() - 120): m.end() + 160],
                          "body": strip_html(r.get("body"))[:3000]}
            added += 1
        if oldest is not None and oldest < since:
            break
        time.sleep(1)
    print(f"  DOJ: {seen} releases read, {added} new sport candidates")
    return added


TITLE_TERMS = ["sports bet", "sports wager", "gambling", "point shaving", "point-shaving", "game", "rigging", "fixing",
               "NBA", "NFL", "MLB", "NHL", "NCAA", "Olympic", "athlete", "coach", "referee", "stadium", "football",
               "basketball", "baseball", "hockey", "soccer", "boxer", "boxing", "wrestl", "horse", "jockey",
               "steroid", "anabolic", "doping", "performance-enhancing", "sports agent", "booster", "Super Bowl",
               "World Cup", "ticket", "golf", "tennis", "esports"]


def doj_backfill(cands, since_date):
    """Catch-up: search DOJ release titles for sport words back to since_date."""
    since = dt.datetime.combine(since_date, dt.time())
    added = 0
    for term in TITLE_TERMS:
        for page in range(10):
            url = ("https://www.justice.gov/api/v1/press_releases.json?"
                   + urllib.parse.urlencode({"parameters[title]": term, "sort": "date", "direction": "DESC",
                                             "pagesize": 50, "page": page}))
            try:
                res = json.loads(fetch(url)).get("results") or []
            except Exception as e:  # noqa: BLE001
                print(f"  DOJ title '{term}' page {page} failed: {e}", file=sys.stderr)
                break
            if not res:
                break
            older = False
            for r in res:
                try:
                    when = dt.datetime.utcfromtimestamp(int(r.get("date") or 0))
                except Exception:  # noqa: BLE001
                    continue
                if when < since:
                    older = True
                    continue
                title = strip_html(r.get("title"))
                text = " ".join([title, strip_html(r.get("teaser")), strip_html(r.get("body"))[:6000]])
                if not SPORT.search(text) or DROP.search(title):
                    continue
                link = r.get("url") or ""
                cid = "doj-" + (r.get("uuid") or hashlib.sha1(link.encode()).hexdigest())[:12]
                if cid in cands:
                    if not cands[cid].get("body"):
                        cands[cid]["body"] = strip_html(r.get("body"))[:3000]
                    continue
                office = ", ".join(c.get("name", "") for c in (r.get("component") or []) if isinstance(c, dict))
                m = SPORT.search(text)
                cands[cid] = {"id": cid, "kind": "DOJ press release", "title": title[:300],
                              "source": office or "U.S. DOJ", "link": link, "published": when.strftime("%Y-%m-%d"),
                              "found": NOW.strftime("%Y-%m-%dT%H:%MZ"), "backfill": True,
                              "match": text[max(0, m.start() - 120): m.end() + 160],
                              "body": strip_html(r.get("body"))[:3000]}
                added += 1
            if older:
                break
            time.sleep(1)
    print(f"  DOJ catch-up: {added} sport candidates since {since_date}")
    return added


# ----------------------------------------------------------------------------- news monitor

QUERIES = ['"sports betting" charged', '"sports betting" indicted', '"point shaving"', '"game fixing"',
           '"match fixing" charged', '"rigging" bets players charged', '"illegal gambling" sports arrested',
           '"sports agent" charged', '"booster club" embezzlement', '"athletic director" charged',
           'coach charged embezzlement', 'coach arrested "sexual abuse"', '"youth sports" coach charged',
           '"anabolic steroids" charged', 'steroid trafficking arrested', '"Rodchenkov"',
           'referee assaulted charged', 'umpire assaulted charged', 'fan arrested stadium assault',
           'fans arrested brawl game', '"horse racing" doping charged', 'coach charged booster OR boosters',
           '"counterfeit tickets" arrested', 'ticket fraud Super Bowl OR "World Cup" arrested']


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
            if pub < NOW - dt.timedelta(days=4) or not CRIME.search(title) or DROP.search(title):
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
    path = os.path.join(DATA, "sports-log.csv")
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


def summarize(rows, review, pending):
    since = (TODAY - dt.timedelta(days=365)).isoformat()
    year = [r for r in rows if r["date"] >= since]
    months = {}
    for i in range(11, -1, -1):
        y, m = TODAY.year, TODAY.month - i
        while m <= 0:
            m += 12
            y -= 1
        months[f"{y}-{m:02d}"] = {c: 0 for c in CATEGORIES}
    for r in year:
        mk = r["date"][:7]
        if mk in months and r["category"] in months[mk]:
            months[mk][r["category"]] += 1
    charged = [r for r in year if r["stage"] == "Arrested or charged"]
    last30 = [r for r in rows if r["date"] >= (TODAY - dt.timedelta(days=30)).isoformat()]
    latest = sorted(rows, key=lambda r: (r["date"], r.get("added", "")), reverse=True)[:15]
    last_review = max((v.get("at", "") for v in review.values() if isinstance(v, dict)), default=None)
    return {
        "since": since,
        "events_12m": len(year),
        "cases_12m": len({r.get("case") or r["event_id"] for r in year}),
        "people_charged_12m": sum(int(r.get("people") or 1) for r in charged),
        "events_30d": len(last30),
        "by_category": count(year, "category", CATEGORIES),
        "by_stage": count(year, "stage", STAGES),
        "by_level": count(year, "level", LEVELS),
        "by_sport": dict(list(count(year, "sport").items())[:10]),
        "by_state": dict(list(count(year, "state").items())[:10]),
        "by_month": months,
        "latest": [{k: r.get(k) for k in ("date", "stage", "category", "sport", "level", "state", "place",
                                          "people", "summary", "source_url")} for r in latest],
        "latest_all": [{k: r.get(k) for k in ("date", "stage", "category", "sport", "level", "state", "place",
                                              "people", "summary", "source_url")}
                       for r in sorted(year, key=lambda r: (r["date"], r.get("added", "")), reverse=True)],
        "total_logged": len(rows), "pending_review": pending, "last_review": last_review,
        "categories": CATEGORIES, "stages": STAGES,
    }


def write_summary():
    """Rebuild data/sports.json from the log and review file without searching (used after a review)."""
    cands = load_json("sports-candidates.json", [])
    review = load_json("sports-review.json", {})
    pending = sum(1 for c in cands if c["id"] not in review)
    result = {"updated": NOW.strftime("%Y-%m-%dT%H:%MZ"), "log": summarize(read_log(), review, pending)}
    with open(os.path.join(DATA, "sports.json"), "w") as f:
        json.dump(result, f, indent=1)
    print(f"Wrote sports.json ({pending} awaiting review)")


def main():
    if "--summary-only" in sys.argv:
        return write_summary()
    os.makedirs(DATA, exist_ok=True)
    cpath = os.path.join(DATA, "sports-candidates.json")
    cands = {c["id"]: c for c in load_json("sports-candidates.json", [])}
    days = int(os.environ.get("SPORTS_DAYS", "4"))
    pages = int(os.environ.get("SPORTS_DOJ_PAGES", "12"))
    print("DOJ press releases: searching")
    try:
        doj(cands, days=days, max_pages=pages)
    except Exception as e:  # noqa: BLE001
        print(f"  DOJ FAILED: {e}", file=sys.stderr)
    if os.environ.get("SPORTS_BACKFILL_SINCE"):
        doj_backfill(cands, dt.date.fromisoformat(os.environ["SPORTS_BACKFILL_SINCE"]))
    print("news: searching")
    try:
        news(cands)
    except Exception as e:  # noqa: BLE001
        print(f"  news FAILED: {e}", file=sys.stderr)
    keep_after = NOW - dt.timedelta(days=max(45, days + 30))
    cands = {k: v for k, v in cands.items()
             if v.get("backfill") or dt.datetime.strptime(v["found"], "%Y-%m-%dT%H:%MZ") >= keep_after}
    with open(cpath, "w") as f:
        json.dump(sorted(cands.values(), key=lambda c: (c.get("published", ""), c["found"]), reverse=True), f,
                  indent=1)
    review = load_json("sports-review.json", {})
    pending = sum(1 for k in cands if k not in review)
    print(f"  {pending} candidates awaiting review")
    result = {"updated": NOW.strftime("%Y-%m-%dT%H:%MZ"), "log": summarize(read_log(), review, pending)}
    with open(os.path.join(DATA, "sports.json"), "w") as f:
        json.dump(result, f, indent=1)
    print(f"Wrote sports.json: {json.dumps(result['log'])[:300]}")


if __name__ == "__main__":
    main()
