"""Professional members' data package.

Race breakdowns are for Professional members only. They are saved in locked
(encrypted) files that only the Professional members' page can open:
each file gets a fresh AES-256-GCM key, which is itself locked with the public
key in pro_public_key.pem (RSA-OAEP, SHA-256). The matching private key lives
only in the Professional page on Squarespace, which Squarespace shows to
Professional members alone.

File layout of a locked file: 384-byte locked key | 12-byte nonce | ciphertext.

Writes:
  data/pro/race-latest.enc        latest week's race breakdowns (arrests, stops, frisks)
  data/pro/race-log/<monday>_<tracker>_<city>.enc
                                  one locked file per Monday-to-Sunday week, building a record
  data/pro/race-log/index.json    list of those files (names only)
  data/pro/crime-history-monthly.csv, crime-by-area-monthly.csv, hotspot-forecasts.csv
                                  (open: made from figures already public on the site)
  data/pro/index.json             list of downloads
"""
import csv, glob, io, json, os
from datetime import date, datetime, timezone
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

D = "data"
OUT = os.path.join(D, "pro")
LOG = os.path.join(OUT, "race-log")
os.makedirs(LOG, exist_ok=True)
now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")

with open("pro_public_key.pem", "rb") as f:
    PUB = serialization.load_pem_public_key(f.read())
OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def lock(path, text):
    k = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    body = PUB.encrypt(k, OAEP) + nonce + AESGCM(k).encrypt(nonce, text.encode("utf-8"), None)
    with open(path, "wb") as f:
        f.write(body)


def load(p):
    try:
        with open(os.path.join(D, p)) as f:
            return json.load(f)
    except Exception:
        return None


# ---------- race breakdowns ----------
TRACKERS = [
    ("arrests", "Arrests", "arrests.json", "arrests"),
    ("frisk", "Stop and frisk", "frisk.json", "stops"),
    ("stops", "Traffic and pedestrian stops", "stops.json", "stops"),
]
race = {"updated": now, "trackers": {}}
for key, label, fn, unit in TRACKERS:
    d = load(fn)
    if not d:
        continue
    cities = {}
    for slug, c in (d.get("cities") or {}).items():
        if not isinstance(c, dict):
            continue
        r = c.get("race_members_only") or c.get("race")
        wk = c.get("week") or {}
        if not r or not wk.get("start"):
            continue
        total = sum(r.values())
        recorded = total - r.get("Not recorded", 0)
        if total == 0 or recorded == 0:
            continue
        entry = {"name": c.get("name", slug), "week": {"start": wk["start"], "end": wk["end"]},
                 "total": total, "recorded": recorded, "groups": r,
                 "source": c.get("source"), "source_url": c.get("source_url")}
        if c.get("searched"):
            entry["searched"] = c["searched"]
        cities[slug] = entry
        # keep a record of whole Monday-to-Sunday weeks only, so weeks don't overlap
        if date.fromisoformat(wk["start"]).weekday() == 0:
            rows = [[key, slug, entry["name"], wk["start"], wk["end"], g, n, total] for g, n in r.items()]
            buf = io.StringIO()
            csv.writer(buf).writerows(rows)
            lock(os.path.join(LOG, f"{wk['start']}_{key}_{slug}.enc"), buf.getvalue())
    race["trackers"][key] = {"label": label, "unit": unit, "cities": cities}

lock(os.path.join(OUT, "race-latest.enc"), json.dumps(race, separators=(",", ":")))
log_files = sorted(os.path.basename(p) for p in glob.glob(os.path.join(LOG, "*.enc")))
with open(os.path.join(LOG, "index.json"), "w") as f:
    json.dump({"updated": now,
               "header": ["tracker", "city", "city_name", "week_start", "week_end", "group", "count", "week_total"],
               "files": log_files}, f, indent=1)

# remove any older unlocked race files
for old in ("race.json", "race-weekly.csv", "race.json.enc", "race-weekly.csv.enc"):
    p = os.path.join(OUT, old)
    if os.path.exists(p):
        os.remove(p)

