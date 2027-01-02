"""Crimetracker Live - United Kingdom collector (England, Wales and Northern Ireland).

Sources (all Open Government Licence v3.0):
  data.police.uk  - monthly street-level crime, outcomes and stop and search for the 43 forces of
                    England and Wales, British Transport Police and the Police Service of Northern
                    Ireland. Published monthly, about two months behind. The monthly archive
                    (data/archive/latest.zip) holds 36 months; only the members needed are read.
  police.uk       - 999 call answering times by force, monthly (CSV linked from the
                    "999 data performance" page).

Police Scotland does not publish to data.police.uk, so Scotland is not covered yet.

Writes (in data/gb/):
  crimes.json    reported crime by city, force and nation (anti-social behaviour kept apart)
  outcomes.json  what happened to crimes: charged, court results and sentences, out-of-court, no action
  stops.json     stop and search by force and city
  999.json       999 call answering times by force
  crimes-monthly.csv  running history of monthly counts by city and crime type

Locations in the source are already anonymised to map points; we publish only counts, crime types
and boroughs. Ethnicity in the stop and search data is not read.

The heavy part runs only when data.police.uk has a new month (or UK_FORCE=1). 999 is checked daily.
"""

import csv
import datetime as dt
import io
import json
import os
import re
import sys
import tempfile
import urllib.request
import zipfile
from collections import Counter, defaultdict

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "gb")
UA = {"User-Agent": "Crimetracker Live data collector (crimetracker.live, Read-Me.Org Inc.)"}
API = "https://data.police.uk/api/"
ARCHIVE = "https://data.police.uk/data/archive/latest.zip"
P999_PAGE = "https://www.police.uk/pu/your-area/metropolitan-police-service/performance/999-data-performance/"
P999_CSV_PATTERN = ("https://www.police.uk/contentassets/069a2c11fcb444bbbeb519f69875577e/999-data/"
                    "{year}/{month}/999-data-from-apr-25.csv")
P999_PAGES = [P999_PAGE,
              "https://www.police.uk/pu/your-area/police-scotland/performance/999-data-performance/"]

SCHEMA = 3  # bump when the layout of the output files changes, to rebuild once
ASB = "Anti-social behaviour"
CATEGORIES = ["Violence and sexual offences", "Robbery", "Burglary", "Vehicle crime", "Theft from the person",
              "Shoplifting", "Bicycle theft", "Other theft", "Criminal damage and arson", "Drugs",
              "Possession of weapons", "Public order", "Other crime"]

FORCES = {
    "avon-and-somerset": "Avon and Somerset Constabulary", "bedfordshire": "Bedfordshire Police",
    "cambridgeshire": "Cambridgeshire Constabulary", "cheshire": "Cheshire Constabulary",
    "city-of-london": "City of London Police", "cleveland": "Cleveland Police",
    "cumbria": "Cumbria Constabulary", "derbyshire": "Derbyshire Constabulary",
    "devon-and-cornwall": "Devon and Cornwall Police", "dorset": "Dorset Police",
    "durham": "Durham Constabulary", "dyfed-powys": "Dyfed-Powys Police", "essex": "Essex Police",
    "gloucestershire": "Gloucestershire Constabulary", "greater-manchester": "Greater Manchester Police",
    "gwent": "Gwent Police", "hampshire": "Hampshire and Isle of Wight Constabulary",
    "hertfordshire": "Hertfordshire Constabulary", "humberside": "Humberside Police", "kent": "Kent Police",
    "lancashire": "Lancashire Constabulary", "leicestershire": "Leicestershire Police",
    "lincolnshire": "Lincolnshire Police", "merseyside": "Merseyside Police",
    "metropolitan": "Metropolitan Police Service", "norfolk": "Norfolk Constabulary",
    "north-wales": "North Wales Police", "north-yorkshire": "North Yorkshire Police",
    "northamptonshire": "Northamptonshire Police", "northumbria": "Northumbria Police",
    "nottinghamshire": "Nottinghamshire Police", "south-wales": "South Wales Police",
    "south-yorkshire": "South Yorkshire Police", "staffordshire": "Staffordshire Police",
    "suffolk": "Suffolk Constabulary", "surrey": "Surrey Police", "sussex": "Sussex Police",
    "thames-valley": "Thames Valley Police", "warwickshire": "Warwickshire Police",
    "west-mercia": "West Mercia Police", "west-midlands": "West Midlands Police",
    "west-yorkshire": "West Yorkshire Police", "wiltshire": "Wiltshire Police",
    "british-transport-police": "British Transport Police",
    "northern-ireland": "Police Service of Northern Ireland",
}
WALES = {"dyfed-powys", "gwent", "north-wales", "south-wales"}


