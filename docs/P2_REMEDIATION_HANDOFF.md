# P2 local remediation handoff

Completed on 2026-12-11. Scope is the 18 P2 root groups in the developer handoff; Supplies/Crew Home is excluded. Local implementation and focused checks do not replace the independent 342-scenario release acceptance or change frozen historical QA verdicts.

## Changes

- Roster/profile responses retain opaque per-call references without falling back to passport-derived aliases. The stored legacy identifiers remain intact for authorized resolution.
- Agent IMO edits are rejected when qualifying company claims depend on the bound vessel ID or original canonical IMO. Super Admin IMO corrections require reason/evidence and retain actor plus before/after values. Both edit entry points share the guard and audit.
- Return visits and manifest unlink detach old manifest rows instead of deleting them. Assignments keep their original manifest foreign keys and historical IDs; the new call starts with an empty current manifest.
- Mistaken sign-off correction has its own evidence-backed action and Crew Management form. It checks the exact original closure timestamp, current owned call and absence of a later membership. It reopens the original membership/reference, retains the immutable SIGN_OFF event and records a correction audit. A genuine rejoin continues to create a new membership/reference.
- Reference backfill is dry-run by default. Apply requires exact reviewed assignment IDs, Super Admin actor, reason and evidence reference. It updates only missing references and commits attributed per-row audit atomically; global apply is refused. See the script docstring for scoped preview/apply usage. No real backfill was executed.
- Providers have independent crew-request and agency-transfer availability flags, with explicit multiple authorized agencies. Central Super Admin edits these controls with retained audit and same-port validation. Removed agency entitlement denies new offers/reassignment while preserving existing transfer ownership/history. Crew availability changes reconcile unanswered crew offers.
- Provider dashboard filters foreign offers in SQL and batches the first-broadcast audience query. Completed Today uses every completed scoped trip and the port-local day rather than the 50-row display prefix.
- Generic authenticated GET /api/v1/facilities/ now shares active-category, port, ranking and crew availability rules with the existing generic detail/category routes. Reads do not create scans/visits.
- Confirmed arrival/departure displays use actual event clocks, including fold offsets and an explicit UTC fallback. Existing unmanaged account wording, registered sightseeing hours, transfer auto-refresh, exactly-once driver arrival history and local transfer milestones were reverified.

## Schema and rollback

Apply only through the separately authorized deployment process, in order after the P1 head:

1. `a1c3e5f7b9d2`, parent `f9d1b3c5e7a9`: nullable `vessel_crew.vessel_id` retains detached historical manifests. Downgrade refuses while detached manifests exist.
2. `b2d4f6a8c0e1`, parent `a1c3e5f7b9d2`: provider availability flags and `aggregator_authorized_agencies`. Both flags initially true; agency mapping starts empty. Historical transfers never imply new permission. Central Super Admin must explicitly configure agencies for each provider before new agency transfers can be offered. Existing transfers remain accessible through their recorded ownership. Downgrade refuses while any provider profile remains, preventing silently removing eligibility restrictions.

No production migration or deployment was performed. Both upgrades and guarded/clean rollback branches were tested in uniquely named schemas of the designated local disposable PostgreSQL fixture. Retain this schema when reverting application code to a compatible version; do not delete historical manifests or policy records just to force a downgrade.

## Verification

- 137 combined P2/backend integration checks passed: company operations HTTP, suspended-provider trip starts, identity corrections, dashboard/eligibility, provisioning authorization, reference backfill, generic directory, return visits, opaque-reference responses and Crew Management.
- 255 related P0/P1 regressions passed: booking lifecycle/audience/quote races, port entitlement, company boundaries, identity, survey privacy/publication and service directory behavior. This set overlaps the combined integration set; counts are not additive unique cases.
- 10 PostgreSQL migration/concurrency checks passed: P0/P1/P2 upgrades, guarded rollback, sign-on/manifest ordering, OTP/reset and survey upsert.
- 34 combined Chromium checks passed, including provider/stale-agency controls, mistaken-sign-off and IMO correction forms, actual/fold/UTC clocks, marketplace selection, transfer refresh/milestones and prior passport correction.
- 27 clock/Magic Link privacy checks passed using frozen per-record clock fixtures and the redacted pre-OTP contract.
- Frontend TypeScript/production build passed. Existing nonblocking chunk-size and deprecation warnings remain.

Detailed local runner logs are `/tmp/p2-final-backend.log`, `/tmp/p2-preserved-p0-p1.log`, `/tmp/p2-migrations-concurrency.log`, `/tmp/p2-final-browser.log`, `/tmp/p2-clock-privacy-final.log`, `/tmp/p2-reference-final.log` and `/tmp/p2-final-build.log`. These are local run evidence, not archived CI artifacts.

Claude coded provider schema/API/UI, dashboard filtering/counting and tests, then corrected migration permission inference/rollback and stale-agency editing after parent review. GPT workers handled identity/history/backfill and directory/display work; the parent integrated and verified the combined changes.
