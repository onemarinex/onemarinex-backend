# Deployment: how schema changes reach production

## PR #98 release order

**Hold both drafts.** Main deploys automatically. The December 20 read-only
check found no pre-deploy job and a ledger 60 revisions behind the candidate.
A healthy process can still have a stale ledger. This plan changes no app settings.

1. Follow [the rollout checks](#before-any-rollout) on a complete, sanitized
   restore. Rehearse recovery and compare port identities, linked rules, calls,
   memberships and order counts. Obtain founder acceptance, an agent walkthrough
   on a representative open call and explicit approval for production changes.
2. Release the backend first. Coordinate the automatic deployment so a single
   [pre-deploy job](#adding-a-pre-deploy-job-digitalocean-app-platform)
   runs `sh scripts/predeploy.sh` from the approved release revision with the
   web service's database binding and required secrets. Verify the revision
   before starting the job. Adding a job to the previous build can trigger the
   wrong migrator. Stop if the job or any reconciliation check fails.
3. Verify the deployed SHA, job logs, single ledger head `e3a5c7d9f1b2`,
   replica health, `/health` and the same record comparisons. Check a mixed
   roster for `movement_status`, `rank`, `onward_eligible`, agency isolation
   and browser access to `X-Result-Truncated`. The previous API can leave
   the new UI's crew lists empty.
4. Only then release the frontend and verify its SHA, build logs and crew
   workflows. Keep `HEYPORTS_SUPPLIES_ENABLED` and `VITE_SUPPLIES_ENABLED`
   off and `HEYPORTS_LOCAL_SUPPLIES` unset. For catalog preparation only,
   set `HEYPORTS_SUPPLIES_ADMIN_ONLY=1` on the API and build the frontend
   with `VITE_SUPPLIES_ADMIN_ONLY=1`. This mode takes priority over the
   general switches and excludes crew welfare routes. Verify an admin catalog
   read, crew denial and authenticated media access. Clear both admin-only
   settings before a separately approved customer launch. Approve pricing
   separately by port.

The release job checks the initial and final ledger around
`python -m app.db.migrate`. It accepts a repeat at the candidate head.
Update the ledger guard in `scripts/predeploy.sh` before the next schema
release. A mismatch intentionally fails the deployment.

On failure, stop the rollout and inspect the ledger and data for committed
changes even if the previous service still runs. Revert the frontend first if
already live. Use the old backend only after confirming schema compatibility.
Never run its migrator against a newer head. Follow [rollback](#rollback) with
separate authorization for any database recovery.

## The short version

Two mechanisms, deliberately overlapping:

1. **Alembic migrations** — canonical. Applied by `python -m app.db.migrate`.
2. **`ensure_*` guards in `app/main.py`** — a safety net that runs on every boot
   and applies the same DDL with `ADD COLUMN IF NOT EXISTS`.

The guards exist because this app has historically deployed with no pre-deploy
hook, so migrations never ran. Every recent schema change therefore shipped
twice: once as a migration, once as a guard. If you add a migration that alters
an existing table, **add a matching guard**, or the change will not reach
production until someone runs the migration by hand.

New *tables* need no guard: `Base.metadata.create_all()` runs at startup and
creates any table that is missing. It never `ALTER`s one that exists, which is
why columns need the guards.

## Checking the December startup repair

On PostgreSQL, `ensure_handoff_schema` installs the missing transfer, provider
and reset fields, updates the booking enum and pending crew identity index,
and allows a crew record without a vessel. Installing the reset counters
expires outstanding legacy codes once. A later restart preserves new codes.

Verify the startup schema check and the deployed commit together. A healthy
response can come from the previous release after an automatic rollback.
Startup does not advance an existing revision. An unstamped database can be
baselined at startup, so check the ledger before running either command on an
existing installation. Before replaying older
revisions, rehearse on a restored copy and verify the backup. Never stamp
head based on the startup check alone.

## Running migrations

```bash
python -m app.db.migrate
```

**Not** `alembic upgrade head`. This project's history cannot be replayed from
base — the earliest revision alters `rfqs` / `rfq_quotes`, tables from a retired
product, and dies with `UndefinedTable` against an empty database. `app.db.migrate`
handles the baseline-then-delta path and takes a Postgres advisory lock so two
instances starting together serialise instead of racing on DDL.

The baseline creates missing tables, installs compatibility guards, and compares
all ORM tables and columns in the same transaction as the stamp. If a model
column is still missing, the baseline rolls back. A stamped upgrade rechecks
handoff and planned-return fields and verifies all model columns before
reporting success. Historical Alembic changes can commit separately, so inspect
the ledger after any upgrade failure. Model checks do not establish data parity
or prove every historical transformation ran.

Startup preserves existing port codes and canonical keys. It fills missing
lookup keys only. Review legacy duplicates and alias references separately.
The older `g8i9j0k1l2m3` and `h9j0k1l2m3n4` migrations explicitly reconcile
port aliases. If either is pending, inspect the proposed changes on the
restored copy before approval.

## Local release head for vessel tariffs, Supplies and planned returns

The release chain ends at `c3e5a7b9d1f2` → `d4f6b8c0e2a4` → `e5a7c9d1f3b5` →
`f7b9d1e3a5c7` (Supplies admin audit; adds nullable `supplies_orders.resolution`) →
`a8c0e2f4b6d9` (new `port_class_pricing` table) → `b9d1e3f5a7c9` (nullable
`cab_bookings.planned_return_time`, local HH:MM). A compatible legacy
planned-return column is retained. Downgrading preserves that column and its
values for older installations. None of these last three changes rewrites a row.
Then `c1e3a5b7d9f0` (new `provider_profile_requests` table) → `d2f4b6c8e0a1`
(new `port_cab_services` and `trip_expenses` tables for Book a Cab). Both only
add tables; startup `create_all` may already have built them.
Then `e3a5c7d9f1b2` (nullable `agency_transfers.trip_direction`); no row is rewritten.

### Port-by-port class pricing (founder decision 17 Dec 2026)

After deploy no port is activated, so every call, classified or not, keeps today's
(unclassified) tariff and no booking loses a fare. For each port, in Super Admin →
Port Management → Vessel-class pricing:

1. **Copy current prices into both classes.** Creates a Coastal and a Foreign-going copy
   of each live legacy tariff with every parameter, only where that class has none. It
   never edits or removes a rule and is safe to repeat.
2. Adjust either class as required, then preview crew and aggregator prices for every
   vehicle and ride type.
3. **Activate class pricing.** Refused until both classes have a live tariff for every
   ride, provider, vehicle and duration at the port. While active, archiving or editing a
   tariff that would leave a gap is refused.
4. **Deactivate** returns the port to today's prices at once (rollback). Confirmed
   bookings keep their frozen price either way.

Every seed, activation and deactivation is written to the pricing audit log.
The new revision adds nullable checked `vessel_classification` to
`vessel_calls` and `pricing_rules`. Existing records retain NULL and existing
bookings keep their stored amounts. The same revision adds secondary product
images, media and submission receipts. Startup and the empty-database CLI
baseline run `ensure_vessel_tariffs` after the base Supplies schema.

Before deploying, follow the restored-copy procedure below. Compare call,
tariff, quote, order and media records and verify that both class columns are
nullable with no default. Confirm that unsupported class values are rejected.
Check a second restart. Keep incoming bookings paused during cutover.
Deploy matching backend and web revisions together. Retire every old worker
before adding class-specific rules because older resolvers ignore class.
Configure and preview both tariffs per provider, vehicle, ride and applicable
duration before classifying existing calls. Confirm both agency contexts,
legacy behavior, quote reconfirmation, history and provider visibility before
reopening bookings. Keep payments deferred.

For rollback, pause writes and keep the schema and data. Never serve classified
rules through the old resolver. Use a compatible release or keep bookings
paused until an approved recovery is complete. Only if the new fields are
unused, after stopping all writers and taking a verified backup, rehearse
`python -m alembic downgrade d4f6b8c0e2a4` on a restored copy. It takes exclusive
locks and refuses any non-null class, secondary image, media or receipt.
On refusal, leave the revision and records intact. Never clear production
data to force a downgrade. Verify historical call, tariff, booking and primary
image records after recovery. Production actions require explicit approval.

## Supplies and public welfare images

Revision `d4f6b8c0e2a4` follows `c3e5a7b9d1f2`. It adds five PostgreSQL tables for
catalog items, port settings, private requests, orders and fulfillment events.
It adds `welfare_facilities.public_image_urls` as a non-null JSONB array.
Existing facilities start with an empty list. Private evidence stays private.
The two switches are independent. Missing `enabled` and `welfare` keys in
`supplies_settings.config` default to false. Previously saved settings are
preserved, so check them before exposing the routes.

The migration, first baseline and startup use the frozen DDL in
`app/db/supplies_schema.py`. Startup can create missing objects on a stamped
database without advancing the stamp. Make subsequent changes in a new
revision and a new guard. A successful boot alone cannot establish whether
the earlier data migrations ran.

### Before any rollout

See the [local upgrade and recovery evidence](docs/RELEASE-MIGRATION-REHEARSAL.md).
Startup now stops if canonical port identities conflict. Resolve duplicate
keys on a restored copy before deploying. Automatic alias merging is disabled.

1. Confirm the database identity, take a restorable backup and rehearse on a
   separate restored copy with outbound jobs disabled. Record the current
   revision and port-level counts for each existing Supplies table. Record
   counts for welfare records, evidence and existing public images.
2. From the release checkout run `python -m alembic heads` and
   `python -m alembic current`. On a populated database, stop for a missing,
   unknown or unexpected revision. The previously observed `s0t1u2v3w4x5`
   stamp is 60 revisions behind this head, including 53 pre-Supplies revisions.
   Confirm the actual ledger independently of the schema-only rehearsal.
   Inspect that entire path, existing objects and data on the restored copy.
   Reconcile drift separately before rollout. Do not stamp head to bypass
   replay. The local synthetic rehearsal cannot establish production parity.
3. On the isolated copy run `python -m app.db.migrate` with the release
   environment. Check the revision again. Compare counts and inspect the
   unique port and SKU key, open delivery code index, request uniqueness,
   price snapshots, retained photos and public image array constraint.
   Restart the application twice and confirm counts and settings are stable.
4. Verify the API with test accounts. Keep a stable server signing key across
   restarts so open order codes continue to work. Check the active port,
   ownership boundaries, hidden products, unpaid deliveries, quote acceptance
   and exclusion of private evidence. Exercise the workbook preview before
   applying sample rows only on the copy.
5. For an approved release, run the rehearsed deployment migration before
   switching application traffic. Leave `HEYPORTS_LOCAL_SUPPLIES` unset outside
   the disposable runner. Verify saved switches before enabling the route
   flag `HEYPORTS_SUPPLIES_ENABLED=1`. Build the regular web client with
   `VITE_SUPPLIES_ENABLED=1` and the target API origin. The local Vite config
   points to loopback and is unsuitable for deployment. Verify the active release and logs before
   enabling each port. Preserve order access for any outstanding deliveries.

### Rollback

Prefer an application rollback with the additive schema intact. Stop new
orders and imports first. Account for outstanding deliveries and pending
payments before taking the order screens offline. Revert the frontend and
backend together and verify the previous release and health endpoint.
Keep the backup, ledger and signing key. Do not delete orders, event records,
settings or URLs to force a downgrade.

An empty installation at exactly `d4f6b8c0e2a4` can revert the schema after
stopping all new-version workers and writers. They otherwise recreate the
objects at startup. With the migration available in the release checkout,
run `python -m alembic downgrade c3e5a7b9d1f2` during a maintenance window.
The downgrade takes exclusive locks and refuses to remove any populated
Supplies table or nonempty public image list. On refusal leave the schema in
place. On success verify the previous stamp and unchanged welfare records.

### Local migration tests

Use a disposable loopback PostgreSQL server with database creation privileges
and `EMPTY_DB_BUILD_ADMIN_URL` pointing at its control database. Tests create
temporary databases and drop only those databases at teardown.

```bash
python -m pytest -q tests/test_supplies_migration_postgres.py tests/test_empty_database_build.py tests/test_vessel_tariff_migration_postgres.py
```

## Release 0: repair the duplicate migration graph

Production was stamped at `i0k1l2m3n4o5`, but two newer migrations reused the
already-deployed revision IDs `a2c3d4e5f6g7` and `b3d4e5f6g7h8`. Release 0
reissues only those newer changes as one linear, additive chain:

```text
i0k1l2m3n4o5
  -> j1k2l3m4n5o6  cab_bookings.vessel_id
  -> k2l3m4n5o6p7  agent_profiles.agency_rules
```

After deploying the Release 0 code, run these commands in the backend console:

```bash
PYTHONPATH=. python scripts/preflight_release_zero.py
python -m app.db.migrate
python -m alembic current
python -m alembic heads
```

Do not run the migration if preflight reports orphaned
`cab_bookings.vessel_id` values. Reconcile those bookings first. A successful
deployment ends with both `current` and `heads` reporting only:

```text
k2l3m4n5o6p7 (head)
```

This release repairs the migration foundation only. Historical vessel-call and
crew-assignment tables, event backfills, archival lifecycle changes, and report
snapshots belong in subsequent releases.

## Release 1: immutable vessel and crew history

Release 1 starts only from the verified Release 0 head and adds a linear chain:

```text
k2l3m4n5o6p7
  -> l3m4n5o6p7q8  vessel calls, crew assignments, event ownership, safe deletes
  -> m4n5o6p7q8r9  booking-to-crew-assignment link
```

The migrations are additive. They preserve SOS, Incident, and booking rows when
a crew profile or vessel is removed, and backfill context only from evidence
stored on the event: linked booking first, then a unique stored vessel. They do
not assign unresolved or ambiguous events through the crew member's current
manifest.

After deploying the Release 1 backend code, run in the backend console:

```bash
python -m alembic current
python -m alembic heads
PYTHONPATH=. python scripts/preflight_release_one.py
python -m app.db.migrate
echo "migration_exit=$?"
python -m alembic current
python -m alembic heads
PYTHONPATH=. python scripts/preflight_release_one.py
```

Before migration, `current` must be `k2l3m4n5o6p7 (head)` and `heads` must show
only `m4n5o6p7q8r9 (head)`. Do not continue if preflight prints `BLOCKED`.
After migration, both `current` and `heads` must show only:

```text
m4n5o6p7q8r9 (head)
```

The post-migration preflight prints resolved and unresolved context counts.
Unresolved historical rows are intentionally retained for manual reconciliation
and are not exposed to an agent by current-crew inference. Never "repair" them
by assigning the crew member's present vessel. Release 1 has no destructive
downgrade; roll the application back while leaving this additive schema intact.

See [docs/MIGRATION-ROLLBACK.md](docs/MIGRATION-ROLLBACK.md) for why that is the
only rollback available: the chain cannot build a database from empty, downgrade
reaches only five revisions and changes no schema, and restoring from a backup
is therefore the sole way to undo a schema change.

## Release 2: immutable report artifacts

Release 2 starts only from the verified Release 1 head and adds one revision:

```text
m4n5o6p7q8r9
  -> n5o6p7q8r9s0  immutable, checksummed report snapshots
```

Every Incident, SOS, and Shore Leave PDF download first writes the exact
server-generated report payload to `report_snapshots`. Later changes to a crew
profile, vessel assignment, timeline, or report calculation cannot rewrite an
existing artifact. Generating the report again creates a new version instead
of overwriting the earlier one. Agent reads remain agency-scoped; superadmins
can retrieve snapshots that require reconciliation.

After deploying the Release 2 backend code, run in the backend console:

```bash
python -m alembic current
python -m alembic heads
PYTHONPATH=. python scripts/preflight_release_two.py
python -m app.db.migrate
echo "migration_exit=$?"
python -m alembic current
python -m alembic heads
PYTHONPATH=. python scripts/preflight_release_two.py
```

Before migration, `current` must be `m4n5o6p7q8r9 (head)` and `heads` must show
only `n5o6p7q8r9s0 (head)`. Do not continue if preflight prints `BLOCKED`.
After migration, both `current` and `heads` must show only:

```text
n5o6p7q8r9s0 (head)
```

This release is additive and does not rewrite existing operational records.
It deliberately has no destructive downgrade, because generated report
artifacts are audit records and must survive an application rollback.

## Release 3: vessel lifecycle and reviewed historical reconciliation

Release 3 starts only from the verified Release 2 head and adds one revision:

```text
n5o6p7q8r9s0
  -> o6p7q8r9s0t1  append-only historical-context reconciliation audit
```

Vessel status is derived using backend server time: Active until 24 hours
before ETD, Departing during the final 24 hours, and Departed at or after ETD.
Archived remains an explicit removal action. Departed and archived vessel calls
remain available in the agent's historical-vessel view.

The superadmin reconciliation queue contains only unresolved or mismatched SOS
and Incident records. A reviewer must select a historical vessel call and cite
evidence. The service never proposes or infers the crew member's current
vessel, and every accepted decision is preserved in an append-only audit row.

After deploying the Release 3 backend code, run in the backend console:

```bash
python -m alembic current
python -m alembic heads
PYTHONPATH=. python scripts/preflight_release_three.py
PYTHONPATH=. python scripts/sync_vessel_lifecycle.py
python -m app.db.migrate
echo "migration_exit=$?"
python -m alembic current
python -m alembic heads
PYTHONPATH=. python scripts/preflight_release_three.py
PYTHONPATH=. python scripts/sync_vessel_lifecycle.py
```

Before migration, `current` must be `n5o6p7q8r9s0 (head)` and `heads` must show
only `o6p7q8r9s0t1 (head)`. The lifecycle command is a dry run unless `--apply`
is supplied. Review its proposed status and call transitions, then apply them:

```bash
PYTHONPATH=. python scripts/sync_vessel_lifecycle.py --apply
PYTHONPATH=. python scripts/preflight_release_three.py
```

After migration, both `current` and `heads` must show only:

```text
o6p7q8r9s0t1 (head)
```

Unresolved records are expected and remain visible only to superadmin for
manual reconciliation. Do not bulk-assign them from current crew identity.
Release 3 is additive; its downgrade deliberately preserves reconciliation
audit rows.

## After Release 3: four revisions with no release section

The numbered sections above stop at `o6p7q8r9s0t1`. Four revisions have landed
since, in this order:

```text
o6p7q8r9s0t1
  -> r9s0t1u2v3w4  assignment-scoped operations and request idempotency
  -> s0t1u2v3w4x5  persist SOS note authorship for safe agent edits
  -> t1u2v3w4x5y6  remember which vessel a crew member selected
  -> u2v3w4x5y6z7  give every crew assignment an opaque public reference
```

So the current graph head is:

```text
u2v3w4x5y6z7 (head)
```

They were not grouped into a release and have no staged rollout of their own.
Deploy them as one step from the verified Release 3 head, or from any later
revision in the list. None of the four contains a `drop_column`, `drop_table` or
`drop_constraint`, and each guards its own work with a schema inspection, so a
partial run can be repeated. Only `u2v3w4x5y6z7` has been rehearsed end to end
(see below); the other three are additive by inspection, not by measurement.

The gate for the first of them covers the whole group, because its checks are
the data invariants the rest rely on:

```bash
PYTHONPATH=. python scripts/preflight_assignment_scoped_operations.py
```

It reads the head from the Alembic graph rather than naming one, so it does not
need editing when the next migration lands; it prints
`assignment_scoped_applied` so you can see the schema assertions actually ran.
Do not continue if it prints `BLOCKED`.

`u2v3w4x5y6z7` is **schema only**: it adds a nullable column and its unique
index, reads no row and writes no row. Deploying it does not rewrite the
database. Its `downgrade()` is deliberately a no-op — dropping the column would
destroy references that may already have been handed to drivers and cab
providers. Roll the application back and leave the schema in place, as with
Releases 1-3.

Filling that column is a separate, deliberate step, and the application does not
need it done: an assignment with a null reference behaves exactly as it did
before, which is why this can wait, run in slices, or stop halfway.

```bash
# what it would do, writing nothing
PYTHONPATH=. python scripts/backfill_assignment_public_ref.py

# a bounded first slice, to watch it on real data
PYTHONPATH=. python scripts/backfill_assignment_public_ref.py --apply --limit 500

# the rest, resuming from wherever it stopped
PYTHONPATH=. python scripts/backfill_assignment_public_ref.py --apply
```

It writes `public_ref` and only where it is NULL, so a row that already has one
is never re-issued. Each batch commits before the next begins, so interrupting
it leaves finished rows written and the rest NULL. Rehearsed against 1,200 rows:
a checksum over every other column was identical before and after.

## Before the first run, check the stamp

```sql
SELECT version_num FROM alembic_version;
```

| Result | What it means | What to do |
|---|---|---|
| table missing / empty | never stamped | On a populated database, stop for independent revision and data reconciliation. An automatic baseline verifies model columns but skips historical deltas. Never guess a revision. |
| the current head | revision recorded | verify model columns and startup checks on the rehearsal copy |
| an older revision | deltas pending | upgrade, but expect migrations whose work a guard already did. All revisions from `w1c2d3e4f5g6` onward are idempotent; older ones may not be. |

To stamp without running DDL:

```bash
alembic stamp <revision>
```

## Adding a pre-deploy job (DigitalOcean App Platform)

A **Pre-Deploy Job** runs after build and before the new version takes traffic.
If it fails, the deployment is aborted and the previous version keeps serving —
which is exactly the behaviour you want from a migration step.

Dashboard: **App → Create Component → Job**, Job Type **Pre-Deploy**, same repo
and branch as the web service, run command `python -m app.db.migrate`. It must
receive the **same `DATABASE_URL`** as the web component.

As spec YAML:

```yaml
jobs:
  - name: migrate
    kind: PRE_DEPLOY
    run_command: python -m app.db.migrate
    environment_slug: python
    instance_count: 1
    instance_size_slug: apps-s-1vcpu-0.5gb
    github:
      repo: onemarinex/onemarinex-backend
      branch: main
    envs:
      - key: DATABASE_URL
        scope: RUN_TIME
        value: ${db.DATABASE_URL}
```

> **Do not apply this fragment on its own.** `doctl apps update --spec` replaces
> the entire app spec, so a file containing only this block would delete the web
> service. Export the current spec first, merge this in, then apply:
>
> ```bash
> doctl apps spec get <app-id> > app.yaml
> # merge the jobs: block into app.yaml
> doctl apps update <app-id> --spec app.yaml
> ```

## Migrations must be backward compatible

A pre-deploy job runs while the **old** code is still serving. Until the new
version takes over, the previous release is querying the migrated schema. So a
migration may add nullable columns, add tables, and add enum values; it must not
drop or rename anything, or add a `NOT NULL` column without a default, until the
release *after* the one that stopped using it.

## Note on `procfile`

The file is committed lowercase, so buildpacks looking for `Procfile` ignore it
and the start command comes from the platform dashboard instead. Renaming it
would silently change how the app starts if the dashboard command differs —
check that the dashboard says
`uvicorn app.main:app --host 0.0.0.0 --port $PORT` before renaming.

### Supplies USD/INR reference rates

Deploy the API before the frontend. No database migration or API key is required.
Existing ports stay on their saved rate. In Super Admin, select a port and open
Supplies → Settings. Turn on automatic USD/INR and save. Refresh after one minute.
The scheduler checks for due ports every minute and batches them into one
Frankfurter request per run. Each port is due hourly. The only outbound parameters
are the public USD and INR currency codes. Allow HTTPS to api.frankfurter.dev.

Confirm the reference date, last check and preview price. Reject future quotes,
quotes over five days old or older than the previous accepted date. If the feed
fails, the current rate stays in use until a successful check or manual edit.
Placed orders retain their original prices. Open carts must review changed prices.

To stop updates, clear the checkbox, verify the manual rate and save at each
enabled port. Do this before reverting the API to a version without automatic
rates because the older settings validator rejects the new JSON fields.

### Supplies delivery charge currency and fulfilment contact

No migration. Super Admin chooses INR or USD for the delivery charges in Supplies →
Settings. INR charges are converted to USD at the port's current rate, so the crew
total is always in USD. Placed orders keep their original amounts. Ports with no
saved settings start at 200 standard and 500 emergency in INR. Ports with saved
settings, including Visakhapatnam and Chennai, keep their saved charges until
Super Admin changes them.

The charge currency is stored under the existing `currency` key, which the previous
API already converts correctly. The fulfilment contact uses new keys that the
previous API rejects. Clear both contact fields and save each port that has them
before reverting the API.

### Supplies order changes, emergency time and WhatsApp updates

Deploy the API before the web client. Until the new client is live, an old client
still adds the delivery fee to an emergency order, so the API refuses that total
and asks for a review. Standard orders are unaffected.

These changes add no database column and rewrite no saved row. The minimum order is
500 INR of items. Emergency orders promise 3 hours unless a port sets its own number.

`WHATSAPP_SUPPLIES_TEMPLATE` is the name of a Meta-approved template with three
text parameters in this order: order or request ID, status, and the delivery window (for
a request, the item name). The approved template is `heyports_supplies_update`, language
`en`. It is used for four events only: Out for delivery, Delivered, Quote ready and Unavailable. While it is empty, no Supplies WhatsApp message is sent. In-app notifications do not depend on it.
