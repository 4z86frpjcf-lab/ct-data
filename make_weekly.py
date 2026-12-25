"""Crimetracker Live - Weekly Crime Report.

Writes a short spoken-style recap of the last complete week (Monday to Sunday) from the data the
other collectors produce. The report is rebuilt on each run until Wednesday, so late news reviews
are included, and then stays fixed. Every weekly report is kept in data/weekly/ for the members'
archive; data/weekly.json is the latest one, read by the home page.

Nothing here is invented: every sentence is filled in from the data files. No names are used.
"""

import csv
import datetime as dt
import json
import os

from collect_911 import DATA

MON = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
       "October", "November", "December"]


def load(name):
    try:
        with open(os.path.join(DATA, name)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def day(d):
    return f"{MON[d.month - 1]} {d.day}"


def span(start, end):
    if start.month == end.month:
        return f"{MON[start.month - 1]} {start.day} to {end.day}, {end.year}"
    return f"{day(start)} to {day(end)}, {end.year}"


WORDS = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]


def word(n, cap=False):
    w = WORDS[n] if 0 <= n < 10 else num(n)
    return w[:1].upper() + w[1:] if cap else w


def num(n):
    return f"{n:,}"


def pct_phrase(now, before):
    if not before:
        return None
    p = round(100 * (now - before) / before)
    if p == 0:
        return "about the same as the week before"
    return f"{abs(p)} percent {'more' if p > 0 else 'fewer'} than the week before"


def city_name(c):
    return c.get("name", "").split(",")[0]


def totals(data, field, min_prev=0):
    """Sum this week and last week across cities that have both; also the biggest rise and fall."""
    now = before = 0
    n = 0
    moves = []
    for c in (data.get("cities") or {}).values():
        w, p = c.get("week") or {}, c.get("previous_week") or {}
        if w.get(field) is None:
            continue
        n += 1
        if p.get(field):
            now += w[field]
            before += p[field]
            if p[field] >= min_prev:
                moves.append((100 * (w[field] - p[field]) / p[field], city_name(c)))
    moves.sort()
    return n, now, before, moves


def read_log(name):
    try:
        with open(os.path.join(DATA, name), newline="") as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def list_words(items):
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


STATES = {"AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
          "CT": "Connecticut", "DE": "Delaware", "DC": "the District of Columbia", "FL": "Florida", "GA": "Georgia",
          "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
          "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
          "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
          "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
          "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
          "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
          "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
          "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming"}


