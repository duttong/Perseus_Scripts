# PRS (Perseus) Scripts

Tooling for the **Perseus (PRS)** GC-MS system — PR1 and PR2 — that exports
chromatograph data from GCwerks and loads it into the HATS next-generation
MySQL database.

PR1 is `inst_num = 58`; PR2 is `inst_num = 238`. The loader chooses the
instrument number by analysis timestamp (PR2 begins on 2026-04-23). The PR1
analyte list is currently shared by the PRS system.

## Files

| File | Role |
|---|---|
| `pr1_export.py` | Calls `gcexport` (one process per analyte) to dump GCwerks chromatograph data to CSV files in `/hats/gc/pr1/results/`. Defines `PRS_base` (DB connection, site/standard/analyte lookups) and `PRS_GCwerks_Export`. Backward-compatible `PR1_*` aliases remain. |
| `pr1_gcwerks2db.py` | Reads the exported CSVs and upserts into `hats.analysis`, `hats.raw_data`, `hats.ancillary_data`, and `hats.flags_internal`. Also reads PFP logs from `/data/Perseus-1/logs/pfp.log/`. |
| `pr1db-gui.py` | PyQt5 GUI wrapping the above — pick analytes, pick a date range, run export + DB update, and receive live status/progress without freezing the window. |
| `prs_lowess.py` | DataQC's Lowess smoothing of the reference standards (Matlab `mslowess`, order 1, Gaussian kernel, S0-S5 spans), a read-only copy of `prs_fetch_blank_corrected_standards`, and `validate`, which compares a recompute with `hats.interp_std_response`. |
| `prs_recalc.py` | DataQC's Recalc (`recalc_v6.m`) in Python: fetch procedure, Lowess into `hats.interp_std_response`, short-segment S-tag changes, then `callProcForPeriod('prs_calc_mole_fractions')`, widened to the samples next to standards outside the period whose smoothing changed (a segment is written whole). A compound's first standard with no S tag gets its segment's tag (`carry_in_tags()`; DataQC leaves it unsmoothed). Report only without `-i`. Writes hold the MySQL lock `hats.prs_recalc` (`recalc_period()`, also called by the lds page's Recalc now). |
| `prs_tags.py` | DataQC's tagging rules for `hats.flags_internal` (tag list from `ccgg.tag_view`, one interpolation tag per point, `prs_calibrations_update` for tagged tank runs; `panel()`: the web page's compact tag rows, R/I paired, with short names; `new_segment()`: S tags on every compound at once, each its usual span; `apply_measured()`: Copy Tags, on the compounds each analysis measured). Used by itxbin's `logos_data_service.py` (the lds Data view). |

## Key constants

- GCwerks data: `/data/Perseus-1`
- Export output: `/hats/gc/pr1/results/`
- `gcexport` binary: `/hats/gc/gcwerks-3/bin/gcexport`
- Earliest usable PR1 data: **2015-06-01** (`pr1_start_date` in `PRS_db`)
- DB connection: `db_conn.HATS_ng()` from `/ccg/src/db/db_utils/db_conn.py`

## Usage

Export GCwerks data to CSV:

```bash
./pr1_export.py             # all molecules from 2201 (Jan 2022)
./pr1_export.py 2406        # all molecules from June 2024
./pr1_export.py 2406 -m "CFC11,CFC12,N2O"
./pr1_export.py --list      # list valid molecule names
./pr1_export.py 2609 -e 2610                 # September and October 2026 only (gcexport -maxdate)
```

Load CSVs into the HATS DB (see `pr1_gcwerks2db.py --help`):

```bash
./pr1_gcwerks2db.py 2609                     # from September 2026 to the newest data
./pr1_gcwerks2db.py 2609 -e 2610             # September and October 2026 only
./pr1_gcwerks2db.py '2026-10-01 06:00' -e '2026-10-03 18:00' -x   # export and load an exact window
```

Dates are YYMM, YYYYMMDD, YYYY-MM-DD or 'YYYY-MM-DD HH:MM' (`PRS_base.parse_when`). An end is
inclusive at the precision given: `2610` runs through 2026-10-31 23:59:59. Without `-e` both tools run
to the newest data, and the loader drops a trailing unfinished chromatogram (no area or height); with an
end it keeps every row in the range. itxbin's `prs_ingest.py` (the LOGOS Load page's PRS jobs) passes
its range this way.

## Processing (being built: PRS still runs on DataQC)

DataQC is the Matlab tool (github duttong/dataQC-v_105). These scripts redo its tagging, Lowess and Recalc
for the LOGOS web Data view, writing the same live tables.

```bash
./prs_lowess.py validate --inst 238 -s 2611 -e 2612     # Python Lowess vs the stored values, by S segment
./prs_recalc.py                                          # report only: what a recalc of last month would change
./prs_recalc.py --inst 238 -p 29 -s 2611 -e 2611 -i      # recalc PR2 CFC-11, November 2026 (writes)
./prs_tags.py list                                       # the tags offered, by section
```

`mslowess` as DataQC calls it is a straight-line fit through the span's nearest standards in time, weighted
`exp(-8 (d/h)^2)` (h = the farthest of them), no robust iterations; S0 = no smoothing. It matches the stored
values to ~1e-11 except where two standards are equally far from a point (evenly spaced runs), where Matlab's
datenum rounding picks and the values differ by up to ~1e-6 (relative).

GUI front-end (requires `$DISPLAY`):

```bash
./pr1db-gui.py
```

## History

These scripts previously lived in `duttong/itxbin` under `pr1/`; that
subdirectory was untracked from itxbin in commit `3a8eaad` and now lives
here as a standalone repo. Use this repo for all PRS-specific changes.
