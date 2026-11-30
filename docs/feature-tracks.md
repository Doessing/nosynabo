# Feature tracks (working names)

This file defines stable feature names so we can refer to the same scope in PRs,
issues, and chat without ambiguity.

## F1 - Kortkildevaelger + matrikeloverlay

Short name: `mapstack`

Scope:
- Multiple selectable basemaps in the Leaflet UI (OSM + optional alternatives).
- Draw all matrikler found via a lookup as polygon overlays on the map.
- Keep overlays tied to result entries (color/grouping, show/hide, cleanup on remove).

Why:
- Makes the existing hierarchical matrikel search visible and easy to understand.
- Creates a clear differentiator: visualizing all related matrikler at once.

## F1.5 - Energidata via BFE

Short name: `energi-bfe`

Scope:
- Add energy report enrichment (energimaerke) keyed by `bfeNummer`.
- Present results in a dedicated card/section with links and key metadata.

Notes:
- Treated as a separate feature from F1.
- Prefer stable/official data interfaces over fragile HTML scraping.

## F1.6 - Matrikel-first map clicks (MERGED #15)

Short name: `matrikel-click`

Scope:
- Map clicks resolve via the matrikel under the cursor (`/api/click` -> Matriklen, formerly DAWA
  `jordstykker/reverse`) instead of the legacy 500m haversine reverse-geocoder.
  Eliminates the case where a click on parcel A returned an address on
  neighbouring parcel B.
- New `/api/lookup-matrikel` drives tingbog lookup directly from
  `(matrikelnr, ejerlavskode)`, with two fallbacks:
  - SFE fallback: walk sibling parcels sharing `sfeejendomsnr` when the
    clicked parcel has no own adgangsadresse (mark/skov/faelleslod).
  - OIS deeplink card for genuine BFE-isolerede matrikler (fx 37b Magleby,
    3v Skovbølling) where tinglysningens offentlige REST is structurally
    unreachable.
- Andelsbolig enrichment on click: when a forening-tingbog comes back, the
  click coordinates are reverse-geocoded to the nearest adgangsadresse on
  the parcel and andelsoeg is queried for that specific dwelling. Restores
  per-flat lookup parity with the address flow.
- Boligsiden sales-history is fetched on click as well, mirroring the
  address flow.
- Robusthed: transient tinglysning-fejl (connection reset / 5xx) overflades
  som 502/504 saa frontend's eksisterende auto-retry + "Proev igen"-knap
  aktiveres - tidligere blev de fejltolket som "matrikel uden tingbog".
  `_get_json` nulstiller cached ALTCHA-token paa ConnectionError foer retry.

Address flow (typed search) is unchanged.

## F1.7 - GPS locate + grundareal + sales-table overflow

Short name: `gps-grundareal`

Scope:
- Add a GPS locate button in the search row that resolves the user's current
  position via `/api/reverse` and performs a normal address lookup.
- Add inline user feedback for geolocation states (locating, permission
  denied, timeout, no nearby address) and loading state on the GPS button.
- Enrich tingbog responses with parcel area:
  - `matrikler[].areal_m2` from Matriklen (formerly DAWA `jordstykker`)
  - aggregate `grundareal_m2` only when all matrikler have known area (no
    partial totals presented as exact).
- UI rendering:
  - show `Grundareal` in the valuation card when available
  - show matrikel area in the matrikler table
- Fix mobile horizontal overflow in sales-history tables for large
  multi-million prices by moving currency unit to header and tightening
  responsive table behavior.

## F2 - Historiske ejere (auth bridge)

Short name: `owner-history`

Scope:
- Investigate and (later) integrate historical owner/conveyance data from
  authenticated tinglysning endpoints.

Current findings:
- `rest/ejdhistoriskadkomst/uuid/<uuid>` is MitID-gated.
- Anonymous `unsecrest` access does not expose historical owners.
- UUIDs are stable across `unsecrest` and `rest`, enabling a future bridge flow.

## F2 colors - Design system + self-hosted font