def nation(force):
    if force in WALES:
        return "Wales"
    if force == "northern-ireland":
        return "Northern Ireland"
    if force == "british-transport-police":
        return None  # railways across Great Britain; counted in the U.K. total only
    return "England"


# City = a local authority, matched on the start of the LSOA name ("Birmingham 045B").
# London = every crime recorded by the Metropolitan and City of London forces, by borough.
CITIES = [
    {"id": "london", "name": "London", "forces": ["metropolitan", "city-of-london"], "prefixes": None},
    {"id": "birmingham", "name": "Birmingham", "forces": ["west-midlands"], "prefixes": ["Birmingham"]},
    {"id": "manchester", "name": "Manchester", "forces": ["greater-manchester"], "prefixes": ["Manchester"]},
    {"id": "leeds", "name": "Leeds", "forces": ["west-yorkshire"], "prefixes": ["Leeds"]},
    {"id": "liverpool", "name": "Liverpool", "forces": ["merseyside"], "prefixes": ["Liverpool"]},
    {"id": "sheffield", "name": "Sheffield", "forces": ["south-yorkshire"], "prefixes": ["Sheffield"]},
    {"id": "bristol", "name": "Bristol", "forces": ["avon-and-somerset"], "prefixes": ["Bristol", "Bristol, City of"]},
    {"id": "newcastle", "name": "Newcastle upon Tyne", "forces": ["northumbria"], "prefixes": ["Newcastle upon Tyne"]},
    {"id": "nottingham", "name": "Nottingham", "forces": ["nottinghamshire"], "prefixes": ["Nottingham"]},
    {"id": "leicester", "name": "Leicester", "forces": ["leicestershire"], "prefixes": ["Leicester"]},
    {"id": "cardiff", "name": "Cardiff", "forces": ["south-wales"], "prefixes": ["Cardiff"]},
    {"id": "northern-ireland", "name": "Northern Ireland", "forces": ["northern-ireland"], "prefixes": None},
]
LSOA_RE = re.compile(r"^(.*) (\d{3}[A-Z])$")

# ---- outcomes --------------------------------------------------------------------------------
OUTCOME_GROUP = {
    "Suspect charged": "Charged or summonsed",
    "Suspect charged as part of another case": "Charged or summonsed",
    "Awaiting court outcome": "Charged or summonsed",
    "Defendant sent to Crown Court": "Charged or summonsed",
    "Offender sent to prison": "Court result",
    "Offender given suspended prison sentence": "Court result",
    "Offender given community sentence": "Court result",
    "Offender fined": "Court result",
    "Offender given conditional discharge": "Court result",
    "Offender given absolute discharge": "Court result",
    "Offender ordered to pay compensation": "Court result",
    "Offender deprived of property": "Court result",
    "Offender otherwise dealt with": "Court result",
    "Defendant found not guilty": "Court result",
    "Court case unable to proceed": "Court result",
    "Court result unavailable": "Court result",
    "Offender given a caution": "Dealt with out of court",
    "Offender given a penalty notice": "Dealt with out of court",
    "Offender given penalty notice": "Dealt with out of court",
    "Offender given a drugs possession warning": "Dealt with out of court",
    "Local resolution": "Dealt with out of court",
    "Investigation complete; no suspect identified": "No suspect identified",
    "Unable to prosecute suspect": "No prosecution",
    "Formal action is not in the public interest": "No prosecution",
    "Further action is not in the public interest": "No prosecution",
    "Further investigation is not in the public interest": "No prosecution",
    "Action to be taken by another organisation": "Passed to another organisation",
    "Under investigation": "Still under investigation",
    "Status update unavailable": "Still under investigation",
}
GROUP_ORDER = ["Charged or summonsed", "Court result", "Dealt with out of court", "No prosecution",
               "No suspect identified", "Passed to another organisation", "Still under investigation", "Other"]
COURT = {
    "Offender sent to prison": "Sent to prison",
    "Offender given suspended prison sentence": "Suspended prison sentence",
    "Offender given community sentence": "Community sentence",
    "Offender fined": "Fined",
    "Offender given conditional discharge": "Discharged",
    "Offender given absolute discharge": "Discharged",
    "Offender ordered to pay compensation": "Ordered to pay compensation",
    "Offender deprived of property": "Other sentence",
    "Offender otherwise dealt with": "Other sentence",
    "Defendant found not guilty": "Found not guilty",
    "Court case unable to proceed": "Case could not go ahead",
    "Court result unavailable": "Result not available",
}
COURT_ORDER = ["Sent to prison", "Suspended prison sentence", "Community sentence", "Fined",
               "Ordered to pay compensation", "Discharged", "Other sentence", "Found not guilty",
               "Case could not go ahead", "Result not available"]
