"""Find the yearly data files that Phoenix and New Orleans publish.

Both cities start a new file each January. Instead of hard-coding next year's
address, look it up in each city's open-data catalog, and fall back to the
known addresses if the lookup fails.
"""
import json, re, sys, urllib.parse, urllib.request

PHX_DATASET = "64a60154-3b2d-4583-8fb5-6d5e1b469c28"
PHX_KNOWN = {2026: "https://www.phoenixopendata.com/dataset/64a60154-3b2d-4583-8fb5-6d5e1b469c28/resource/"
                   "ed707785-26b6-4949-9b04-5700b8a0125c/download/"
                   "calls-for-service_2026-calls-for-service_callsforsrvc2026.csv"}
NOLA_KNOWN = {2026: "es9j-6y5d"}

_cache = {}


def _get_json(url, timeout=60, tries=4):
    import time
    req = urllib.request.Request(url, headers={"User-Agent": "crimetracker.live data collector"})
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(15 * (i + 1))


def phoenix_csv(year):
    if year in PHX_KNOWN:
        return PHX_KNOWN[year]
    key = ("phx", year)
    if key in _cache:
        return _cache[key]
    url = None
    try:
        try:
            d = _get_json(f"https://www.phoenixopendata.com/api/3/action/package_show?id={PHX_DATASET}")
            resources = d["result"]["resources"]
        except Exception:
            d = _get_json("https://www.phoenixopendata.com/api/3/action/resource_search?"
                          + urllib.parse.urlencode({"query": f"name:{year}"}))
            resources = d["result"]["results"]
        for res in resources:
            u = res.get("url") or ""
            name = (res.get("name") or "") + " " + u
            if str(year) in name and u.lower().endswith(".csv"):
                url = u
                break
    except Exception as e:
        print(f"  Phoenix catalog lookup failed: {e}", file=sys.stderr)
    if not url:
        # second route: read the download links off the dataset's web page
        try:
            req = urllib.request.Request("https://www.phoenixopendata.com/dataset/calls-for-service",
                                         headers={"User-Agent": "Mozilla/5.0 (crimetracker.live data collector)"})
            with urllib.request.urlopen(req, timeout=60) as r:
                html = r.read().decode("utf-8", "replace")
            for m in re.finditer(r'href="([^"]+\.csv)"', html):
                u = m.group(1)
                if f"callsforsrvc{year}" in u or f"_{year}-" in u:
                    url = u if u.startswith("http") else "https://www.phoenixopendata.com" + u
                    break
        except Exception as e:
            print(f"  Phoenix web page lookup failed: {e}", file=sys.stderr)
    if url:
        print(f"  Phoenix: found the {year} file in the catalog", file=sys.stderr)
    _cache[key] = url
    return url


def nola_dataset(year):
    if year in NOLA_KNOWN:
        return NOLA_KNOWN[year]
    key = ("nola", year)
    if key in _cache:
        return _cache[key]
    ds = None
    pat = re.compile(rf"^calls?\s+for\s+service\s*[-:]?\s*{year}$", re.I)
    try:
        q = urllib.parse.urlencode({"domains": "data.nola.gov", "q": f"calls for service {year}",
                                    "only": "datasets", "limit": 20})
        d = _get_json(f"https://api.us.socrata.com/api/catalog/v1?{q}")
        for r in d.get("results", []):
            name = (r.get("resource") or {}).get("name", "").strip()
            if pat.match(name):
                ds = r["resource"]["id"]
                break
    except Exception as e:
        print(f"  New Orleans catalog lookup failed: {e}", file=sys.stderr)
    if ds:
        print(f"  New Orleans: found the {year} dataset ({ds}) in the catalog", file=sys.stderr)
    _cache[key] = ds
    return ds


if __name__ == "__main__":
    for y in (2026, 2027):
        print(y, "Phoenix:", phoenix_csv(y))
        print(y, "New Orleans:", nola_dataset(y))
    # check the lookup itself works by testing a year we already know
    PHX_KNOWN.clear(); NOLA_KNOWN.clear(); _cache.clear()
    print("lookup test 2026 Phoenix:", phoenix_csv(2026))
    print("lookup test 2026 New Orleans:", nola_dataset(2026))
