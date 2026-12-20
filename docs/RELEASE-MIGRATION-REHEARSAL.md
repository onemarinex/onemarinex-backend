# Local PostgreSQL release rehearsal

**Release gate remains open.** A complete current production restore is required.
The local PostgreSQL 18 dump had 22 vessel calls, zero ports, zero users and an
empty Alembic ledger. The source and age of these rows were unverified. No
production database or live service was used.

## Scope

In a disposable loopback-only PostgreSQL 18 instance, the partial restore was
supplemented with three synthetic ports (including one inactive port), two
port clock rules (including an overnight close), one synthetic crew account,
a profile, a vessel, a linked call, a manifest assignment and a completed cab
booking. Only this fixture was given the previously reported revision
`s0t1u2v3w4x5`. The release head `b9d1e3f5a7c9` is 58 upgrades from that
starting point, including 53 preceding Supplies. A separate December 20
read-only check confirmed that starting revision. A second local rehearsal
with 219 synthetic calls matched all ten comparisons across upgrade and
recovery. Neither exercise covers a complete populated restore. Recheck the
ledger before the [backend-first rollout](../DEPLOYMENT.md#pr-98-release-order).

## Observed results

| Checkpoint | Alembic revision | Selected fields |
|---|---|---|
| Before migration | `s0t1u2v3w4x5` | Baseline |
| 58 upgrades, repeat migration and two startups | `b9d1e3f5a7c9` | Unchanged after each step |
| Recovery into a second fresh database | `s0t1u2v3w4x5` | Matched baseline |
| 58 upgrades again, repeat migration and two startups | `b9d1e3f5a7c9` | Unchanged after each step |

All four startup checks reported every model column present. The fingerprint
was identical at all ten checkpoints, covering three ports, two sets of
rules, 23 calls and the linked crew and booking records.

## Reproduction on an authorized isolated restore

1. Block outbound traffic, turn off all workers and schedulers, and verify
   that both application and command-line database settings point at the
   isolated database. Use a stable test signing key. Check
   `SELECT version_num FROM alembic_version` before running any startup
   guards. Stop on a missing or unexpected ledger. Never infer a live
   revision from this fixture.
2. Save a custom-format backup using `pg_dump -Fc`. Record the fingerprint
   below and the additional counts in [deployment checks](../DEPLOYMENT.md#before-any-rollout).
3. Run `python -m app.db.migrate` twice, then call application startup twice
   with scheduler registration and startup disabled, as in
   `tests/test_empty_database_build.py`. After each step check the head,
   startup guard logs and fingerprint. Compare ordered rows in a protected
   environment if values diverge.
4. Recover the pre-migration backup into a **new empty** database with
   `pg_restore --exit-on-error`. Recheck the starting revision and fingerprint,
   then repeat step 3 against that recovered database. Downgrading the
   Alembic ledger alone cannot reverse data changes.

### Fingerprint

Use a trusted local connection to the isolated copy. The comparison covers
the selected fields below. Never share the raw rows. Keep the client
settings and PostgreSQL version identical across checks.

```bash
set -o pipefail
psql -X -Atq -v ON_ERROR_STOP=1 <<'SQL' | shasum -a 256
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT id,code,canonical_key,name,is_active,crew_visible FROM ports ORDER BY id;
SELECT port_name,opening_time,closing_time,timezone FROM port_rules ORDER BY port_name;
SELECT id,vessel_id,port_id,vessel_name,port_name,status FROM vessel_calls ORDER BY id;
SELECT id,vessel_call_id,crew_profile_id,source FROM crew_assignments ORDER BY id;
SELECT booking_id,port,port_id,crew_id,vessel_id,vessel_call_id,crew_assignment_id,status,estimated_price FROM cab_bookings ORDER BY id;
SELECT id,user_id,current_port FROM crew_profiles ORDER BY id;
SELECT id,email,role FROM users ORDER BY id;
COMMIT;
SQL
```

## Outstanding verification

The fixture cannot establish production parity for historical aliases,
password resets, welfare normalization, outstanding Supplies orders,
evidence, real signing-key continuity, concurrency, or recovery time.
Complete the [deployment checklist](../DEPLOYMENT.md#before-any-rollout)
against a current authorized restore before rollout.