def build(start, end):
    sections = []

    # Reported crimes
    crimes = load("crimes.json")
    n, now, before, moves = totals(crimes, "serious", min_prev=150)
    if n:
        violent = sum((c.get("week") or {}).get("violent") or 0 for c in crimes["cities"].values())
        s = (f"Across the {n} cities and counties we follow, police recorded {num(now)} serious crimes in their latest "
             f"full week of figures, {pct_phrase(now, before)}. Of these, {num(violent)} were violent crimes: murders, "
             f"rapes and sexual assaults, robberies and aggravated assaults.")
        if moves and moves[0][0] <= -10:
            s += f" The biggest fall was in {moves[0][1]}, down {round(-moves[0][0])} percent."
        if moves and moves[-1][0] >= 10:
            s += f" The biggest rise was in {moves[-1][1]}, up {round(moves[-1][0])} percent."
        sections.append(("Reported crimes", s))

    # Murders and shootings (news log), incidents first reported this week
    rows = [r for r in read_log("shootings-log.csv")
            if start.isoformat() <= (r.get("incident_date") or "") <= end.isoformat()]
    if rows:
        killed = sum(int(r.get("killed") or 0) for r in rows)
        injured = sum(int(r.get("injured") or 0) for r in rows)
        police = sum(1 for r in rows if r.get("type") == "Police shooting")
        by_state = {}
        for r in rows:
            by_state[r["state"]] = by_state.get(r["state"], 0) + 1
        top = [STATES.get(k, k) for k, _ in sorted(by_state.items(), key=lambda x: -x[1])[:3]]
        s = (f"News reports we checked this week describe {num(len(rows))} killings and shootings, in which "
             f"{num(killed)} {'person was' if killed == 1 else 'people were'} killed and {num(injured)} injured.")
        if police:
            s += f" {word(police, True)} of these {'was a shooting' if police == 1 else 'were shootings'} by police."
        if top:
            s += f" The most reports came from {list_words(top)}."
        s += " This is a sample of what made the news, not a full count."
        sections.append(("Murders and shootings", s))

    # 911 calls
    n, now, before, _ = totals(load("911.json"), "calls")
    if n and now:
        sections.append(("911 calls", f"In the {n} cities and counties whose 911 records we follow, people made {num(now)} "
                                      f"calls to police in the latest week, {pct_phrase(now, before)}."))

    # Arrests
    n, now, before, _ = totals(load("arrests.json"), "arrests")
    if n and now:
        sections.append(("Arrests", f"Police in the {n} cities and counties we follow made {num(now)} arrests in the "
                                    f"latest week, {pct_phrase(now, before)}."))

    # Escapes (news log)
    esc = [r for r in read_log("escapes-log.csv")
           if start.isoformat() <= (r.get("escape_date") or "") <= end.isoformat()]
    if esc:
        people = sum(int(r.get("number_escaped") or 1) for r in esc)
        back = sum(int(r.get("number_escaped") or 1) for r in esc if (r.get("recaptured") or "").lower() == "yes")
        places = list_words(sorted({r["state"] for r in esc}))
        s = (f"We logged {word(len(esc))} {'escape' if len(esc) == 1 else 'escapes'} from custody this week, "
             f"involving {word(people)} {'person' if people == 1 else 'people'}, in {places}.")
        if back == people:
            s += " Everyone involved has already been caught." if people > 1 else " The person has already been caught."
        elif back:
            s += f" {word(back, True)} {'has' if back == 1 else 'have'} already been caught."
        sections.append(("Escapes", s))
    else:
        sections.append(("Escapes", "We found no new escapes from custody in the news this week."))

    # Crime in sports (reviewed log): court steps dated this week
    spt = [r for r in read_log("sports-log.csv")
           if start.isoformat() <= (r.get("date") or "") <= end.isoformat()]
    if spt:
        cases = len({r["case"] for r in spt})
        kinds = list_words(sorted({r["category"].lower() for r in spt}))
        s = (f"In crime connected with sport, we logged {word(len(spt))} court "
             f"{'step' if len(spt) == 1 else 'steps'} this week in {word(cases)} "
             f"{'case' if cases == 1 else 'cases'}, involving {kinds}.")
        sections.append(("Crime in sports", s))

    # Corporate crime (reviewed log): court steps dated this week
    cor = [r for r in read_log("corporate-log.csv")
           if start.isoformat() <= (r.get("date") or "") <= end.isoformat()]
    if cor:
        cases = len({r["case"] for r in cor})
        kinds = list_words(sorted({r["category"].lower() for r in cor}))
        pen = 0.0
        for r in cor:
            try:
                pen += float(r.get("penalty_usd") or 0)
            except ValueError:
                pass
        s = (f"In corporate crime, we logged {word(len(cor))} court {'step' if len(cor) == 1 else 'steps'} "
             f"this week in {word(cases)} {'case' if cases == 1 else 'cases'} against companies or their "
             f"executives, involving {kinds}.")
        if pen >= 1e6:
            amt = f"{pen / 1e9:.1f} billion" if pen >= 1e9 else f"{round(pen / 1e6):,} million"
            s += f" Criminal penalties announced came to about {amt} dollars."
        sections.append(("Corporate crime", s))

    intro = f"This is the Crimetracker Live weekly report for the week of {span(start, end)}."
    outro = ("These figures come from city open data and news reports we have checked. Each city publishes on its "
             "own timetable, so some figures run a few days behind. You can look up your own city at "
             "crimetracker.live.")
    script = " ".join([intro] + [s for _, s in sections] + [outro])
    return {"title": f"Weekly Crime Report: {span(start, end)}",
            "week_start": start.isoformat(), "week_end": end.isoformat(),
            "intro": intro, "sections": [{"heading": h, "text": t} for h, t in sections], "outro": outro,
            "script": script, "words": len(script.split()),
            "built": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")}


def main():
    today = dt.date.today()
    end = today - dt.timedelta(days=today.weekday() + 1)  # last Sunday
    start = end - dt.timedelta(days=6)
    path = os.path.join(DATA, "weekly", f"{end.isoformat()}.json")
    if os.path.exists(path) and today.weekday() > 2:
        print(f"Weekly report for {end} already final")
        return
    report = build(start, end)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    for p in (path, os.path.join(DATA, "weekly.json")):
        with open(p, "w") as f:
            json.dump(report, f, indent=1)
    print(report["title"], f"({report['words']} words)")
    print(report["script"])


if __name__ == "__main__":
    main()
