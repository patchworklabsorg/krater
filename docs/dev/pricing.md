# GPU pricing: source, refresh, and how the estimator uses it

`/pricing` (public) and the proposal-form budget estimator both need "what does a GPU cost on Vast"
figures. This documents where those figures come from, how they refresh, what happens when the
source is unreachable, and how to run a refresh by hand.

## Source

SkyPilot's public catalog CSV for Vast, fetched directly from GitHub:
`https://raw.githubusercontent.com/skypilot-org/skypilot-catalog/master/catalogs/v8/vast/vms.csv`, with the columns
`InstanceType,AcceleratorName,AcceleratorCount,vCPUs,MemoryGiB,GpuInfo,Price,SpotPrice,Region`. SkyPilot's own price
listing reads the same file. It needs no credentials and no server, so the public `/pricing` page depends on neither.

## What Krater stores

`krater.pricing.catalog` (`LiveCatalog`, or `FakeCatalog` with `KRATER_PRICING_MODE=fake`) `.list_gpu_prices()`
returns one `GpuOffer` per CSV row (accelerator name/count, vCPUs, host memory, device (VRAM) memory
parsed out of the `GpuInfo` column, on-demand price, spot price). `krater.services.pricing`
aggregates these **per (accelerator name, accelerator count)** — the granularity the estimator and the
`/pricing` table both want — into a `GpuPrice` row:

- `vram_gib`, `vcpus_typical`, `memory_gib_typical`: the **median** across that group's offers (typical
  machine shape; a plain `min`/`max` would be misleading across regions with very different host specs
  for the "same" GPU count).
- `on_demand_min_cents` / `on_demand_median_cents`: min and median of `Price` across the group.
- `spot_min_cents`: min of `SpotPrice` across the group, **only over rows with a positive spot price**
  (the CSV has plenty of `SpotPrice=0.00` rows — not a real $0/hr offer, just "no spot price quoted" —
  so a plain `min()` including zeros would make the page and the estimator claim absurd $0.00 spot
  rates); `null` if no row in the group has one.
- `offer_count`: how many catalog rows (regions) fed the group, shown on `/pricing` as a rough liquidity
  signal.
- `refreshed_at`: when this refresh ran (one timestamp for the whole batch).

A row with `Price <= 0` is dropped before aggregating (not a usable on-demand quote).

## Refresh: schedule, atomicity, and failing soft

- **Periodic task**: `krater.worker.app.pricing_refresh`, daily (`0 7 * * *` — chosen off-peak, an
  arbitrary early-UTC hour; the whole catalog is 65 rows, so run time doesn't matter, but every launch
  of `/pricing` should show a stable "as of" time rather than the DB churning throughout the day).
  Wraps `krater.services.pricing.refresh_prices`.
- **CLI**: `uv run python -m krater.pricing.refresh_once` — same call, for a manual refresh or a first
  seed against a fresh database.
- **Atomic replace**: `refresh_prices` fetches and aggregates *before* touching the database, then does
  `DELETE FROM gpu_prices` + re-`INSERT` inside the caller's transaction. Since the fetch/parse/
  aggregate step happens first and raises straight through on any failure, a failure never reaches the
  delete — existing rows are left exactly as they were. The caller (the periodic task, the CLI) commits
  only on success.
- **Fail soft**: if the GitHub fetch fails (network error, non-200, unparseable CSV), `refresh_prices`
  raises `CatalogError` and the periodic task logs and returns
  without committing anything — last-refreshed prices (and their `refreshed_at`) stay exactly as they
  were, and `/pricing` keeps showing them with their true (now older) "as of" date. There's no separate
  DB write for "stale" — staleness is just `refreshed_at` getting old, which the page always shows.

## Manual refresh

```bash
KRATER_DATABASE_URL=postgresql+psycopg://root:root@localhost:5432/krater_dev \
  uv run python -m krater.pricing.refresh_once
```

Prints the number of `(accelerator, count)` groups written. Uses `KRATER_PRICING_MODE` (old name
`KRATER_SKYPILOT_MODE`): `fake` (dev default) refreshes from `FakeCatalog`'s canned catalog, `live` fetches the real CSV
from `KRATER_PRICING_CATALOG_URL` (defaults to the GitHub URL above), with nothing but network access to GitHub.

## Estimator: never trust a client-sent rate

