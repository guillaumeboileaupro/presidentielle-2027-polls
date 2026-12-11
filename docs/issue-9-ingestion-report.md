# Issue #9 — ingestion incident report (2026-12-11)

## Root cause

`pd.read_html` flattens the multi-row header of each French Wikipedia polling table into several CSV rows. The other rows are named `Unnamed: N_level_M`. Candidate names sit on row 0 in the first-round tables and on row 1 in the second-round tables. The raw parsers read a fixed row (`excel_parser.py`, `_parse_first_round_raw_wikipedia_table` and `_parse_second_round_raw_wikipedia_table`):

| Reported symptom | Mechanism |
|---|---|
| Candidate series not refreshed | First round: row 1 was read, so 3,758 of 4,399 rows were named `Unnamed: N_level_1`. Named series stopped at the last poll that put a name inside a cell (2026-09-11). |
| Missing metadata | Same cause: no candidate, so no party (3,866 rows) and no family (3,837 rows). |
| Wrong decimals | With the wrong columns, scenario totals reached 119 %. The decimal reconstruction then divided valid values by 10 to approach 100 (18 rows, for example 12 → 1.2). |
| Refresh seemingly absent | Second round: row 0 is `Unnamed`, so every duel table was rejected. Second-round data stayed frozen at the Excel import (2026-05-21), even though each refresh succeeded. |

The decimal comma itself was already preserved at extraction (`decimal=","`, `thousands=None`, `TABLE_EXTRACTION_VERSION = 2`).

## Changes

- `excel_parser._resolve_column_headers`: for each column, take the first real label across the header rows. Data rows start after the header rows. Row indexes, and therefore `poll_id`, are unchanged.
- Raw Wikipedia values are never rescaled any more (`allow_decimal_reconstruction=False`). A value above 100 gets `parse_status=quarantined`, its estimate is emptied, and its source text stays in `raw_text_context`. An implausible scenario total is only flagged (`scenario_total_aberrant_unchanged`). Reconstruction remains for the legacy Excel workbooks, whose decimals really were lost.
- Second-round duels are named from canonical candidate names (`Jean-Luc Mélenchon / Marine Le Pen`), as in the historical source, so each duel stays one series.
- `drop_rows_superseded_by_raw` is shared by the pipeline and the dashboard:
  - a legacy Excel second-round row is replaced only when the snapshot holds the same poll (institute, fieldwork end date, candidate);
  - older duels that Wikipedia no longer lists (2022–2025, 26 rows) are kept.
- Publication guard (`pipeline.validate_normalized_frame`): unresolved `Unnamed` headers, or percentages outside 0–100, make the refresh fail with `InvalidNormalizedDatasetError`. The previous dataset, the database and `last_success_at` are kept.
- Processed CSVs are written through a temporary file and `os.replace`, so a concurrent reader never sees a partial file.
- Explicit aliases: `Villepin` → `Dominique de Villepin`, and `OpinonWay` (a typo in the source) → `OpinionWay`.

## Before / after on real data

The full offline pipeline ran twice, on the committed `wikipedia_2027_polls_normalized_v2.csv` plus the Wikipedia snapshot `20261211T072559Z` (revision 242165916):

| Metric | Before (`main`) | After |
|---|---|---|
| Rows / polls | 4,452 / 359 | 4,747 / 484 |
| First / second round rows | 4,390 / 62 | 4,439 / 308 |
| Latest second-round poll | 2026-05-21 | 2026-12-09 |
| Second-round duels | 11 | 18 |
| Latest point, Le Pen / Mélenchon / Philippe series | 2026-09-11 | 2026-12-09 |
| `Unnamed` candidates | 3,758 | 0 |
| Rows without party | 3,868 | 334 |
| Values rescaled | 18 | 0 |
| First-round scenario totals within 95–103 % | 289 / 327 (max 119 %) | 329 / 329 (98–102 %) |
| Poll/scenario/candidate keys with more than one value | 0 | 0 |
| Two successive refreshes, dataset SHA-256 | identical | identical (`6369501c…`) |

The repeated keys (149 pairs) are `technical_duplicate` rows without a value. Each one keeps a repeated HTML `colspan` cell for traceability.

## Not done or not verified

- Rows still without a party (334): 228 are untested `Autres` cells. The rest are candidates for whom the source gives no party (Riner, Polony, Bouamrane…), or for whom the vocabulary deliberately sets none (Ruffin). No party was invented.
- `commissioner` and `media_partner` are not split from the pollster label (`Ifop pour LCI et Sud Radio`). Pollster labels therefore stay distinct per sponsor.
- The original publications (institute notices) were not reconciled; that needs network access and per-poll sources.
- `generate_wiki_datasets(Path("."))` still writes the root-level CSV and XLSX files into the checkout. Every automatic refresh therefore modifies tracked files.
- The dashboard was not launched. Cache invalidation relies on `dataset_sha256` from `refresh_status.json`, which changes with the published dataset (`dashboard/data_freshness.py`).
