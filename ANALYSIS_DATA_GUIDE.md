# USD/JPY OHLC storage and analysis guide

## Current live analysis (single MCP request, 2026-11-05)

**The canonical interactive entrypoint is `USDJPY Market Data.get_usdjpy_analysis`.**

One call performs all of the following **synchronously**:

1. Read cached GitHub candles and obtain the latest *confirmed* 1-minute OHLC from Twelve Data only when needed; fail closed if the newest confirmed minute is stale.
2. Form 5-minute and 15-minute candles and retrieve extended GitHub 1-hour archives, deriving 4-hour candles; read saved daily OHLC.
3. Use the **Cloudflare Service Binding** `PYTHON_ANALYZER` to privately invoke Worker `usdjpy-python-engine`. This runs the **unchanged canonical** `analyze_usdjpy.py` deterministic `evaluate` function on the same latest confirmed 1-minute OHLC in the request.
4. Verify the Python result's last-confirmed 1-minute timestamp and close exactly match the price just fetched. If Python computation, freshness or equality checks fail, return an error rather than an old GitHub Python snapshot.
5. Return all six OHLC timeframes, `analysis` / `python_analysis_snapshot`, and `analysis_integration` with `python_snapshot_source=PYTHON_WORKER_INLINE`, `full_python_engine_recomputed_for_current_1min=true`, `python_snapshot_lag_in_candles=0`, and `single_mcp_call_completed=true`.

**There is no GitHub Actions invocation or request-file update in the interactive analysis path.** `control/live_analysis_request.json` and `analyze-live.yml` remain legacy paths; do not use them for ordinary interactive analysis.

The Python worker is private (`workers_dev=false`) and reachable via service binding only. Its source is in `cloudflare-python/analysis_core.py` and `cloudflare-python/worker.py`; `.github/workflows/deploy-python-worker.yml` deploys the canonical `analyze_usdjpy.py` copied from the repository root.

The assistant must still **choose to invoke the tool** in a normal chat. Project instructions and task prompts make it the primary entrypoint but cannot force the ChatGPT host to invoke any plugin. Once invoked, however, the entire acquisition/analysis sequence is program-controlled.

This repository separates **archival coverage** from **the minimum data needed for a normal analysis**.

## Acquisition

- `.github/workflows/update.yml`: **hourly archival collection at minute 11 (UTC/JST)** plus on-demand refresh using a push to `control/refresh_request.json`; optional `workflow_dispatch`. Both modes use `fetch_usdjpy.py` to merge/deduplicate new candles into historical files. Reading a GitHub file (`GET`/`fetch_file`) does **not** trigger Actions.
- `fetch_usdjpy.py`: Twelve Data collector. Minute series every actual run, hourly series when at least 1 hour old, exchange-calendar daily series once every 24 hours. Data calls and GitHub file reads are distinct.
- A new `request_id` in `control/refresh_request.json` triggers `push`. Verify the same `refresh_request_id`, `event=push`, `fetch_outcome=success` in `data/workflow_status.json`, and confirm `fetched_at` and newest `datetime` in `data/usdjpy_1min.json` advanced. A submitted request alone does not confirm freshness.

## Files and coverage

| Data | Recent view | Archive index | Archive partitions | Retention |
| --- | --- | --- | --- | --- |
| 1 minute | `data/usdjpy_1min.json` (up to 1500 bars) | `data/history_1min_index.json` | `data/history_1min/YYYY-MM-DD.json` | 10 calendar days |
| 1 hour | `data/usdjpy_1h.json` (up to 200 bars) | `data/history_1h_index.json` | `data/history_1h/YYYY-MM.json` | 370 calendar days |
| Daily | `data/usdjpy_1day.json` (up to 200 bars) | `data/history_1day_index.json` | `data/history_1day/YYYY.json` | 3653 calendar days |

The year/month/day retention is a target ceiling, **not a promise that every hour or day is available**. Read `actual_oldest`, `actual_newest`, `total_bars` and the partitions before claiming coverage. Archive bootstrap state, API errors, and retries appear in `data/archive_state.json`.

Hourly bars are stored in **Asia/Tokyo**. Daily bars retain **Twelve Data exchange-day labels**; do not assume they are New York 17:00 close bars. Avoid combining the two calendars without reconciliation.

## Mandatory on-demand freshness gate (all interactive USD/JPY analyses)