The application form has two estimators, the proof of concept (`poc_*` fields) and the finished product (`full_*`);
see `docs/SPEC.md` "The application". Each posts the *inputs* (GPU key, count, hours, pricing basis, safety margin)
to the server; `krater.services.pricing.estimate_cost` looks up the
**current** `GpuPrice` row and computes the rate/subtotal/margin/total itself. Nothing about the
resulting dollar figure is ever accepted from the client — only the choice of which GPU/count/hours/
basis/margin to price. The computed breakdown (including which `refreshed_at` snapshot priced it) is
what gets stored on `ProjectRevision.budget_estimate` when the submitter used the estimator, and it's
recomputed again, from scratch, at draft-save time — a tampered rate in a resubmitted form changes
nothing.

**Overrides are explicit and visible.** The team may give its own price per card-hour (`*_rate`, up to four
decimal places, kept as `rate_microusd`). That is the one rate taken from the client, and it is recorded as such:
`rate_source: member`, with Krater's own rate kept beside it
as `market_rate_cents` (`null` when Krater has none, for example a card picked as "Another card" by name). The
summary says "the team's own hourly price; Krater's typical is $X/hr". The amount requested (`*_budget`) can also
differ from the estimate's total; it starts as the total, and the project page flags a large difference
(`budget_estimate_flag_threshold_percent`). Both estimates are always stored when filled in, whatever was requested.

**CPU only.** The card `<select>` also offers "CPU only" (`*_gpu = cpu`, `estimator_form.CPU_ONLY`) with a core count
(`*_cpu_cores`, 1 to 512), RAM per instance (`*_cpu_memory_gb`) and instances (`*_cpu_instances`). It's priced at
cores × instances × the **CPU price per core-hour** (`pricing.cpu_core_rate_microusd`: the admins'
`compute_settings.cpu_core_hour_microusd` on `/admin/compute`, micro-dollars, or Krater's default
`DEFAULT_CPU_CORE_HOUR_MICROUSD`, $0.05, while that's 0), for either rental type: `rate_source: krater_cpu_price`.
RAM isn't priced. `*_rate` is optional and is one instance's price per hour, not per core; Krater's price is kept as
`market_rate_cents`. The stored estimate has `accelerator_name: "CPU only"`, `accelerator_count: 1` and `cpu_cores`;
its summary reads "CPU only, 16 cores × 40h at $0.096/hr ... (Krater's CPU price, $0.006 per core-hour)". Only GPU
estimates leave `cpu_cores` out. Krater Compute runs such jobs only on a provider with CPU-only
machines (`ProviderInfo.cpu_only`).

**Partner compute.** With `partner` among the enabled providers, each estimator asks where the work runs (`*_where`: `rented` or
`partner`). For `partner` it asks for the machines at once (`*_machines`, 1 to 64: one job on all of them, or several jobs). It's
priced at hours × machines × `provider_settings.machine_rate` (the admins' price of a machine's hour times the multiplier, the
same figure that jobs pay): `rate_source: krater_machine_price`, with `rate_microusd` for one machine. `*_basis` and `*_rate` don't
count, and it's always interruptible. The card stays a real card, each machine's, so nothing that reads a stored estimate takes
"partner compute" for a GPU. The estimate also has `provider: "partner"`, `machines` and `other_gpu` (the team typed the card's
name). A rented machine's has none of the three. The form never says which GPUs the partner has, since every member can open it. A
saved draft keeps its partner estimate after partner compute is turned off.

## Estimator: Krater's own Vast samples first

Whenever the worker has a Vast key, compute on or off, it samples Vast every hour (`krater.services.price_history`). The
estimator uses those samples instead of the catalog for a GPU that has at least a day of them in the last 7 days: the
rate is the median of the samples' median full hourly prices (32 GB of disk included) for the chosen basis (`spot` =
interruptible bids, `on_demand`), a typical price rather than the catalog's cheapest spot offer. Catalog names are
matched to Vast's ignoring spaces and dashes, with Vast's `SXM`/`PCIE`/`NVL` variants counting as the catalog's GPU
(never `Ti`, which is a different card). The stored estimate records `rate_source` (`krater_samples` or `catalog`);
estimates stored before that field read as the catalog. With production compute off and no key in the worker, there
are no samples and the estimator keeps using the catalog.

**Interruptible first.** The estimator defaults to `spot` (interruptible), what Krater Compute rents by default.
SkyPilot's catalog has no interruptible prices at all (0 of 43 GPUs on staging, 2026-10-11), so they come from
Krater's bid samples. A GPU with neither is estimated on demand instead, as an upper bound: the estimate's `basis`
becomes `on_demand`, it records `spot_unavailable: true`, and its summary says "on-demand; no interruptible prices
for this GPU yet". `/pricing` shows a "Typical interruptible" column from the same samples (the 1-GPU bid times the
row's GPU count), or the catalog's spot price if it ever has one.