CONVICTED = {"Sent to prison", "Suspended prison sentence", "Community sentence", "Fined",
             "Ordered to pay compensation", "Discharged", "Other sentence"}


def outcome_group(o):
    o = (o or "").strip()
    if not o:
        return "Still under investigation"
    return OUTCOME_GROUP.get(o, "Other")


# ---- stop and search -------------------------------------------------------------------------
def power(leg):
    t = (leg or "").lower()
    if not t:
        return "Not recorded"
    if "misuse of drugs" in t:
        return "Drugs (Misuse of Drugs Act, s.23)"
    if "section 60" in t or "(s60" in t:
        return "Section 60 (no suspicion needed)"
    if "police and criminal evidence" in t:
        return "PACE s.1 (stolen or banned items)"
    if "firearms" in t:
        return "Firearms Act"
    if "terrorism" in t:
        return "Terrorism Act"
    return "Other powers"


def search_outcome(o):
    t = (o or "").strip()
    tl = t.lower()
    if not t:
        return "Not recorded"
    if "no further action" in tl or tl.startswith("nothing found"):
        return "No further action"
    if tl.startswith("arrest"):
        return "Arrest"
    if "summons" in tl or "charged by post" in tl:
        return "Summons or charged by post"
    if "community resolution" in tl:
        return "Community resolution"
    if "penalty notice" in tl:
        return "Penalty notice"
    if "cannabis" in tl or "khat" in tl or "drugs possession warning" in tl:
        return "Drugs warning"
    if "caution" in tl:
        return "Caution"
    return "Other"


OBJECT_LABEL = {
    "Controlled drugs": "Drugs", "Offensive weapons": "Weapons", "Stolen goods": "Stolen goods",
    "Article for use in theft": "Tools for theft", "Articles for use in criminal damage": "Tools for criminal damage",
    "Firearms": "Firearms", "Evidence of offences under the Act": "Evidence (terrorism or other acts)",
    "Anything to threaten or harm anyone": "Weapons", "Fireworks": "Fireworks",
    "Psychoactive substances": "Psychoactive substances", "Crossbows": "Weapons",
    "Goods on which duty has not been paid etc.": "Other", "Game or poaching equipment": "Other",
    "Evidence of wildlife offences": "Other", "Detailed object of search unavailable": "Not recorded",
}


# ---- helpers ---------------------------------------------------------------------------------
def http(url, headers=None, method="GET", timeout=120):
    req = urllib.request.Request(url, headers={**UA, **(headers or {})}, method=method)
    return urllib.request.urlopen(req, timeout=timeout)


def get_json(url):
    with http(url) as r:
        return json.load(r)


def month_add(m, k):
    y, mo = int(m[:4]), int(m[5:7])
    mo += k
    while mo < 1:
        mo += 12
        y -= 1
    while mo > 12:
        mo -= 12
        y += 1
    return f"{y:04d}-{mo:02d}"


def month_end(m):
    nxt = dt.date(int(m[:4]), int(m[5:7]), 1) + dt.timedelta(days=32)
    return (nxt.replace(day=1) - dt.timedelta(days=1)).isoformat()


def pct(a, b):
    return round((a - b) * 100.0 / b, 1) if b else None


def share(a, b):
    return round(a * 100.0 / b, 1) if b else None


def ordered(counter, order=None):
    keys = order or sorted(counter, key=lambda k: -counter[k])
    return {k: counter[k] for k in keys if counter.get(k)}


def now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def load(name):
    try:
        with open(os.path.join(OUT, name)) as f:
            return json.load(f)
    except Exception:
        return None


def save(name, obj):
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, name), "w") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    print(f"wrote data/gb/{name}")


class RangeFile(io.RawIOBase):
    """Read a remote file with HTTP Range requests, so zipfile can pick single members."""

    def __init__(self, url):
        with http(url, method="HEAD") as r:
            self.url = r.geturl()
            self.size = int(r.headers["Content-Length"])
        self.pos = 0
        self.requests = 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def seek(self, off, whence=0):
        self.pos = off if whence == 0 else (self.pos + off if whence == 1 else self.size + off)
        return self.pos

    def tell(self):
        return self.pos

    def readinto(self, b):
        if self.pos >= self.size:
            return 0
        end = min(self.pos + len(b), self.size) - 1
        for attempt in range(4):
            try:
                with http(self.url, headers={"Range": f"bytes={self.pos}-{end}"}) as r:
                    if r.status != 206:
                        raise IOError("server ignored Range request")
                    d = r.read()
                break
            except IOError:
                raise
            except Exception:
                if attempt == 3:
                    raise
        self.requests += 1
        n = len(d)
        b[:n] = d
        self.pos += n
        return n


