"""Remove race breakdowns from the public tracker files.

Race is for Professional members only. make_pro.py copies it into the
encrypted package first; this step then deletes it from the public JSON.
Runs every day, and the daily job stops if it fails, so race is never
saved to the public files.
"""
import glob, json

KEYS = ("race_members_only", "race")
for p in sorted(glob.glob("data/*.json")):
    with open(p) as f:
        d = json.load(f)
    cities = d.get("cities") if isinstance(d, dict) else None
    if not isinstance(cities, dict):
        continue
    n = 0
    for c in cities.values():
        if isinstance(c, dict):
            for k in KEYS:
                if k in c:
                    del c[k]
                    n += 1
    if n:
        with open(p, "w") as f:
            json.dump(d, f, separators=(",", ":"))
        print(f"{p}: removed race from {n} cities")
# final check: fail loudly if any race field is left
for p in glob.glob("data/*.json"):
    txt = open(p).read()
    if '"race_members_only"' in txt or '"race":' in txt:
        raise SystemExit(f"race still present in {p}")
