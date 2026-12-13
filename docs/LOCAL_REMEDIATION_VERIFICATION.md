# Local remediation verification · 12 December 2026

Scope covers the mainline remediation branches. See RELEASE_COVERAGE_RECONCILIATION.md for frozen case IDs, evidence boundaries and external dependencies. The root HANDOFF_TASK_LIST.md records both amended revisions. Supplies and Crew Home are excluded.

## Local checks

The four suites below total 2,715 passing tests. The workspace evidence directory `output/local-qa-20261212` contains the per-test CSV and checksums. The historical case assessment is in `LOCAL_HISTORICAL_QA.md` at the workspace root. Supplemental assertions and repeat runs are excluded from the total.

- Chromium passed 476 mocked tests in 489 seconds using two workers, without retries or flaky outcomes. All eight tests skipped by the mocked configuration ran in the connected configuration.

- The main backend suite passed 2,227 tests in 374.32 seconds with no skips. The run used a fresh schema, startup checks with scheduled jobs disabled, pypdf 6.14.2 and opt-in PostgreSQL fixtures. The 23 warnings include test transaction cleanup, pytest plugin loading and deprecated FastAPI lifecycle hooks.
- Four additional PostgreSQL installation and upgrade tests passed in dedicated temporary databases. Both supported boot paths converge and the guarded previous-release stamp upgrades successfully. A raw migration replay against an empty database remains unsupported.
- The assignment preflight now validates the actual unique index on booking_id regardless of its name. Negative controls cover a non-unique index, a composite index and a partial index. The strict preflight and seven local readiness checks passed.
- Four PostgreSQL races forced both orders of concurrent SOS closure or crew cancellation versus acknowledgement. Each stale request received a conflict response with the current revision. Each accepted action created one event. Closing an SOS leaves the resolved incident count unchanged.
- Driver list, detail and signed-in profile share one grouped query and the operating port calendar. The authenticated Dubai boundary test verifies that moving the midnight booking one second earlier drops the count from one to zero. A different provider cannot access the record.
- The agent and aggregator recovery controls now use the existing user reset dialog. Local browser smoke checks passed all 84 assertions across 360px and 1440px, including opening recovery on three sign-in pages. These assertions are supplemental.
- Eight connected Chromium scenarios passed against a disposable PostgreSQL API with real authentication and a local outbox. The expanded SOS case also passed separately after extending it to download two versions, check the correction actor and verify the original PDF by hash after the edit. See company-operations.md for setup.
- ESLint passed. The frontend production build passed with a bundle size warning. The connected API used simulated delivery. No live email, WhatsApp or moderation service was certified.
- The synthetic PostgreSQL dump and restore rehearsal checks IDs, references, audit content and retained report bytes. It does not validate production backups, credentials or recovery times.

## Changes and release procedure

- The crew survey now accepts an arrived vessel call. Company demo data uses the current survey contract. Explicit unknown creation times on legacy crew bookings require review. Known instants retain their original clock semantics.
- Alembic no longer replaces application log handlers during programmatic migration. The reset, transfer and provider revisions tolerate columns or the mapping table already created by startup. Existing reset budgets survive replay. Legacy challenges without a complete budget expire on upgrade.
- Before applying to a populated environment, verify the recorded revision and take a restorable backup. Use the repository's `python -m app.db.migrate` entry point and start the API before updating the UI. Confirm the single head `c3e5a7b9d1f2` and the enabled trigger `immutable_operational_report_artifact` on `report_snapshots`. Review capacity for PDF storage and backups. Each artifact can add up to 20 MiB.
- The publisher can attach one rendered PDF per snapshot. The canonical JSON is authoritative. SHA-256 checks byte integrity. Previously issued payload-only records cannot supply a historical PDF. For rollback, revert the frontend and application code while preserving additive columns and retained data. The PDF migration refuses downgrade with stored exports. See P2_REMEDIATION_HANDOFF.md for earlier deployment dependencies.
- Port rollout requires a separately reviewed manifest and Super Admin attribution. Preview before any approved apply. No rollout, global backfill, production migration or deployment was performed.