def open_archive():
    local = os.environ.get("UK_ARCHIVE")
    if local:
        return zipfile.ZipFile(local)
    try:
        rf = RangeFile(ARCHIVE)
        print(f"archive: {rf.size / 1e9:.2f} GB, reading members by range")
        z = zipfile.ZipFile(io.BufferedReader(rf, buffer_size=4 << 20))
        z._rf = rf
        return z
    except Exception as e:
        print(f"range reading failed ({e}); downloading the whole archive")
    tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    with http(ARCHIVE, timeout=1800) as r:
        while True:
            chunk = r.read(8 << 20)
            if not chunk:
                break
            tmp.write(chunk)
    tmp.close()
    return zipfile.ZipFile(tmp.name)


class Archive:
    def __init__(self, z):
        self.z = z
        self.index = {}
        for n in z.namelist():
            m = re.match(r"^(?:.*/)?(\d{4}-\d{2})-(.+)-(street|outcomes|stop-and-search)\.csv$", n)
            if m:
                self.index[(m.group(1), m.group(2), m.group(3))] = n
        self.months = sorted({k[0] for k in self.index})

    def forces(self, month, kind):
        return sorted(f for (m, f, k) in self.index if m == month and k == kind)

    def rows(self, month, force, kind):
        n = self.index.get((month, force, kind))
        if not n:
            return
        with self.z.open(n) as f:
            for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline="")):
                yield r


def city_of(city, lsoa_name):
    """Return the area (borough) for rows inside the city, or None if outside."""
    m = LSOA_RE.match((lsoa_name or "").strip())
    lad = m.group(1) if m else None
    if city["prefixes"] is None:
        return lad or ""
    return lad if lad in city["prefixes"] else None