# ---------- open downloads ----------
index = []


def write_csv(name, hdr, rows, desc):
    with open(os.path.join(OUT, name), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(hdr)
        w.writerows(rows)
    index.append({"file": name, "rows": len(rows), "description": desc})


h = load("history/crimes-monthly.json") or {}
rows = []
for slug, c in (h.get("cities") or h).items():
    if not isinstance(c, dict) or "months" not in c:
        continue
    groups = sorted((c.get("by_group") or {}).keys())
    for i, m in enumerate(c["months"]):
        def at(arr):
            try:
                return arr[i]
            except Exception:
                return ""
        base = [slug, c.get("name", slug), m, at(c.get("serious", [])), at(c.get("violent", [])),
                at(c.get("property", [])), at(c.get("other", []))]
        rows.append(base + [";".join(f"{g}={at(c['by_group'][g])}" for g in groups)])
write_csv("crime-history-monthly.csv",
          ["city", "city_name", "month", "serious", "violent", "property", "other", "by_group"],
          rows, "Reported crimes by month for each city, back to 2019 where records go that far")

a = load("history/areas-monthly.json") or {}
rows = []
for slug, months in a.items():
    if not isinstance(months, dict):
        continue
    for m in sorted(months):
        for area, v in sorted(months[m].items()):
            rows.append([slug, m, area, v[0], v[1]])
write_csv("crime-by-area-monthly.csv", ["city", "month", "area", "serious", "violent"],
          rows, "Serious and violent crimes by month for each police district, precinct or neighborhood (last 3 years)")

hs = load("history/hotspots.json") or {}
rows = []
for slug, c in (hs.get("cities") or {}).items():
    for ar in c.get("areas", []):
        rows.append([slug, c.get("name", slug), c.get("forecast_month"), ar["area"], ar["forecast"],
                     ar.get("forecast_violent"), ar.get("last_month"), ar.get("avg_12"),
                     ar.get("vs_avg_pct"), ar.get("share_pct"), c.get("typical_error_pct")])
write_csv("hotspot-forecasts.csv",
          ["city", "city_name", "forecast_month", "area", "forecast_serious", "forecast_violent",
           "last_month", "avg_last_12", "vs_avg_pct", "share_pct", "typical_error_pct"],
          rows, "Next month's forecast of serious and violent crime for each area, with its typical error")

index.append({"file": "race-weekly.csv", "locked": True, "weeks": len(log_files),
              "description": "Race of people arrested, stopped or frisked, by city and week (Monday to Sunday), as recorded by police. Builds up week by week."})

DAILY = [
    ("crimes-daily.csv", "Reported crimes by city, day and crime group"),
    ("911-daily.csv", "911 calls by city, day and call type"),
    ("arrests-daily.csv", "Arrests by city, day and charge group"),
    ("stops-daily.csv", "Traffic and pedestrian stops by city, day and outcome"),
    ("frisk-daily.csv", "Stop-and-frisk stops by city, day and outcome"),
    ("summonses-daily.csv", "Summonses and citations by city, day and type"),
    ("verdicts-daily.csv", "Court verdicts by place, day and outcome"),
    ("sentences-daily.csv", "Sentences and plea deals by place, day and type"),
    ("shootings-log.csv", "Murders and shootings log"),
    ("escapes-log.csv", "Escapes from prisons, jails and police custody"),
    ("sports-log.csv", "Crime in sports: arrests, charges, pleas and sentences"),
    ("corporate-log.csv", "Corporate crime: criminal cases against companies and executives"),
]
for fn, desc in DAILY:
    p = os.path.join(D, fn)
    if os.path.exists(p):
        with open(p) as f:
            n = sum(1 for _ in f) - 1
        index.append({"file": "../" + fn, "rows": n, "description": desc})

with open(os.path.join(OUT, "index.json"), "w") as f:
    json.dump({"updated": now, "files": index}, f, indent=1)
print("pro package:", len(race["trackers"]), "trackers;", len(log_files), "weekly race files;",
      [(i["file"], i.get("rows", i.get("weeks"))) for i in index])
