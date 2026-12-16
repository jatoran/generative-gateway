# External OpenRouter Usage

## What it is

External usage is a cost-only estimate of account spending that the gateway cannot attribute to its own requests.
The dashboard displays it as `External usage (estimated)` alongside project costs.
The reserved dashboard filter ID is `__external_openrouter__`; it is not a row in `projects` or `usage_events`.

The estimate can include outside applications, lost gateway records, and differences in locally estimated gateway charges.
It does not identify which external application spent the credits.

## Accounting invariants

- Reconcile each distinct OpenRouter account separately using the opaque account identity already used by the credit panel.
- Calculate the signed difference between the increase in `total_usage` and gateway charges committed between consecutive snapshots.
- Credit purchases change `total_credits` and never enter spending calculations.
- Subtract charges from every mapped key on that account, including caller-supplied keys and previously rotated keys.
- The first valid snapshot establishes the baseline; lifetime provider usage before that snapshot is excluded.
- Negative differences reduce the newest preceding external allocations, then carry forward until absorbed by subsequent positive differences.
- Never clamp each interval independently and accumulate the positive results.
- A decreasing provider usage counter creates a recorded adjustment and a new reconciliation epoch.
  Refunds and resets cannot be distinguished from the counter alone, so the crossing interval is excluded and previous allocations are preserved.
  Adjustments are exposed for inspection and do not silently become negative external consumption or modify project charges.
- Reconciliation changes neither request counts, tokens, latency, budgets, nor the ordinary project ledger.
- Monetary calculations use integer billionths of a dollar.
  Provider-reported request charges retain their precision even when API responses round them.
  Explicit zero provider costs remain zero.

## Persistence and identity

| Table | Purpose |
|---|---|
| `billing_keys` | SHA-256 credential fingerprint to opaque account identity; no credentials |
| `billing_charges` | Cost-only copy of live OpenRouter charges, inserted atomically with the request row |
| `billing_accounts` | Baseline, collector status, epoch, and signed outstanding discrepancy |
| `billing_snapshots` | Purchased/consumed counters, observation time, and committed charge cursor |
| `billing_intervals` | Provider/gateway differences and revisable external allocations |
| `billing_activity_checks` | Optional daily provider activity comparison |

Snapshot charge cursors avoid losing a request whose timestamp precedes a snapshot but whose database commit follows it.
Fingerprint mapping can resolve after a request finishes; registering a new key recalculates affected account allocations from durable charge cursors.
The billing tables are outside `RETENTION_DAYS`, so purging detailed request records cannot turn gateway spending into external usage.
Ordinary gateway records also store `provider_key_fingerprint` and `cost_source` for diagnosis.

The HTTP request context carries the paying credential through streaming tasks.
Only its fingerprint reaches persistent storage.
Unknown caller credentials enter a bounded in-memory queue for `/key` lookup, expire after 15 minutes, and can be retried when the caller next uses them.
The queue holds at most 256 credentials and resolves at most 16 per collection cycle with four concurrent requests and a ten-second timeout each.
Unresolved gateway charges remain visible as an attribution warning; they are never assigned to an arbitrary account.

## Collection and failure handling

Live mode starts the collector independently of the dashboard.
It requests a credit snapshot every 60 seconds, using the existing credit cache, and cancels cleanly on application shutdown.
Cached, out-of-order, and closely overlapping observations cannot book the same interval twice.
Shared-account keys produce one account snapshot per collection cycle.

The collector preserves the last successful snapshot when a provider call fails.
An observation more than five minutes old is stale.
Intervals longer than five minutes are collection gaps: their total can be estimated, but their hourly timing is unknown.
Normal intervals are divided proportionally at UTC hour boundaries; this is an estimate within the polling interval.
The frontend converts UTC hours to Central time using the dashboard's existing DST-aware conversion.

Whole collection gaps inside a selected range contribute to Total Cost and are explicitly excluded from the time chart.
A gap only partially overlapping the range is disclosed and excluded from that range's total.
Recent estimates are provisional, and later gateway charges can revise older allocations too.

Once per UTC day, the collector requests `/activity` and compares the last seven completed UTC days against collected provider-counter changes where continuous coverage exists.
BYOK inference charged outside OpenRouter's credit pool is excluded.
A difference exceeding one cent and one percent is surfaced in the dashboard.
This is a validation check, not a historical backfill or a replacement for hourly observations.
If the configured credential lacks activity access, its error is recorded and counter collection continues.
Daily data cannot reconstruct Central-time hourly history.

To enable activity access separately from model credentials, configure `OPENROUTER_MANAGEMENT_KEY` for the default account and `OPENROUTER_MANAGEMENT_KEY_<ACCOUNT>` for named accounts, such as `OPENROUTER_MANAGEMENT_KEY_WORK`.
Account names are uppercased with hyphens replaced by underscores; `OPENROUTER_MANAGEMENT_KEY_DEFAULT` takes precedence over the unsuffixed setting.
Each management key must belong to its named account.
The default management key is never applied to another account, and management credentials are never used for inference.
If no management key is configured, the activity check tries the account's existing key.
Checks run once per UTC day, so newly configured credentials take effect on the next daily check after restart.

Structured events cover collector startup/shutdown, baselines, snapshots, signed differences, key discovery, counter adjustments, optional activity checks, and failures.
They use the existing durable rotating `logs/gateway.jsonl` sink and its configured retention.

## API and dashboard

`GET /v1/usage/external?from=2026-10-01&to=2026-10-31` returns:

- `usd`: external estimate for covered portions of the selected range.
- `hours`: UTC `{hour, usd}` buckets with known approximate timing.
- `unallocated_usd`, `gaps`: known spending with unknown timing and partial-range coverage flags.
- `accounts`: per-account estimates, baseline, last observation, stale/error state, estimated gateway costs, and signed pending discrepancies.
- `adjustments`: counter decreases excluded from external consumption.
- `unresolved_gateway_usd`, `unresolved_gateway_count`: charges awaiting account mapping.
- `activity_checks`: optional provider comparison results, using integer `*_nanos` amounts.
- `provisional_since`: the start of the most recent five-minute window.

Dates include the entire UTC day; timestamps accept explicit offsets and are normalized to UTC.
Timestamp ranges are half-open: `[from, to)`.
The `from_` alias is accepted for compatibility; invalid or reversed bounds return `422`.

The main dashboard combines this endpoint with ordinary gateway summaries.
Total Cost remains consistent when switching between project, model, and API-key groupings.
External costs use an explicitly unattributed category in all three groupings.
Filtering a real project excludes external costs; the External usage filter shows the estimate alone.
The estimate has no synthetic request details or tokens, and does not inflate model/key/project counts.
Coverage begins at deployment's first successful snapshots; older external spending is not backfilled.

## Key files

- Collection: `apps/backend/gateway/core/reconciliation.py`
- Ledger and allocation: `apps/backend/gateway/core/reconciliation_store.py`
- Credential identity: `apps/backend/gateway/core/billing_identity.py`
- Atomic usage writes: `apps/backend/gateway/core/db.py`, `apps/backend/gateway/core/usage.py`
- API: `apps/backend/gateway/api/v1.py`
- Dashboard: `apps/frontend/src/app/dashboard/page.tsx`, `apps/frontend/src/components/ExternalUsage.tsx`
- Regression tests: `tests/test_external_usage.py`, `tests/test_cost_accounting.py`