# ---- crimes, outcomes, stops -----------------------------------------------------------------
def collect_police(arc, month):
    months13 = [month_add(month, -k) for k in range(12, -1, -1)]
    prev, ly = month_add(month, -1), month_add(month, -12)
    city_forces = sorted({f for c in CITIES for f in c["forces"]})
    collected = now()

    # national and force totals: latest, previous and same month last year, all forces
    force_tot = defaultdict(Counter)   # force -> month -> crimes (excl. ASB)
    force_asb = defaultdict(Counter)
    nat_cat = Counter()
    nat_cat_prev = Counter()
    nation_tot = defaultdict(Counter)
    for m in (month, prev, ly):
        for f in arc.forces(m, "street"):
            if f in city_forces and m in months13:
                continue  # read below with the city detail
            for r in arc.rows(m, f, "street"):
                t = r.get("Crime type", "")
                if t == ASB:
                    force_asb[f][m] += 1
                    continue
                force_tot[f][m] += 1
                if m == month:
                    nat_cat[t] += 1
                elif m == prev:
                    nat_cat_prev[t] += 1

    # city detail: 13 months for the forces that contain our cities
    city = {c["id"]: {"months": Counter(), "asb": Counter(), "cat": defaultdict(Counter),
                      "areas": Counter(), "status": Counter()} for c in CITIES}
    crime_type = {}  # crime id -> crime type, for joining outcomes (city forces only)
    for f in city_forces:
        cs = [c for c in CITIES if f in c["forces"]]
        for m in months13:
            for r in arc.rows(m, f, "street"):
                t = r.get("Crime type", "")
                if t == ASB:
                    force_asb[f][m] += 1
                else:
                    force_tot[f][m] += 1
                    if m == month:
                        nat_cat[t] += 1
                    elif m == prev:
                        nat_cat_prev[t] += 1
                    cid = r.get("Crime ID")
                    if cid:
                        crime_type[cid[:20]] = t
                for c in cs:
                    area = city_of(c, r.get("LSOA name"))
                    if area is None:
                        continue
                    d = city[c["id"]]
                    if t == ASB:
                        d["asb"][m] += 1
                        continue
                    d["months"][m] += 1
                    d["cat"][m][t] += 1
                    if m == month:
                        if c["prefixes"] is None and c["id"] == "london" and area:
                            d["areas"][area] += 1
                        d["status"][outcome_group(r.get("Last outcome category"))] += 1
    present = set(arc.forces(month, "street"))
    unknown = present - set(FORCES)
    if unknown:
        print(f"note: forces in the archive we have no name for: {sorted(unknown)}")
    missing = [f for f in FORCES if f not in present]
    if missing:
        print(f"note: no street-level crime for {month} from: {missing}")

    def like_for_like(keys, a, b):
        """Change from month b to month a, counting only forces with figures in both months."""
        both = [f for f in keys if force_tot[f][a] and force_tot[f][b]]
        x = sum(force_tot[f][a] for f in both)
        y = sum(force_tot[f][b] for f in both)
        return pct(x, y) if y else None

    def area_block(keys, name):
        keys = [f for f in keys if force_tot[f][month] or force_tot[f][prev]]
        return {"name": name, "total": sum(force_tot[f][month] for f in keys),
                "change_pct": like_for_like(keys, month, prev), "yoy_pct": like_for_like(keys, month, ly),
                "asb": sum(force_asb[f][month] for f in keys),
                "forces_missing": [FORCES.get(f, f) for f in keys if not force_tot[f][month]]}

    nat = area_block(list(force_tot), "England, Wales and Northern Ireland")
    nat["categories"] = ordered(nat_cat, CATEGORIES)
    nat["categories_previous"] = ordered(nat_cat_prev, CATEGORIES)
    nat["forces_not_published"] = [FORCES[f] for f in missing]
    nations = {}
    for n in ("England", "Wales", "Northern Ireland"):
        keys = [f for f in force_tot if nation(f) == n]
        if keys:
            nations[n] = area_block(keys, n)
    forces = {}
    for f in FORCES:
        ms = force_tot.get(f, Counter())
        forces[f] = {"name": FORCES[f], "nation": nation(f),
                     "total": ms[month] or None, "previous": ms[prev] or None,
                     "change_pct": pct(ms[month], ms[prev]) if ms[month] and ms[prev] else None,
                     "yoy_pct": pct(ms[month], ms[ly]) if ms[month] and ms[ly] else None,
                     "asb": force_asb[f][month] or None,
                     "published": bool(ms[month])}

    cities = {}
    not_published = {}
    for c in CITIES:
        d = city[c["id"]]
        have = [m for m in months13 if d["months"][m]]
        if not have:
            not_published[c["id"]] = {"name": c["name"], "forces": [FORCES.get(f, f) for f in c["forces"]],
                                      "note": "This force does not publish to data.police.uk."}
            print(f"{c['name']}: no crimes found in the last 13 months")
            continue
        cm = have[-1]
        cp, cly = month_add(cm, -1), month_add(cm, -12)
        if cm != month:
            print(f"{c['name']}: latest month with figures is {cm}")
        st_total = sum(d["status"].values())
        cities[c["id"]] = {
            "name": c["name"], "forces": [FORCES.get(f, f) for f in c["forces"]],
            "month": cm, "data_through": month_end(cm), "behind_national": cm != month,
            "total": d["months"][cm], "asb": d["asb"][cm],
            "previous_month": {"month": cp, "total": d["months"][cp] or None},
            "change_pct": pct(d["months"][cm], d["months"][cp]) if d["months"][cp] else None,
            "last_year": {"month": cly, "total": d["months"][cly] or None},
            "yoy_pct": pct(d["months"][cm], d["months"][cly]) if d["months"][cly] else None,
            "categories": ordered(d["cat"][cm], CATEGORIES),
            "categories_previous": ordered(d["cat"][cp], CATEGORIES),
            "trend": {"months": months13, "crimes": [d["months"][m] or None for m in months13],
                      "asb": [d["asb"][m] or None for m in months13]},
            "areas": [{"area": a, "crimes": n} for a, n in d["areas"].most_common()] if cm == month else [],
            "status_so_far": ({k: share(d["status"][k], st_total) for k in GROUP_ORDER if d["status"].get(k)}
                              if cm == month else {}),
            "source": "data.police.uk, street-level crime",
            "source_url": "https://data.police.uk/data/",
            "collected": collected,
        }
    crimes = {"updated": collected, "schema": SCHEMA, "country": "gb", "month": month, "data_through": month_end(month),
              "categories": CATEGORIES, "national": nat, "nations": nations, "forces": forces, "cities": cities,
              "not_published": not_published}

    # ---- outcomes recorded in the latest month (a city falls back to the month before if its force is late)
    nat_o, nat_c, raw = Counter(), Counter(), Counter()
    co = {(c["id"], m): {"g": Counter(), "c": Counter(), "prison": Counter()} for c in CITIES for m in (month, prev)}
    city_force_set = {f for c in CITIES for f in c["forces"]}
    for m in (month, prev):
        for f in arc.forces(m, "outcomes"):
            if m == prev and f not in city_force_set:
                continue
            cs = [c for c in CITIES if f in c["forces"]]
            for r in arc.rows(m, f, "outcomes"):
                o = (r.get("Outcome type") or "").strip()
                g = outcome_group(o)
                if m == month:
                    raw[o] += 1
                    nat_o[g] += 1
                    if o in COURT:
                        nat_c[COURT[o]] += 1
                for c in cs:
                    if city_of(c, r.get("LSOA name")) is None:
                        continue
                    d = co[(c["id"], m)]
                    d["g"][g] += 1
                    if o in COURT:
                        d["c"][COURT[o]] += 1
                        if COURT[o] == "Sent to prison":
                            t = crime_type.get((r.get("Crime ID") or "")[:20], "Crime reported over a year earlier")
                            d["prison"][t] += 1
    print("outcome types recorded in", month, dict(raw.most_common(40)))

    def court_block(cc):
        conv = sum(cc[k] for k in CONVICTED)
        ng = cc["Found not guilty"]
        return {"court": ordered(cc, COURT_ORDER), "convicted": conv, "not_guilty": ng,
                "conviction_rate": share(conv, conv + ng)}

    outcomes = {"updated": collected, "country": "gb", "month": month, "data_through": month_end(month),
                "groups": GROUP_ORDER, "court_order": COURT_ORDER,
                "court_results_published": bool(sum(nat_c.values())),
                "national": {"name": nat["name"], "total": sum(nat_o.values()),
                             "groups": ordered(nat_o, GROUP_ORDER), **court_block(nat_c)},
                "cities": {}}
    for c in CITIES:
        for m in (month, prev):
            d = co[(c["id"], m)]
            if sum(d["g"].values()):
                outcomes["cities"][c["id"]] = {
                    "name": c["name"], "month": m, "data_through": month_end(m), "behind_national": m != month,
                    "total": sum(d["g"].values()), "groups": ordered(d["g"], GROUP_ORDER), **court_block(d["c"]),
                    "prison_by_crime": ordered(d["prison"]),
                    "source": "data.police.uk, outcomes", "source_url": "https://data.police.uk/data/",
                    "collected": collected}
                break

    # ---- stop and search: every force, 13 months
    def blank():
        return {"n": 0, "obj": Counter(), "out": Counter(), "pow": Counter(), "found": 0, "linked": 0,
                "type": Counter()}

    ss = defaultdict(blank)
    for m in months13:
        for f in arc.forces(m, "stop-and-search"):
            for r in arc.rows(m, f, "stop-and-search"):
                d = ss[(f, m)]
                d["n"] += 1
                d["obj"][OBJECT_LABEL.get((r.get("Object of search") or "").strip(),
                                          "Not recorded" if not r.get("Object of search") else "Other")] += 1
                d["out"][search_outcome(r.get("Outcome"))] += 1
                d["pow"][power(r.get("Legislation"))] += 1
                d["type"][(r.get("Type") or "Not recorded").strip()] += 1
                lk = (r.get("Outcome linked to object of search") or "").strip().lower()
                if lk in ("true", "false"):
                    d["linked"] += 1
                    d["found"] += lk == "true"

    def summarize(keys, name, m):
        keys = [f for f in keys if ss[(f, m)]["n"]]
        cur = [ss[(f, m)] for f in keys]
        n = sum(d["n"] for d in cur)
        if not n:
            return None
        pm = month_add(m, -1)
        both = [f for f in keys if ss[(f, pm)]["n"]]
        a, b = sum(ss[(f, m)]["n"] for f in both), sum(ss[(f, pm)]["n"] for f in both)
        add = lambda k: sum((d[k] for d in cur), Counter())
        out = add("out")
        found, linked = sum(d["found"] for d in cur), sum(d["linked"] for d in cur)
        return {"name": name, "month": m, "data_through": month_end(m), "behind_national": m != month,
                "total": n, "change_pct": pct(a, b) if b else None,
                "arrests": out["Arrest"], "arrest_rate": share(out["Arrest"], n),
                "no_further_action_pct": share(out["No further action"], n),
                "find_rate": share(found, linked),
                "by_object": ordered(add("obj")), "by_outcome": ordered(out), "by_power": ordered(add("pow")),
                "by_type": ordered(add("type")),
                "trend": {"months": months13, "searches": [sum(ss[(f, mm)]["n"] for f in keys) or None
                                                           for mm in months13]}}

    ss_forces = sorted({f for (f, m) in ss})
    now_forces = [f for f in ss_forces if ss[(f, month)]["n"]]
    nat_ss = summarize(now_forces, "England and Wales", month)
    if nat_ss:
        nat_ss["forces_missing"] = [FORCES.get(f, f) for f in FORCES
                                    if f not in now_forces and f != "northern-ireland"]
    stops = {"updated": collected, "country": "gb", "month": month, "data_through": month_end(month),
             "national": nat_ss, "forces": {}, "cities": {}}
    for f in ss_forces:
        have = [m for m in months13 if ss[(f, m)]["n"]]
        s = summarize([f], FORCES.get(f, f), have[-1]) if have else None
        if s:
            stops["forces"][f] = s
    for c in CITIES:
        have = [m for m in months13 if ss[(c["forces"][0], m)]["n"]]  # the city's main force must have published
        s = summarize(c["forces"], c["name"], have[-1]) if have else None
        if s:
            s["note"] = ("Whole force area" if c["prefixes"] else None)
            s["forces"] = [FORCES.get(f, f) for f in c["forces"]]
            s["source"] = "data.police.uk, stop and search"
            s["source_url"] = "https://data.police.uk/data/"
            s["collected"] = collected
            stops["cities"][c["id"]] = s
    return crimes, outcomes, stops


