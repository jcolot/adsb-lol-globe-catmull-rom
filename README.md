# adsb-lol-globe-catmull-rom

Daily pipeline that turns the [adsblol `globe_history`](https://github.com/adsblol/globe_history_2026/releases)
ADS-B trace dump into compact, smooth per-airport flight tracks for a browser 3-D
viewer (THREE.js + [hyparquet](https://github.com/hyparam/hyparquet)).

## What it does

For each aircraft's raw readsb trace it fits a sparse set of **centripetal
Catmull-Rom control points** ("nodes") whose reconstruction — the exact curve the
frontend draws — stays within an **altitude-graduated tolerance** (2 m on the
ground → 150 m at cruise). It then splits each aircraft into flight **legs** and
writes them **hive-partitioned per airport** so the browser fetches only the
airport it's showing.

Result: ~37× smaller than the source, no overshoot, sharp taxi corners (cusps),
stable ground altitude, and no parked-at-gate "scribbles".

It also builds two derived layers over the same day: **H3 traffic-density vector
tiles** (`traffic.pmtiles`) for the world-zoom overview, and a **day bundle** —
about 20 MB of index shipped up front that makes every flight findable by
callsign/registration/hex/route and answers "which flights went through this box, in this
hour?" with **zero further requests**, then one HTTP range read per track drawn.

### Stages

1. **`geometry/fit_spline.py`** — `traces/ → nodes.parquet` + `aircraft.parquet`,
   plus `callsigns.parquet`. Per-second decimation (mean position **and** time),
   stationary-gate snapping, ground-elevation reference, greedy CR-node
   placement.
2. **`bundle/build_legs.py`** — `nodes.parquet → legs/` (per-airport partitions +
   `flights.parquet` index), stamping the callsign from `callsigns.parquet` onto
   each leg, cutting legs at unseen turnarounds, and filling ends the trace never
   saw from the aircraft's adjacent leg or its VRS callsign route
   (`bundle/routes.py`; the `routes` phase fetches VRS as of the data date).
3. **`raster/build_hexes.py`** — `points_legs.parquet → traffic-raster.pmtiles` (H3
   traffic density as a raster overview; `hex_raster.py` renders it). The vector
   hexbin archive is optional and **off by default** — see [docs/h3-tiles.md](docs/h3-tiles.md).
4. **`bundle/build_bundle.py`** — `points_legs.parquet → legs.parquet + cells.bin +
   tracks.bin + meta.json` (the queryable **day bundle** — see [docs/bundle-format.md](docs/bundle-format.md)).
   `verify_bundle.py` is its correctness gate and the reference decoder.

`trace_io.py` holds the shared trace reader, parser and airport-elevation lookup.
`validate_recon.py` is a diagnostic (reconstruction error vs raw), and
`smooth_trace.py` is a standalone Kalman-smoother prototype, not on the pipeline.

### Layout

| directory | holds |
|---|---|
| `geometry/` | trace decoding, smoothing and Catmull-Rom fitting. These four load each other by path, so they stay together |
| `raster/` | `hex_raster.py` and its three consumers — H3 tiles, daily density grids, video |
| `bundle/` | leg partitioning and the day bundle, plus its verifier |
| `overnight/` | timezone/date-offset classification, the daily splice and the reference client |

`airports.csv` and `airport_tz.csv` stay at the repo root: more than one group
reads them. Scripts are run by path (`python3 geometry/fit_spline.py …`) and
resolve their siblings relative to their own file, so there is no package to
install and no `PYTHONPATH` to set.

## Output schema

`legs/airports/airport=<ICAO>/data_0.parquet`, one row per node:

| column | type | notes |
|---|---|---|
| `icao` | string | aircraft hex |
| `t` | int32 | **deciseconds** (0.1 s) — divide by 10 for seconds |
| `lat`, `lon` | int32 | scaled fixed-point |
| `alt` | int32 | feet |
| `on_ground` | bool | |
| `cusp` | bool | **break the spline here** (taxi corner / ground↔air) |
| `leg_id` | string | `{date}_{icao}_{k}` — unique across partitions, not just within one (schema 4+; older days are `{icao}_{k}`) |
| `dep`, `arr`, `reg`, `type`, `flight` | | leg / aircraft metadata; `flight` is the callsign (schema 5+, NULLable) |
| `dep_src`, `arr_src` | string | where `dep`/`arr` came from: `ground`/`air` observed, `chain`/`route` filled, NULL unknown (schema 6+) |
| `base_ts` | int64 | **absolute UTC seconds = `base_ts + t/10`.** `t` alone is relative and not comparable between aircraft |
| `t_off`, `t_on` | int64 | that leg's wheels-off / wheels-on, same units as `t`. Filter time on these, not on the first and last node — the node span includes taxi and ramp |
| `dep_gnd`, `arr_gnd` | bool | false means that end never emitted a surface message, so the airport and the wheels time there are approximations |
| `t_off_est`, `t_off_lo`, `t_off_hi`, `t_on_est`, `t_on_lo`, `t_on_hi` | int64 | **estimated** wheels time at a filled (`chain`/`route`) end of a commercial flight, with its 10–90% band, same units as `t`; NULL elsewhere (schema 7+, [bundle/eta.py](bundle/eta.py)) |

**Frontend:** draw a centripetal Catmull-Rom through consecutive nodes, starting a
new curve at every `cusp` node. The per-leg columns from `base_ts` on are
constant within a leg (the first five cost 1.41% of the file; the estimates are
NULL on most legs); they are there so this one file answers "which
flights were here between two instants" without also fetching the day index —
see [Frontend: all flights at one airport, for a local day](docs/bundle-format.md#frontend-all-flights-at-one-airport-for-a-local-day).

## Run locally

```bash
pip install -r requirements.txt
python3 geometry/fit_spline.py path/to/traces --ground-elevation \
    --parquet nodes --tol-ground 2 --tol-cruise 150 --corner 35
python3 bundle/build_legs.py --traces nodes/nodes.parquet \
    --meta nodes/aircraft.parquet --callsigns nodes/callsigns.parquet \
    --out-dir out/legs
python3 raster/build_hexes.py --points out/legs/points_legs.parquet \
    --out out/legs/traffic.pmtiles
python3 bundle/build_bundle.py --points out/legs/points_legs.parquet \
    --meta nodes/aircraft.parquet --out-dir out/legs
python3 bundle/verify_bundle.py --bundle out/legs \
    --points out/legs/points_legs.parquet --meta nodes/aircraft.parquet
```

`build_hexes.py` needs [tippecanoe](https://github.com/felt/tippecanoe) ≥ 2.17 on
`PATH` (`brew install tippecanoe`) and installs DuckDB's `h3` **community**
extension on first run, so that step needs network access. `--no-tiles` stops
after the per-resolution `.geojsonl` files if you only want the aggregation.

`run_pipeline.sh` does the whole daily job end-to-end (resolve latest release →
stream-extract → fit → routes → legs → hexes → bundle → upload to R2). It streams the ~4 GB split-tar
download straight into `tar`, so peak disk is just the ~2.9 GB extracted tree.

## Documentation

The design notes, format specs and ops guides live in [`docs/`](docs/):

| document | what it covers |
|---|---|
| [H3 traffic-density tiles](docs/h3-tiles.md) | why the overview draws a raster and not hexagons, what a hexagon means, zoom ↔ resolution, feature properties |
| [Animating a span of days](docs/video.md) | the daily density grid, the four corrections it needs, backfilling with `build_grid.py`, rendering on Actions, region framing, coverage gaps |
| [The day bundle](docs/bundle-format.md) | byte layout of `legs.parquet`, `cells.bin`, `tracks.bin` and the res-0 directory, plus the two frontend query recipes |
| [Cell query brief](docs/frontend-cell-query.md) | worked frontend implementation of "which planes crossed this H3 cell between T0 and T1?" |
| [Overnight classification](docs/overnight.md) | the date-offset question, why the margin matters more than the block time, `airport_tz.csv`, the daily splice, BTS validation, the published artifacts |
| [Daily automation](docs/deployment.md) | the GitHub Actions schedule, configuration, R2 read URLs and CORS |

## License

**Code** — the scripts and docs in this repository are licensed under the
[Apache License 2.0](LICENSE). See [NOTICE](NOTICE).

**Data** — everything the pipeline publishes (the per-airport leg partitions,
the `flights.parquet` index, the day bundle, the traffic tiles and grids, the
overnight artifacts, and the `data-<date>` GitHub releases) is derived from the
[adsb.lol `globe_history`](https://github.com/adsblol/globe_history_2026)
dataset, which is licensed under the
[Open Database License (ODbL) v1.0](https://opendatacommons.org/licenses/odbl/1-0/).
Those outputs are a derivative database and are likewise made available under
the ODbL v1.0. Any public use of them, including maps and videos drawn from
them, must keep this attribution:

> Contains information from [adsb.lol](https://adsb.lol), which is made
> available here under the
> [Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/1-0/).

The other inputs:

| input | source | license |
|---|---|---|
| ADS-B traces | [adsb.lol `globe_history`](https://github.com/adsblol/globe_history_2026) | ODbL v1.0 |
| `airports.csv` | [OurAirports](https://ourairports.com/data/) | Public domain |
| `airport_tz.csv` | generated from `airports.csv` with [timezonefinder](https://github.com/jannikmi/timezonefinder), whose polygons come from [timezone-boundary-builder](https://github.com/evansiroky/timezone-boundary-builder) | ODbL v1.0 |
| callsign routes (`routes` phase) | [VRS standing-data](https://github.com/vradarserver/standing-data) | CC0 1.0 |
| `geo/coastline.json`, `geo/borders.json` | [Natural Earth](https://www.naturalearthdata.com/) | Public domain |