1. Read `data/usdjpy_1min.json` to establish the last completed minute candle and `fetched_at`. A normal read does not request new Twelve Data observations.
2. If the requested time window extends beyond the current dataset (or if the newest candle is more than 10 minutes older than the analysis time), fetch `control/refresh_request.json`, then update it with its current blob SHA and a unique `request_id`. This push starts the data acquisition workflow. **Do not stop after the first fetch or report stale bars as current.**
3. Re-read `data/workflow_status.json` until `latest.event=push`, `latest.refresh_request_id` matches the submitted id, and `fetch_outcome=success` and `job_status_before_publish=success`. Then re-read `data/usdjpy_1min.json` and confirm that `fetched_at` and newest candle advanced and the candle range covers the question. If workflow execution is delayed/failed, explicitly state its state; do not claim refresh success based on the request commit alone.
4. Before answering, recheck the newest bar against the question time. When data remain stale, state the precise missing range rather than constructing a current price narrative from stale information.
5. Do not issue repeated refresh requests for one user question while an existing request is in flight.

**Why both modes exist:** Scheduled hourly runs preserve minute/hour/day archives even when there are no ChatGPT questions. Question-time push runs fill the gap since the most recent scheduled run. Both write to the same deduplicated history. The 09:00 ChatGPT analysis must trigger/verify its own refresh when data are stale; the scheduled cadence alone cannot guarantee fresh data.

## Analysis reading order

1. **Every question about near-term USD/JPY**: fetch newest minute JSON, examine `fetched_at` and last completed candle. Trigger on-demand refresh when more than 10 minutes stale **or when the question requests later candles**; never substitute third-party pivots for missing candles.
2. **Classify context**: read 200 recent hourly candles, supplement previous monthly hourly partitions if structural S/Rs or range breakout require it. Construct 4-hour bars from hourly if needed.
3. **Ranging market**: use recent 1-min and corresponding daily minute archive as needed to assemble 5/15-min candles; identify repeated reversals, middle, limits, breadth, and breakout/retest.
4. **Trending market**: focus 1h/4h structure, major swing highs/lows, overlapping S/R, momentum; widen hourly lookback toward 1 year if major levels are breached.
5. **Historical policy, election, or crisis events**: first fetch `data/history_1day_index.json`, then only the relevant `data/history_1day/YYYY.json` files and event timestamps. Daily history is **not read routinely** for every short-horizon question.
6. **Market news / indicators**: verify exact JST/ET timestamps and relate confirmed price reactions; state separate 3h / 24h / 72h projections only when requested and supported by OHLC.
7. **Decision**: identify trade setup, available upside to first resistance, invalidation, and no-trade conditions. Do not force trades in trends or ranges.

No single timeframe establishes support/resistance purely by high/low extremes. Confirm independent reactions, retests, and higher timeframe relevance.

## Maintenance and audit

- `data/workflow_status.json` contains per-run `event`, `fetch_outcome`, and request id. `data/workflow_runs_audit.json` audits GitHub Actions execution history.
- Scheduled GitHub jobs may be delayed/skipped, and on-demand Actions jobs may be delayed or fail. A successful update never guarantees freshness for subsequent questions.
- Archives are merged/deduplicated by timestamp, and old partitions are trimmed as they exceed the retention horizon.
- The daily archive is initially fetched once and is supplemented by a small number of recent confirmed daily candles at most once per 24 hours. Old years are not re-fetched.
- `data/usdjpy_1day.json` is a compact, backward-compatible 200-bar view, not the historical source of truth.

## Scheduled report delivery handoff

After selecting the price bands for a scheduled report, write the JSON object
with keys `delivery` and `displayed_bands` to
`control/report_deliveries/YYYY-MM-DD-<profile>.json` on `main`. The profile is
`06`, `0830`, or `1330`, and the date is the fetch date in JST. Copy the
`delivery` section's `data` object from the same MCP response verbatim.
Record each displayed band as `{"side":"support","low":160.1,"high":160.15}`
with its actual values and side. The automation needs GitHub create-file access.
If the file exists, read it and accept only the identical delivery and bands.
Verify the saved file before marking the report handoff complete. An existing
file with different content is a delivery conflict. Preserve it and report
the conflict.

The GitHub workflow validates the delivery, writes the audit and adopted report
to `data/report_snapshots/YYYY-MM-DD/delivered-<profile>.json`, and never calls
the market API. The next slot can also read the delivery file while archival
is pending. An archive failure remains visible in GitHub Actions and can be
retried using the delivery key. The legacy schedule uses its existing capture
path until the scheduled task is migrated and the new path is verified.