def update_history(crimes):
    path = os.path.join(OUT, "crimes-monthly.csv")
    rows = {}
    if os.path.exists(path):
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                rows[(r["month"], r["city"], r["crime_type"])] = r["crimes"]
    for cid, c in crimes["cities"].items():
        for t, n in c["categories"].items():
            rows[(c["month"], cid, t)] = n
        rows[(c["month"], cid, ASB)] = c["asb"]
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["month", "city", "crime_type", "crimes"])
        for k in sorted(rows):
            w.writerow([*k, rows[k]])


# ---- 999 --------------------------------------------------------------------------------------
def find_999_csv():
    for page in P999_PAGES:
        try:
            with http(page) as r:
                html = r.read().decode("utf-8", "replace")
        except Exception as e:
            print(f"999: could not read {page}: {e}")
            continue
        links = re.findall(r'href="([^"]*999[^"]*\.csv)"', html)
        if links:
            l = links[0].replace("&amp;", "&")
            return l if l.startswith("http") else "https://www.police.uk" + l
    # The page refuses some automated requests; try the file's published address pattern instead.
    today = dt.date.today()
    names = ["january", "february", "march", "april", "may", "june", "july", "august", "september",
             "october", "november", "december"]
    for k in range(0, 5):
        m = month_add(today.strftime("%Y-%m"), -k)
        url = (P999_CSV_PATTERN.format(year=m[:4], month=names[int(m[5:]) - 1]))
        try:
            with http(url, method="HEAD") as r:
                if r.status == 200:
                    return url
        except Exception as e:
            print(f"999: {url}: {e}")
    return None


