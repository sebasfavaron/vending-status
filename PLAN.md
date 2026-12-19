# vending-status plan

This repo did not previously keep a `PLAN.md`; durable task tracking for this repo lives in
Sebas's global task system (`/home/sebas/work/tasks/`), not here. This file is added now only to
record the T-034 change per that task's own requirement to keep both touched repos' plan docs
current — see `README.md` for the repo's actual day-to-day documentation entry point.

## Corrected report and preview to Sebas (2026-12-19)

- `send_mode=preview` emails the full report only to Sebas (`PREVIEW_RECIPIENT`, enforced in the script and checked
  in the workflow), with no marker artifacts and no Ballbox email log. `corrected=true` adds "Versión corregida" to
  the subject and a line at the top (`CORRECTION_NOTES`). Used for the corrected November 2026 report: the one sent
  on 2026-12-01 read only Beetwallet and missed Sheraton's QR sales from 2026-11-19.

## Monthly report reads ballbox.app (2026-12-19, BallBoxVending I8)

- The Adidas monthly report read sales from Beetwallet (`data/beetwallet_operations.json`), which is
  no longer used: Sheraton sells with Ballbox's own app since 2026-11-19 and Unicenter since
  December, so the November report went out without those sales.
- Now `scripts/ballbox_sales.py` asks `POST ballbox.app/api/internal/machine-sales` (ballbox PR #294)
  for the Argentina month: both payment paths, counted as in the admin, each sale with the club it was
  made at. Only the lessee's club counts (`ballbox_clubs`, default `Lasaigues`). Same email layout.
- No email without that answer; in Actions a read-only check runs before the attempt marker. The
  workflow no longer fetches Beetwallet. Detail: `README.md` -> "Monthly report in Actions".
- Test purchases of our own app (product named with `prueba`/`fake`/`test`: "Prueba Ballbox",
  "Tubo de pelotas FAKE") are left out of the report and only counted; Beetwallet tests stay in
  `ignored_sales`.
- Depends on the ballbox endpoint being deployed; before that a run fails with `no_sales_data`
  and sends nothing.

## T-034 — Ballbox machine-data export

- Added `scripts/export_ballbox_import.py`: builds a JSON payload from this repo's existing
  local artifacts (OurVend status/inventory snapshots, machine metadata/slot config, Beetwallet
  operations) and POSTs it to Ballbox's authenticated `POST /api/integrations/machine-data/import`
  endpoint. No new live OurVend/Beetwallet fetch was added — this only repackages what other
  scripts here already fetch.
- Reuses this repo's own merged-slot / product-profile inference
  (`scripts/build_ballbox_publish.py::build_merged_slot_maps`/`enrich_inventory_slots`/
  `build_profile_maps`) instead of reimplementing it, so the two stay in sync.
- `idempotencyKey` is a deterministic sha256 of the canonicalized payload content, so re-running
  the exporter with unchanged local data is a safe no-op on the Ballbox side.
- Beetwallet's raw `monto` (whole ARS pesos) is sent as-is (`amount`, not `amountMinor`) — the
  ARS-to-minor-units conversion is owned entirely by Ballbox's ingestion endpoint.
- Full contract: `/home/sebas/work/tasks/T-034/artifacts/INGESTION-CONTRACT-2026-07-13.md`.
- Full operational detail (secrets, first import, schedule, retries, observability, tests):
  `README.md` -> "Ballbox machine-data export (T-034)".
- Verified end-to-end against a real local Ballbox dev server + local Postgres during this task
  (real HTTP POST, replayed twice, confirmed `replayed: true` and zero duplicate rows on the
  second call) — see T-034 task evidence for the captured run.

## Not done in this task

- No recurring schedule/cron was installed for the exporter (documented as a proposal only).
- No production Ballbox secrets were touched; this task only ran against a local Ballbox dev
  instance.