Short name: `colors-f2` (MERGED #13)

Scope:
- Introduce CSS custom-property design tokens with two themes:
  Copper Slate (light) and Slate Dusk (dark).
- Replace ad-hoc inline color/background styles with semantic helper classes.
- Self-host Inter variable font (woff2 upright + italic) - no Google Fonts in prod.
- Subtle in-palette special card variants for Andelsbolig and paraplyejendom.

Follow-up: `cleanup-f2-followup` (PR #14)
- Remove dead CSS, replace remaining inline styles, tighten dark muted contrast.
- XSS hardening: escape creditor names in mortgage rendering.
- Autocomplete: lower threshold (3 to 2 chars), shorter debounce, vejnavn
  refinement flow, race-safety via AbortController + sequence-id,
  stale-keep-alive retry on DAWA, Cache-Control on /api/autocomplete.

## Future request - Luftfoto/satellit basemap

Short name: `aerial-basemap`

Scope:
- Add one or more aerial/satellite basemap options to mapstack when we have a
  stable source and acceptable terms.

Notes:
- Requested while finalizing F1 mapstack.
- Keep current F1 baseline at two options: `Standard kort` and
  `Topografisk kort`.

## dawa-to-datafordeler (2026-10)

DAWA shut down 2026-10-01 (`410 Gone`). Search box -> Dataforsyningen gsearch v2;
addresses, matrikler, areas, polygons, map click and GPS -> Datafordeler GraphQL
(DAR + MAT) via `dafo.py`. Browser API contract unchanged. Decisions and
long-term TODOs: `docs/dawa-migration-plan.md` sections 9-10.

## lejlighedsfix (2026-10)

Ejerlejligheder have their own tingbog in ejendomsoeg, but `lookup_address`
took the first hit (a random flat in the building). It now picks the hit
whose etage/dør matches the resolved address, else the main property.
Autocomplete falls back to gsearch `adresse` when `husnummer` has no match,
so `Vej 29, 1` suggests the flats. Regression: Nygårdsvej 29 (1. 5 + hoved).

## gsearch-shutdown (2026-11)

Dataforsyningen shut gsearch down 2026-11-26 (replacement Bifrost needs the new
Dataforsyningen login/keys from 2026-11-30). `dafo.gsearch()` now does a
case-tolerant `startsWith` search on DAR GraphQL (`DAR_NavngivenVej` +
`DAR_NavngivenVejPostnummer`, `DAR_Husnummer`, `DAR_Adresse`) with the same
result shape; trailing words filter on postnr/town/etage/dør.

## perf-baseline / dst-store (2026-11)

Baseline (10 regression cases, cold caches, local): p50 9.4 s, 98% network wait,
1.9% CPU. 89% of cold time was DST statbank: historical months take ~9-11 s per
query on DST's side, and the old cache keyed on the exact 6-month window, so
almost every new loan date missed it.

Fix (`dst-store`): full DNRNURI history kept in memory + `data/dst_rates.json`
(~38 KB, path via `NOSYNABO_DST_FILE`). Daily check of DST `tableinfo.updated`;
on change, or when the file is missing/unreadable, the whole table is
re-downloaded (~9 s, background thread). Re-downloading the whole table covers
Nationalbanken's revision policy (last 2 months every release, all history
possible in May/September). Result: cold p50 583 ms, max 1.1 s. Side effect:
very recent loans now get an estimate from the published months instead of
`unknown` (DST used to answer 400 for unpublished months).

Remaining improvement points (cold path, after dst-store):
- Datafordeler GraphQL: 84 calls / 10 lookups = 45% of cold time. Batch or
  parallelise (resolve + matrikel-area enrichment).
- ALTCHA solve: 1.27 MH/s in Python, mean 123 ms / worst 237 ms per new TL
  session, 21% of cold time and the only CPU hotspot. Candidate for the Rust
  mini-POC (PyO3, one function) - measure with the same harness.
- Run independent upstreams (tinglysning, Boligsiden, Datafordeler) in parallel
  instead of sequentially.
- `annotate_loan_types` still ~57 ms/lookup wall (not DST) - find which upstream.
- Warm path (p50 35 ms) is tinglysning `ejendomsoeg/soeg`, uncached - nothing for
  Rust to win there.

## trace (2026-11, dev only)

Per-request step timing for `/api/*` (`tracing.py`), on by default when
`NOSYNABO_ENV=dev` (`NOSYNABO_TRACE=1/0` overrides). Each request gets a
`Server-Timing` header (DevTools -> Network -> Timing) and one JSON line in
`data/traces.jsonl` (20 MB rotation, `NOSYNABO_TRACE_FILE`). No addresses,
names or IPs are stored: `user` is the self-set tag from `?trace_tag=<name>`
(cookie `nosy_trace`, `[a-z0-9-]{1,32}`) or `anon-<hash>` of IP + User-Agent with
an in-memory salt rotated daily. Report: `python3 tools/trace_report.py
[--user mig | --exclude mig] [--path /api/lookup] [--since YYYY-MM-DD]`.
Before enabling on prod: mention it in the privacy text.

## progressive (2026-11)

Results render in stages instead of waiting for tinglysning: a basis card
(address, the address' own matrikel, grundareal, BFE) from `/api/resolve` or
`/api/click` (~0.2-0.7 s), Boligsiden started in parallel (boligareal
`living_area_m2`, "Til salg", salgshistorik), then the tingbog cards. Card
order: matrikler, vurdering, ejere, salgshistorik, hæftelser, servitutter.
Map click: `/api/click` picks the DAR adgangsadresse nearest the click (own
parcel, else SFE siblings) and returns it as `adresse`. The UI shows it,
starts Boligsiden on it and passes it as `adgang` to `/api/lookup-matrikel`,
which tries it first in tinglysning and returns `opslag_adresse`. If that
differs (e.g. 12B is a second house whose tingbog lives under 12A), the label
switches and Boligsiden is re-fetched; stale responses are dropped, so label,
Boligsiden and tingbog always refer to the same address. Also fixed: click
candidates were tried alphabetically, and `items[0]` gave a random flat's
tingbog in ejerlejlighed buildings (now `_pick_item` -> main property).