def num(v):
    try:
        return float(str(v).replace(",", "").replace("%", "").strip())
    except Exception:
        return None


MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                      "nov", "dec"], 1)}


def parse_month(v):
    v = (v or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})", v)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", v)
    if m:
        return f"{m.group(3)}-{int(m.group(2)):02d}"
    m = re.match(r"^([A-Za-z]{3})[A-Za-z]*[ \-]+(\d{2,4})$", v)
    if m and m.group(1).lower() in MONTHS:
        y = int(m.group(2))
        y = y + 2000 if y < 100 else y
        return f"{y}-{MONTHS[m.group(1).lower()]:02d}"
    return None


def collect_999(text):
    """Parse police.uk's 999 CSV. Works on either a long layout (one row per force, month and band)
    or a wide one (one row per force and month). Prints the header so a changed layout is easy to fix."""
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        raise ValueError("empty 999 file")
    cols = list(rows[0].keys())
    print("999 columns:", cols)
    low = {c: c.lower().strip() for c in cols}
    fcol = next((c for c in cols if "force" in low[c]), None)
    mcol = next((c for c in cols if any(w in low[c] for w in ("month", "period", "date"))), None)
    if not fcol or not mcol:
        raise ValueError(f"999 file layout not recognised: {cols}")
    bandcol = next((c for c in cols if any(w in low[c] for w in ("band", "category", "bucket", "measure"))), None)
    data = defaultdict(lambda: {"bands": {}, "total": None, "mean": None, "median": None})

    def band_of(s):
        s = s.lower()
        if "under 10" in s or "<10" in s or "0-10" in s or "less than 10" in s:
            return "under_10s"
        if "over 60" in s or ">60" in s or "60+" in s or "more than 60" in s or "60 seconds and over" in s:
            return "over_60s"
        if "10" in s and "60" in s:
            return "10_to_60s"
        return None

    for r in rows:
        m = parse_month(r.get(mcol))
        force = (r.get(fcol) or "").strip()
        if not m or not force:
            continue
        d = data[(force, m)]
        if bandcol:
            b = band_of(r.get(bandcol) or "")
            if b:
                vc = next((c for c in cols if any(w in low[c] for w in ("total", "calls", "count", "volume"))
                           and c not in (fcol, mcol, bandcol)), None)
                if vc:
                    d["bands"][b] = num(r.get(vc))
        else:
            for c in cols:
                b = band_of(low[c])
                v = num(r.get(c))
                if b and v is not None and "%" not in low[c] and "percent" not in low[c] \
                        and "mean" not in low[c] and "median" not in low[c]:
                    d["bands"][b] = v
                elif v is not None and "total" in low[c] and not b:
                    d["total"] = v
                elif v is not None and "mean" in low[c] and not b:
                    d["mean"] = v
                elif v is not None and "median" in low[c] and not b:
                    d["median"] = v
    months = sorted({m for (_, m) in data})
    if not months:
        raise ValueError("999 file has no recognisable months")
    latest = months[-1]
    prev = months[-2] if len(months) > 1 else None

    def block(force, m):
        d = data.get((force, m))
        if not d:
            return None
        b = d["bands"]
        tot = d["total"] or (sum(v for v in b.values() if v) if b else None)
        if not tot:
            return None
        return {"calls": int(tot), "under_10s_pct": share(b.get("under_10s") or 0, tot) if b else None,
                "over_60s_pct": share(b.get("over_60s") or 0, tot) if b else None,
                "mean_seconds": d["mean"], "median_seconds": d["median"]}

    forces = {}
    for force in sorted({f for (f, m) in data if m == latest}):
        cur = block(force, latest)
        if not cur:
            continue
        p = block(force, prev) if prev else None
        cur["previous_calls"] = p["calls"] if p else None
        cur["change_pct"] = pct(cur["calls"], p["calls"]) if p else None
        cur["trend"] = {"months": months[-13:], "calls": [(block(force, m) or {}).get("calls") for m in months[-13:]]}
        forces[force] = cur
    if not forces:
        raise ValueError("999 file parsed but no force figures found")
    tot = sum(f["calls"] for f in forces.values())
    u10 = sum(f["calls"] * (f["under_10s_pct"] or 0) / 100 for f in forces.values())
    o60 = sum(f["calls"] * (f["over_60s_pct"] or 0) / 100 for f in forces.values())
    return {"month": latest, "data_through": month_end(latest),
            "national": {"name": "United Kingdom", "calls": tot, "under_10s_pct": share(u10, tot),
                         "over_60s_pct": share(o60, tot)},
            "forces": forces}


