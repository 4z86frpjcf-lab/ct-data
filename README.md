# ct-data

Daily public-data collector for Crimetracker Live (a Read-Me.Org project).

Once a day a GitHub Action runs `collect_911.py`, which downloads recent police
calls for service from city open-data portals and writes:

- `data/911.json` — per-city summary: calls on the latest complete day, the last
  7 days, the change from the previous 7 days, a breakdown by type, and a few
  recent calls.
- `data/911-daily.csv` — daily counts by city and type, kept as a running history.

## Cities

| City | Source |
|---|---|
| Seattle, WA | data.seattle.gov — Call Data (33kz-ixgy) |
| Phoenix, AZ | phoenixopendata.com — Calls for Service |
| San Francisco, CA | data.sfgov.org — Dispatched Calls for Service: Closed (2zdj-bwza) |
| Baltimore, MD | Open Baltimore — 911 Calls for Service (current year) |
| New Orleans, LA | data.nola.gov — Calls for Service 2026 (es9j-6y5d) |

## Rules applied

- Only calls from the public are counted. Officer-initiated activity (traffic and
  pedestrian stops, patrol and business checks, warrants, follow-ups) is dropped,
  using each city's own flag where it has one.
- Calls are grouped into five types: violence or threats; theft or break-in;
  disturbance; traffic; other. Alarms and health or welfare calls count as "other".
- Calls about health, crises, abuse, domestic incidents or missing people are
  counted in the totals but never listed individually.
- Each city publishes on its own schedule, so every figure carries the date the
  data runs to (`data_through`).

## Each new year

Phoenix and New Orleans publish one dataset per year. Add the new year's
file address in `collect_911.py` (`PHX_CSV`) and the New Orleans dataset id (`ids` in `fetch_nola`).

## Stop and frisk (collect_frisk.py -> data/frisk.json)

- Seattle: Terry Stops (data.seattle.gov 28ny-9ts8), one row per person stopped; frisk, arrest, weapon.
- Minneapolis: Police Stop Data, suspicious person/vehicle stops where an officer made contact.
- Philadelphia: Car and Pedestrian Stops (phl.carto.com, car_ped_stops), pedestrian stops; about two weeks behind.

Race is collected (race_members_only) for the future members' area and is not shown on the public page.

## Arrests (collect_arrests.py -> data/arrests.json)

- Seattle: SPD Arrest Data (cos-data.seattle.gov 9bjs-7a7w); citations and records-only rows excluded.
- Dallas: Police Arrests (sdr7-6v3j) + Arrest Charges (9u3q-af6p). Source files include names and home
  addresses; the collector never reads or publishes them.
- Chicago: Arrests (dpt3-jri9); about four days behind; no location.

## Summonses (collect_summonses.py -> data/summonses.json)

- New York: OATH Hearings Division Case Status (jz4z-kudi), issuing agency POLICE DEPARTMENT. Tickets arrive
  over ~2 weeks; the collector stops at the last day with at least 60% of the usual count. Names/addresses
  in the source are never read.
- Seattle: SPD Arrest Data rows of type "Summons or Citation".

## Verdicts (collect_verdicts.py -> data/verdicts.json)

- San Francisco: DA Case Resolutions (data.sf.gov ynfy-z5kt), weekly.
- Philadelphia: DA public dashboard ArcGIS layers CASE_OUTCOMES_CITYWIDE and CASE_OUTCOMES_PD
  (services.arcgis.com/fLeGjb7u4uXqeF9q), daily counts, about seven weeks behind.
San Francisco's portal moved from data.sfgov.org to data.sf.gov in 2026; all collectors use the new address.

## Sentences and plea deals (collect_sentences.py -> data/sentences.json)

- Philadelphia: DA dashboard layers CASE_OUTCOMES_CITYWIDE (negotiated/open plea vs trial),
  FUTURE_INCARCERATION_CITYWIDE and FUTURE_SUPERVISION_CITYWIDE (years imposed; see data.philadao.com/definitions.html).
- San Francisco: DA Case Resolutions, sentence type for convictions.

## Escapes (collect_escapes.py -> data/escapes.json)

Official: California CDCR monthly incident report PDF; New York DOCCS unusual incidents (CANY extract);
Montgomery County MD jail escapes (ynuh-wkei); Nevada and Arkansas escapee lists (counts only).

News monitor: Google News RSS -> data/escapes-candidates.json. A daily review (scheduled Claude task)
confirms real escapes into data/escapes-log.csv (no names) and records every decision in
data/escapes-review.json as {candidate_id: {"decision": "confirmed|rejected|duplicate", "incident_id": ..., "at": ...}}.
Log columns: incident_id, escape_date, state, place, custody, number_escaped, recaptured, recapture_date,
summary, source_url, added. Custody is one of: State or federal prison, County jail, Police custody,
Court or transport, Hospital, Work release or halfway house, Juvenile facility, Other.


## Murders and shootings log (news-based)

`collect_shootings.py` searches Google News daily and saves headlines to `data/shootings-candidates.json`.
Each day Claude reviews candidates not yet in `data/shootings-review.json`:

* real U.S. murders and shootings go into `data/shootings-log.csv`, one row per incident
  (`incident_id,incident_date,state,city,type,killed,injured,summary,source_url,added`), never with names.
  `type` is one of: Fatal shooting, Non-fatal shooting, Killing by other means, Police shooting.
  `incident_id` = YEAR-STATECODE-SNNNN (e.g. 2026-TX-S0001).
* every candidate gets a decision in the review file:
  `{candidate_id: {"decision": "confirmed|duplicate|rejected", "incident_id"?, "reason"?, "at"}}`.

`data/shootings.json` summarizes the log for the site. It is a sample of news coverage, not a full count.

## United Kingdom (collect_uk.py -> data/gb/)

First country outside the U.S. `data/countries.json` lists the countries (for the future "choose your
country" home page), where each one's files live, and its local terms (999/101, stop and search, etc.).
U.S. files stay in `data/`; each new country gets its own folder (`data/gb/`, later `data/ca/`, ...).

- Source: data.police.uk (43 forces of England and Wales, British Transport Police, Police Service of
  Northern Ireland; Open Government Licence). Monthly, about two months behind. The collector checks
  `api/crimes-street-dates` daily and reads the monthly archive (`data/archive/latest.zip`) only when a new
  month appears, fetching just the files it needs with HTTP range requests (it downloads the whole archive
  if range requests fail). `UK_FORCE=1` rebuilds anyway.
- `crimes.json`: crimes by city, force and nation; anti-social behaviour kept separate (it is not a crime).
  Cities are council areas matched on the LSOA name ("Birmingham 045B"); London = Metropolitan + City of
  London forces, by borough; Northern Ireland as a whole.
- `outcomes.json`: outcomes recorded in the month (charged, court results and sentences, out-of-court,
  no suspect identified...), conviction rate, and prison sentences by crime type where the crime is in the
  last 13 months.
- `stops.json`: stop and search by force (whole force area), power used, object, result, arrest and find
  rates. Ethnicity is not read. PSNI does not publish stop and search here.
- `999.json` (not collected yet: police.uk answers GitHub with HTTP 403): 999 answering times by force, from
  the CSV linked on the "999 data performance" page. The parser prints the CSV header in the log; if
  police.uk changes the layout, adjust `collect_999`.
- Page block: `site/uk_block.html` (paste into a Squarespace code block).
- Scotland (Police Scotland / Scottish Government statistics) is not covered yet.