def run_999():
    url = os.environ.get("UK_999_CSV") or find_999_csv()
    if not url:
        print("999: no CSV link found on police.uk")
        return
    if url.startswith("http"):
        with http(url) as r:
            text = r.read().decode("utf-8-sig", "replace")
    else:
        text = open(url, encoding="utf-8-sig").read()
    old = load("999.json") or {}
    d = collect_999(text)
    out = {"updated": now(), "country": "gb", **d,
           "source": "police.uk, 999 call answering times (data supplied by BT)", "source_url": url,
           "note": "Time from the call being connected to the police to the police answering. "
                   "The national target is 90% of calls answered within 10 seconds. "
                   "A small share of calls cannot be timed and is left out."}
    if old.get("month") == out["month"] and old.get("forces") == out["forces"]:
        print(f"999: no change (latest month {out['month']})")
        return
    save("999.json", out)


# ---- main -------------------------------------------------------------------------------------
def main():
    force = os.environ.get("UK_FORCE") == "1" or "--force" in sys.argv
    failures = 0
    try:
        # police.uk refuses automated downloads from GitHub (HTTP 403), so 999 runs only when a file is given.
        if os.environ.get("UK_999_CSV"):
            run_999()
        else:
            print("999: skipped (police.uk refuses automated downloads; set UK_999_CSV to a file or URL)")
    except Exception as e:
        failures += 1
        print(f"999 failed: {e!r}")

    old = load("crimes.json") or {}
    latest = os.environ.get("UK_MONTH")
    if not latest and not os.environ.get("UK_ARCHIVE"):
        try:
            dates = get_json(API + "crimes-street-dates")
            latest = max(d["date"] for d in dates)
        except Exception as e:
            print(f"crimes-street-dates failed ({e!r}); will look inside the archive")
    if old.get("schema") != SCHEMA:
        force = True  # the file layout changed: rebuild once
    if latest and old.get("month") == latest and not force:
        print(f"police data: already have {latest}; nothing to do")
        return failures
    z = open_archive()
    arc = Archive(z)
    if not arc.months:
        raise SystemExit("archive has no monthly files")
    month = arc.months[-1]
    if latest and latest not in arc.months:
        print(f"note: the API says {latest} but the archive's latest month is {month}")
    if old.get("month") == month and not force:
        print(f"police data: already have {month}; nothing to do")
        return failures
    print(f"police data: building {month} ({len(arc.months)} months in archive)")
    crimes, outcomes, stops = collect_police(arc, month)
    rf = getattr(z, "_rf", None)
    if rf:
        print(f"archive: {rf.requests} range requests")
    save("crimes.json", crimes)
    save("outcomes.json", outcomes)
    save("stops.json", stops)
    update_history(crimes)
    for cid, c in crimes["cities"].items():
        print(f"  {c['name']}: {c['total']} crimes, {c['asb']} ASB, change {c['change_pct']}%")
    return failures


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
