# Release coverage reconciliation

Prepared 2026-12-11 for the current local remediation branch. Supplies and Crew Home remain excluded. This document inventories every canonical case and maps current verification candidates; it does not overwrite the frozen QA verdicts or assert a new independent release PASS.

## Frozen inventory and authority

- `Canonical_342_Coverage.csv` contains exactly **342** canonical scenarios: **292** current reviewed cases and **50** historical-only cases.
- Frozen current reviewed verdicts: **176 PASS, 77 FAIL, 20 PARTIAL, 10 NOT RUN, 9 BLOCKED**. The additional historical 50 contain **40 BLOCKED and 10 FAIL**. These are historical campaign labels, not results of this local branch.
- `Canonical_Test_Ledger.json` supplies case titles, approved requirement IDs, original source sections and retained branch qualifications. `Historical_50_Case_Reconciliation.csv` and the regression plan explicitly prohibit turning an overlapping test or historical hash into PASS.
- The task list has local implementation checks for all P0/P1/P2 root groups. Those boxes do not establish exhaustive assertion coverage across these 342 cases. Stage-2 founder scenarios are additional checks, not extra canonical IDs silently added to the frozen 342.

Source identity at start of this reconciliation: backend upstream/main `a87736be97e90976bc76b5be89c6c8ecece10750`, frontend upstream/main `a4e812e8cea78c9d9d40884f9847d89be1404453`. These match the latest handoff orientation pins; earlier historical campaign pins differ and must retain their own evidence. The active local commits contain later remediation changes. Final local SHAs belong in the root task list after amendment.

## Available evidence and real prerequisites

The corrected local package `../HeyPorts_Claude_Developer_Handoff_Corrected (1)` includes frozen review registers, including A/assertion-register.json with 587 assertion records, source manifests and preservation corrections. These are available local historical evidence and must not be described as wholly missing. Its raw-archive hash register records prior archive hashes and Windows paths; that is not proof of a fresh local archive download.

The portable final developer ZIP states that 309 CI archives are intentionally excluded. `QA_Tests_and_Workflows/Verified_QA_File_Index.json` indexes 25 prior QA scripts/workflows by path/hash; that directory holds references rather than the full executable archived QA worktree. Current repository tests can run locally without those archives. Exact historical replay needs the corresponding archived script/artifact member when a case demands its original reproduction, not merely a matching filename in a register.

The corrected package preserves a provider restriction for the historical cross-principal credential sequence M09-01, payment-forgery/cross-owner sequence M10-01 and M12-05 author-impersonation negative branch. Its note expressly permits independent routine functional QA and forbids rerouting or rephrasing that deferred sequence. No product verdict is inferred from that restriction, and it is not a blanket block on all security or authorization tests.

External prerequisites that local passing tests cannot supply: independently controlled release verification; applicable approved provider-held testing access; actual nonproduction provider delivery receipts for live transport branches; archived CI retrieval/hash validation where required; named migration operator and staging backup/restore rehearsal; release-risk acceptance and separate production deployment authorization. Missing these does not stop ordinary isolated bug-fix verification.

## Concrete gaps found in this reconciliation

1. **PM-T12 rollout adapter was missing.** Added `scripts/rollout_port_registry.py`: exact existing port IDs, full expected identity/availability/metadata snapshot, explicit updates and evidence, current Super Admin actor, no-write preview, atomic apply/audit and idempotent rerun. It never creates, deletes, renames, merges, moves references or infers publication. `tests/test_port_registry_rollout.py` checks fixture inventory, call/agency links and saved report payload/hash preservation, initial Vizag-only visibility, denials and no-write preview. No real rollout was performed.
2. **TZ-T12** now distinguishes explicit unknown creation-time provenance on crew booking reads from a known UTC instant with an unknown port zone. No inference or historical backfill was performed.
3. **D08-T24** now retains the original publisher-rendered PDF and SHA-256 alongside the canonical payload. Existing snapshots without stored bytes remain payload-only. The digest checks byte integrity and does not certify that a client rendered the payload faithfully.
4. **Broad test green is lower-granularity evidence.** Unit/backend/browser suites need their actual observed assertions mapped to mandatory branch expectations, especially concurrency, external delivery, cross-view calendars and approved rollback. The tables below are an inventory and candidate index, not a replacement PASS ledger.

## Historical 50: current executable candidates

All rows retain their frozen status. Listed tests/routes are currently present source candidates verified by inspection. Except for the explicitly described new adapter checks, this agent did not re-execute or promote these canonical cases. The parent runs combined suites separately.

| Canonical case | Frozen historical result | Current local test candidates | Remaining case-level proof |
| --- | --- | --- | --- |
| D08-T01 | BLOCKED | `tests/test_sos_delivery_connected.py`<br>`tests/test_sos_delivery_store.py`<br>`tests/test_sos_record_before_alert.py` | Durable local provider-stub checks are executable. Actual external transport receipts/configuration are a separate integration prerequisite, not inferred from mocks. |
| D08-T03 | BLOCKED | `tests/test_sos_delivery_connected.py`<br>`tests/test_sos_delivery_store.py`<br>`tests/test_sos_record_before_alert.py` | Durable local provider-stub checks are executable. Actual external transport receipts/configuration are a separate integration prerequisite, not inferred from mocks. |
| D08-T04 | BLOCKED | `tests/test_sos_delivery_connected.py`<br>`tests/test_sos_delivery_store.py`<br>`tests/test_sos_record_before_alert.py` | Durable local provider-stub checks are executable. Actual external transport receipts/configuration are a separate integration prerequisite, not inferred from mocks. |
| D08-T05 | BLOCKED | `tests/test_sos_request_identity.py`<br>`tests/test_sos_identity_postgres.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T06 | FAIL | `tests/test_sos_actor_audit.py`<br>`tests/test_sos_closure_summary.py`<br>`tests/test_sos_crew_cancellation.py`<br>`tests/test_sos_vessel_scoping.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T07 | BLOCKED | `tests/test_sos_location_migration.py`<br>`../handoff-frontend/tests/crew-sos-response-order.spec.ts` | Capture-time/accuracy input exists; permission-denied, fresh-device and cached-fix browser variants need explicit branch evidence. |
| D08-T08 | BLOCKED | `tests/test_sos_actor_audit.py`<br>`tests/test_sos_closure_summary.py`<br>`tests/test_sos_crew_cancellation.py`<br>`tests/test_sos_vessel_scoping.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T09 | BLOCKED | `tests/test_sos_actor_audit.py`<br>`tests/test_sos_closure_summary.py`<br>`tests/test_sos_crew_cancellation.py`<br>`tests/test_sos_vessel_scoping.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T10 | BLOCKED | `tests/test_sos_actor_audit.py`<br>`tests/test_sos_closure_summary.py`<br>`tests/test_sos_crew_cancellation.py`<br>`tests/test_sos_vessel_scoping.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T11 | BLOCKED | `tests/test_sos_actor_audit.py`<br>`tests/test_sos_closure_summary.py`<br>`tests/test_sos_crew_cancellation.py`<br>`tests/test_sos_vessel_scoping.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T12 | BLOCKED | `../handoff-frontend/tests/crew-sos-response-order.spec.ts`<br>`../handoff-frontend/tests/sos-canonical-timeline.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T13 | BLOCKED | `../handoff-frontend/tests/crew-sos-response-order.spec.ts`<br>`../handoff-frontend/tests/sos-canonical-timeline.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T14 | FAIL | `tests/test_sos_actor_audit.py`<br>`tests/test_sos_closure_summary.py`<br>`tests/test_sos_crew_cancellation.py`<br>`tests/test_sos_vessel_scoping.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T15 | BLOCKED | `tests/test_sos_actor_audit.py`<br>`tests/test_sos_closure_summary.py`<br>`tests/test_sos_crew_cancellation.py`<br>`tests/test_sos_vessel_scoping.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T16 | BLOCKED | `tests/test_sos_actor_audit.py`<br>`tests/test_sos_closure_summary.py`<br>`tests/test_sos_crew_cancellation.py`<br>`tests/test_sos_vessel_scoping.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T17 | FAIL | `tests/test_sos_actor_audit.py`<br>`tests/test_sos_closure_summary.py`<br>`tests/test_sos_crew_cancellation.py`<br>`tests/test_sos_vessel_scoping.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T18 | BLOCKED | `tests/test_report_snapshots.py`<br>`tests/test_sos_actor_audit.py`<br>`../handoff-frontend/tests/sos-canonical-timeline.spec.ts` | Saved report payload IDs/hashes exist. Verify the SOS-specific note-correction branch and actual rendered old/new PDF bytes independently; incident-only payload checks are not an automatic SOS PDF PASS. |
| D08-T19 | BLOCKED | `tests/test_trip_lifecycle_guards.py`<br>`tests/test_crew_management_workflows.py`<br>`tests/test_shore_leave_report_metrics.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T20 | BLOCKED | `tests/test_trip_lifecycle_guards.py`<br>`tests/test_crew_management_workflows.py`<br>`tests/test_shore_leave_report_metrics.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T21 | BLOCKED | `tests/test_call_actuals.py`<br>`tests/test_sos_agent_suspension.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T23 | BLOCKED | `tests/test_company_disclosure_reports_http.py`<br>`tests/test_disclosure_request_window.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| D08-T24 | BLOCKED | `tests/test_retained_safety_report_pdf.py`<br>`tests/test_retained_safety_report_migration_postgres.py` | Original bytes survive an SOS note correction. Dedicated checks cover access, replay, immutability and rollback. |
| D08-T25 | FAIL | `tests/test_sos_delivery_connected.py`<br>`tests/test_sos_notification_scope.py`<br>`tests/test_sos_actor_audit.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| TZ-T01 | FAIL | `tests/test_tz01_record_zones.py`<br>`tests/test_tz04_role_screen_zones.py`<br>`../handoff-frontend/tests/role-screen-timezone.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| TZ-T02 | FAIL | `tests/test_tz01_record_zones.py`<br>`tests/test_tz04_role_screen_zones.py`<br>`../handoff-frontend/tests/role-screen-timezone.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| TZ-T03 | BLOCKED | `tests/test_tz01_record_zones.py`<br>`tests/test_tz04_role_screen_zones.py`<br>`../handoff-frontend/tests/role-screen-timezone.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| TZ-T04 | BLOCKED | `tests/test_call_port_preservation.py`<br>`../handoff-frontend/tests/per-call-timezone.spec.ts`<br>`../handoff-frontend/tests/vessel-edit-port-clock.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| TZ-T05 | BLOCKED | `tests/test_company_report_local_time.py`<br>`tests/test_welfare_port_calendar.py`<br>`tests/test_welfare_publication_port_calendar.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| TZ-T07 | FAIL | `tests/test_port_registry_and_timezone.py`<br>`../handoff-frontend/tests/port-local-clock.spec.ts`<br>`../handoff-frontend/tests/port-dedicated-editor.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| TZ-T08 | BLOCKED | `tests/test_report_snapshots.py`<br>`tests/test_port_time_and_sos.py`<br>`../handoff-frontend/tests/booking-history-frozen-clock.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| TZ-T09 | BLOCKED | `tests/test_company_report_local_time.py`<br>`tests/test_welfare_port_calendar.py`<br>`tests/test_welfare_publication_port_calendar.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| TZ-T10 | BLOCKED | `tests/test_provider_dashboard_and_eligibility.py` | Provider >50-record local-day check exists. Bind the separate driver midnight fixture; a provider Today counter is not equivalent driver acceptance. |
| TZ-T11 | BLOCKED | `tests/test_report_snapshots.py`<br>`tests/test_port_time_and_sos.py`<br>`../handoff-frontend/tests/booking-history-frozen-clock.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| TZ-T12 | FAIL | `tests/test_legacy_timestamp_provenance.py`<br>`../handoff-frontend/tests/legacy-timestamp-provenance.spec.ts` | Crew booking history and details cover known UTC, missing zone and explicitly unknown creation time. Other unmarked legacy records require source evidence. |
| TZ-T13 | BLOCKED | `tests/test_company_report_local_time.py`<br>`tests/test_welfare_port_calendar.py`<br>`tests/test_welfare_publication_port_calendar.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| TZ-T14 | FAIL | `tests/test_port_registry_and_timezone.py`<br>`../handoff-frontend/tests/port-local-clock.spec.ts`<br>`../handoff-frontend/tests/port-dedicated-editor.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| PM-T01 | BLOCKED | `tests/test_port_registry_and_timezone.py`<br>`tests/test_agent_port_entitlement.py`<br>`../handoff-frontend/tests/port-registry.spec.ts`<br>`../handoff-frontend/tests/port-dedicated-editor.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| PM-T02 | BLOCKED | `tests/test_port_registry_and_timezone.py`<br>`tests/test_agent_port_entitlement.py`<br>`../handoff-frontend/tests/port-registry.spec.ts`<br>`../handoff-frontend/tests/port-dedicated-editor.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| PM-T03 | BLOCKED | `tests/test_port_registry_and_timezone.py`<br>`tests/test_agent_port_entitlement.py`<br>`../handoff-frontend/tests/port-registry.spec.ts`<br>`../handoff-frontend/tests/port-dedicated-editor.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| PM-T04 | BLOCKED | `tests/test_port_registry_and_timezone.py`<br>`tests/test_agent_port_entitlement.py`<br>`../handoff-frontend/tests/port-registry.spec.ts`<br>`../handoff-frontend/tests/port-dedicated-editor.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| PM-T05 | BLOCKED | `tests/test_port_registry_and_timezone.py`<br>`tests/test_agent_port_entitlement.py`<br>`../handoff-frontend/tests/port-registry.spec.ts`<br>`../handoff-frontend/tests/port-dedicated-editor.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| PM-T06 | BLOCKED | `tests/test_port_registry_and_timezone.py`<br>`tests/test_agent_port_entitlement.py`<br>`../handoff-frontend/tests/port-registry.spec.ts`<br>`../handoff-frontend/tests/port-dedicated-editor.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| PM-T07 | BLOCKED | `tests/test_port_registry_and_timezone.py`<br>`tests/test_agent_port_entitlement.py`<br>`../handoff-frontend/tests/port-registry.spec.ts`<br>`../handoff-frontend/tests/port-dedicated-editor.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| PM-T08 | FAIL | `tests/test_port_registry_and_timezone.py`<br>`tests/test_agent_port_entitlement.py`<br>`../handoff-frontend/tests/port-registry.spec.ts`<br>`../handoff-frontend/tests/port-dedicated-editor.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| PM-T09 | BLOCKED | `tests/test_port_registry_and_timezone.py`<br>`tests/test_agent_port_entitlement.py`<br>`../handoff-frontend/tests/port-registry.spec.ts`<br>`../handoff-frontend/tests/port-dedicated-editor.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| PM-T10 | BLOCKED | `tests/test_port_registry_and_timezone.py`<br>`tests/test_agent_port_entitlement.py`<br>`../handoff-frontend/tests/port-registry.spec.ts`<br>`../handoff-frontend/tests/port-dedicated-editor.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| PM-T11 | BLOCKED | `tests/test_port_registry_and_timezone.py`<br>`tests/test_agent_port_entitlement.py`<br>`../handoff-frontend/tests/port-registry.spec.ts`<br>`../handoff-frontend/tests/port-dedicated-editor.spec.ts` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |
| PM-T12 | BLOCKED | `tests/test_port_registry_rollout.py` | New reviewed-subset adapter is exercised on disposable fixtures only. Production backup/restore, named operator and actual approved rollout are not executed. |
| D08-T26 | BLOCKED | `tests/test_sos_location_migration.py`<br>`../handoff-frontend/tests/crew-sos-response-order.spec.ts` | Capture-time/accuracy input exists; permission-denied, fresh-device and cached-fix browser variants need explicit branch evidence. |
| D08-T27 | BLOCKED | `tests/test_sos_delivery_connected.py`<br>`tests/test_sos_notification_scope.py`<br>`tests/test_sos_actor_audit.py` | Exact case fixture and all mandatory branch assertions still require independent case-level review. |

## Complete 342-case inventory

Every frozen canonical ID appears once below. “Explicit ID mention” means a current test file literally names the case ID; it is a discovery aid only. No keyword or filename match is converted into an acceptance verdict. Cases without literal IDs may have substantial functional coverage, but require semantic assertion mapping. Conversely, a literal mention may cover only one branch. All new canonical acceptance statuses remain **not adjudicated by this reconciliation**.

| Case | Approved scenario | Frozen verdict | Current test files with explicit ID mention (candidate only) |
| --- | --- | --- | --- |
| M01-01 | Master creation and canonical linkage | PASS | No literal ID; inspect semantic family coverage |
| M01-02 | Master checksum parity | PASS | `tests/test_vessel_edit_and_return.py` |
| M01-03 | Legacy IMO variants | PASS | `tests/test_vessel_edit_and_return.py` |
| M01-04 | Concurrent create of same hull | PASS | No literal ID; inspect semantic family coverage |
| M01-05 | Concurrent master edits | PASS | No literal ID; inspect semantic family coverage |
| M01-06 | IMO correction with claim | FAIL | No literal ID; inspect semantic family coverage |
| M01-07 | Archive and attempted hard delete | PASS | No literal ID; inspect semantic family coverage |
| M01-08 | Public directory cannot grant entitlement | PASS | No literal ID; inspect semantic family coverage |
| M02-01 | Five-hour and ETD boundaries | PASS | No literal ID; inspect semantic family coverage |
| M02-02 | Future ETA and late overlap | PASS | No literal ID; inspect semantic family coverage |
| M02-03 | Inverted or missing voyage times | PASS | No literal ID; inspect semantic family coverage |
| M02-04 | Edit ETA after onboarding | FAIL | No literal ID; inspect semantic family coverage |
| M02-05 | Port local time round trip | FAIL | No literal ID; inspect semantic family coverage |
| M02-06 | Extend ETD with active ride | PASS | No literal ID; inspect semantic family coverage |
| M02-07 | ETD rollover and estimate edit leave membership intact | PASS | No literal ID; inspect semantic family coverage |
| M02-08 | Terminal call cannot reopen on edit | PASS | No literal ID; inspect semantic family coverage |
| M02-09 | Return after two historical calls | PASS | No literal ID; inspect semantic family coverage |
| M02-10 | Close while ride is active | FAIL | No literal ID; inspect semantic family coverage |
| M02-11 | Legacy event boundaries | PASS | No literal ID; inspect semantic family coverage |
| M02-12 | Historical reconciliation optimistic guard | PASS | No literal ID; inspect semantic family coverage |
| M03-01 | Public agent enrollment authority | FAIL | No literal ID; inspect semantic family coverage |
| M03-02 | Agent changes own port | FAIL | `tests/test_call_port_preservation.py` |
| M03-03 | Cross-agent direct access matrix | FAIL | No literal ID; inspect semantic family coverage |
| M03-04 | Admin agency matching and fallback | FAIL | No literal ID; inspect semantic family coverage |
| M03-05 | Live agency handover with historical attribution | PASS | No literal ID; inspect semantic family coverage |
| M03-06 | Unlink and re-onboard from different agency | FAIL | No literal ID; inspect semantic family coverage |
| M03-07 | Company claim boundary and identity | FAIL | No literal ID; inspect semantic family coverage |
| M03-08 | Company claim overlap and parallel approval | PASS | No literal ID; inspect semantic family coverage |
| M03-09 | Current Calls anomaly replay | FAIL | No literal ID; inspect semantic family coverage |
| M03-10 | Company access revoked and sessions stale | PASS | No literal ID; inspect semantic family coverage |
| M04-01 | Manifest preview format matrix | PASS | No literal ID; inspect semantic family coverage |
| M04-02 | Manifest confirmation atomicity | FAIL | No literal ID; inspect semantic family coverage |
| M04-03 | Bulk upload retry and concurrent upsert | PASS | No literal ID; inspect semantic family coverage |
| M04-04 | Manifest before and after signup | FAIL | No literal ID; inspect semantic family coverage |
| M04-05 | Registration with reused passport or different name | FAIL | No literal ID; inspect semantic family coverage |
| M04-06 | Passport validation across intake paths | FAIL | `tests/test_registration_otp_recovery.py` |
| M04-07 | Duplicate registered passport and retry | PASS | `tests/test_registration_otp_recovery.py`<br>`tests/test_registration_passport_lock_postgres.py` |
| M04-08 | Sign-on followed by actual manifest endpoints | PASS | `tests/test_module04_identity_routes.py` |
| M04-09 | Movement preparation versus confirmation | PASS | No literal ID; inspect semantic family coverage |
| M04-10 | Sign-off during live booking | PASS | No literal ID; inspect semantic family coverage |
| M04-11 | Sign-off authorization after ETD | PASS | No literal ID; inspect semantic family coverage |
| M04-12 | Multiple active memberships and tampering | PASS | No literal ID; inspect semantic family coverage |
| M04-13 | Transfer between vessels preserves history | PASS | No literal ID; inspect semantic family coverage |
| M04-14 | Late signup and historical identity review | PASS | No literal ID; inspect semantic family coverage |
| M04-15 | Shore-pass validity and entitlement precedence | PASS | No literal ID; inspect semantic family coverage |
| M04-16 | Booking retry across closure | PASS | No literal ID; inspect semantic family coverage |
| M04-17 | Crew unlink retains history and does not sign off | PASS | No literal ID; inspect semantic family coverage |
| M04-18 | Signup linkage transaction recovery | PASS | `tests/test_crew_hpid_and_signup_linkage.py` |
| X01-01 | ETD expiry before agent dashboard read | PASS | No literal ID; inspect semantic family coverage |
| X01-02 | Transfer rejects stale call and passengers | PASS | No literal ID; inspect semantic family coverage |
| X01-03 | Assignment-bound port rules after transfer | FAIL | No literal ID; inspect semantic family coverage |
| X01-04 | Concurrency at booking admission cutoff | FAIL | No literal ID; inspect semantic family coverage |
| X01-05 | SOS attribution after agency change | PASS | No literal ID; inspect semantic family coverage |
| X01-06 | Same passport with conflicting nationality | FAIL | No literal ID; inspect semantic family coverage |
| X01-07 | SOS delivery before a failed commit | PASS | No literal ID; inspect semantic family coverage |
| X01-08 | Exact trip selection and active SOS deduplication | PASS | No literal ID; inspect semantic family coverage |
| X01-09 | Deliberate departure at the recorded ETD | PASS | No literal ID; inspect semantic family coverage |
| D08-T01 | D08-T01 | None | No literal ID; inspect semantic family coverage |
| D08-T03 | D08-T03 | None | No literal ID; inspect semantic family coverage |
| D08-T04 | D08-T04 | None | No literal ID; inspect semantic family coverage |
| D08-T05 | D08-T05 | None | No literal ID; inspect semantic family coverage |
| D08-T06 | D08-T06 | None | No literal ID; inspect semantic family coverage |
| D08-T07 | D08-T07 | None | No literal ID; inspect semantic family coverage |
| D08-T08 | D08-T08 | None | No literal ID; inspect semantic family coverage |
| D08-T09 | D08-T09 | None | No literal ID; inspect semantic family coverage |
| D08-T10 | D08-T10 | None | No literal ID; inspect semantic family coverage |
| D08-T11 | D08-T11 | None | No literal ID; inspect semantic family coverage |
| D08-T12 | D08-T12 | None | No literal ID; inspect semantic family coverage |
| D08-T13 | D08-T13 | None | No literal ID; inspect semantic family coverage |
| D08-T14 | D08-T14 | None | No literal ID; inspect semantic family coverage |
| D08-T15 | D08-T15 | None | No literal ID; inspect semantic family coverage |
| D08-T16 | D08-T16 | None | No literal ID; inspect semantic family coverage |
| D08-T17 | D08-T17 | None | No literal ID; inspect semantic family coverage |
| D08-T18 | D08-T18 | None | No literal ID; inspect semantic family coverage |
| D08-T19 | D08-T19 | None | No literal ID; inspect semantic family coverage |
| D08-T20 | D08-T20 | None | No literal ID; inspect semantic family coverage |
| D08-T21 | D08-T21 | None | No literal ID; inspect semantic family coverage |
| D08-T23 | D08-T23 | None | No literal ID; inspect semantic family coverage |
| D08-T24 | D08-T24 | None | No literal ID; inspect semantic family coverage |
| D08-T25 | D08-T25 | None | No literal ID; inspect semantic family coverage |
| TZ-T01 | TZ-T01 | None | No literal ID; inspect semantic family coverage |
| TZ-T02 | TZ-T02 | None | No literal ID; inspect semantic family coverage |
| TZ-T03 | TZ-T03 | None | No literal ID; inspect semantic family coverage |
| TZ-T04 | TZ-T04 | None | No literal ID; inspect semantic family coverage |
| TZ-T05 | TZ-T05 | None | No literal ID; inspect semantic family coverage |
| TZ-T07 | TZ-T07 | None | No literal ID; inspect semantic family coverage |
| TZ-T08 | TZ-T08 | None | No literal ID; inspect semantic family coverage |
| TZ-T09 | TZ-T09 | None | No literal ID; inspect semantic family coverage |
| TZ-T10 | TZ-T10 | None | No literal ID; inspect semantic family coverage |
| TZ-T11 | TZ-T11 | None | No literal ID; inspect semantic family coverage |
| TZ-T12 | TZ-T12 | None | No literal ID; inspect semantic family coverage |
| TZ-T13 | TZ-T13 | None | No literal ID; inspect semantic family coverage |
| TZ-T14 | TZ-T14 | None | No literal ID; inspect semantic family coverage |
| HP-T01 | HP-T01 | FAIL | No literal ID; inspect semantic family coverage |
| HP-T02 | HP-T02 | PASS | No literal ID; inspect semantic family coverage |
| HP-T04 | HP-T04 | FAIL | No literal ID; inspect semantic family coverage |
| HP-T05 | HP-T05 | FAIL | No literal ID; inspect semantic family coverage |
| HP-T06 | HP-T06 | PASS | No literal ID; inspect semantic family coverage |
| HP-T07 | HP-T07 | PASS | No literal ID; inspect semantic family coverage |
| HP-T08 | HP-T08 | PASS | No literal ID; inspect semantic family coverage |
| HP-T09 | HP-T09 | PASS | `tests/test_module04_identity_routes.py` |
| HP-T10 | HP-T10 | FAIL | No literal ID; inspect semantic family coverage |
| HP-T11 | HP-T11 | PASS | `tests/test_module04_identity_routes.py` |
| HP-T12 | HP-T12 | PASS | No literal ID; inspect semantic family coverage |
| HP-T13 | HP-T13 | FAIL | No literal ID; inspect semantic family coverage |
| HP-T14 | HP-T14 | PASS | `tests/test_module04_identity_routes.py` |
| HP-T15 | HP-T15 | FAIL | No literal ID; inspect semantic family coverage |
| HP-T16 | HP-T16 | PASS | No literal ID; inspect semantic family coverage |
| HP-T17 | HP-T17 | PASS | `tests/test_module04_identity_routes.py` |
| HP-T18 | HP-T18 | PASS | `tests/test_module04_identity_routes.py` |
| X01-10 | X01-10 | PASS | `tests/test_call_actuals.py`<br>`../handoff-frontend/tests/vessel-call-actuals.spec.ts` |
| X01-11 | X01-11 | FAIL | No literal ID; inspect semantic family coverage |
| X01-12 | X01-12 | PASS | No literal ID; inspect semantic family coverage |
| X01-13 | X01-13 | PASS | No literal ID; inspect semantic family coverage |
| PM-T01 | Create a genuinely new hidden port | None | No literal ID; inspect semantic family coverage |
| PM-T02 | Edit existing port without replacing it | None | No literal ID; inspect semantic family coverage |
| PM-T03 | Activate an existing hidden port | None | No literal ID; inspect semantic family coverage |
| PM-T04 | Manage a no-call port and reject invalid geography | None | No literal ID; inspect semantic family coverage |
| PM-T05 | Publish an active port to crew | None | No literal ID; inspect semantic family coverage |
| PM-T06 | Hide an active port and reject stale new selection | None | No literal ID; inspect semantic family coverage |
| PM-T07 | Deactivate a port with an ongoing trip and SOS | None | No literal ID; inspect semantic family coverage |
| PM-T08 | Filter Super Admin operational screens | None | No literal ID; inspect semantic family coverage |
| PM-T09 | Enforce registry role and atomic edits | None | No literal ID; inspect semantic family coverage |
| PM-T10 | Keep global administration global | None | No literal ID; inspect semantic family coverage |
| PM-T11 | Bind published port timezone to call history | None | No literal ID; inspect semantic family coverage |
| PM-T12 | Preserve existing port inventory at rollout | None | `tests/test_port_registry_rollout.py` |
| X01-14 | New voyage and booking with untouched legacy history | PASS | No literal ID; inspect semantic family coverage |
| D08-T26 | Persist fresh GPS capture metadata | None | No literal ID; inspect semantic family coverage |
| D08-T27 | Preserve Resolved Today and response time KPIs | None | No literal ID; inspect semantic family coverage |
| HP-T19 | Register without a public assignment HPID | PASS | No literal ID; inspect semantic family coverage |
| HP-T20 | Distinguish genuine same call rejoin from mistaken sign off | FAIL | No literal ID; inspect semantic family coverage |
| M05-01 | Separate user and driver principals | PASS | No literal ID; inspect semantic family coverage |
| M05-02 | OTP validation failure retains recoverable signup | PASS | `tests/test_registration_otp_recovery.py` |
| M05-03 | Serialize OTP consumption and failed counters | FAIL | No literal ID; inspect semantic family coverage |
| M05-04 | OTP resend expiry and mail failure | FAIL | No literal ID; inspect semantic family coverage |
| M05-05 | Reset challenge cannot succeed twice | FAIL | No literal ID; inspect semantic family coverage |
| M05-06 | Pre-reset credentials and refresh replay | FAIL | No literal ID; inspect semantic family coverage |
| M05-07 | Protect profile identity and conflict privacy | FAIL | No literal ID; inspect semantic family coverage |
| M05-08 | Opaque-only HPID in crew account | PASS | `tests/test_crew_hpid_and_signup_linkage.py`<br>`../handoff-frontend/tests/crew-hpid-linkage-recovery.spec.ts` |
| M05-09 | Login limits and bearer parsing parity | FAIL | No literal ID; inspect semantic family coverage |
| M05-10 | Linkage failure remains visible after browser reload | PASS | `tests/test_crew_hpid_and_signup_linkage.py`<br>`../handoff-frontend/tests/crew-hpid-linkage-recovery.spec.ts` |
| M05-11 | Logout and account switch during refresh | PASS | No literal ID; inspect semantic family coverage |
| M06-01 | Facility scan context and replay | PASS | `tests/test_facility_scan_port_binding.py` |
| M06-02 | Shared port rules cannot be changed by foreign aggregator | PASS | No literal ID; inspect semantic family coverage |
| M06-03 | Venue review existence and rating validation | PASS | `tests/test_venue_reviews_disabled.py` |
| M06-04 | Public review response hides email and batches identity | PASS | No literal ID; inspect semantic family coverage |
| M06-05 | Concurrent pending pass generation and latest verify | PASS | `tests/test_shore_pass_generate_race.py` |
| M06-06 | Port or vessel change clears old marketplace context | FAIL | No literal ID; inspect semantic family coverage |
| M06-07 | Category detail, hours and incomplete records | FAIL | No literal ID; inspect semantic family coverage |
| M06-08 | Port interest requests and measured counts | PASS | `tests/test_port_interest_validation.py` |
| M06-09 | Bound planner work with growing inventories | PASS | No literal ID; inspect semantic family coverage |
| M06-10 | Verification does not count physical movement | PASS | No literal ID; inspect semantic family coverage |
| M06-11 | Private receipt and file boundary controls | PASS | No literal ID; inspect semantic family coverage |
| M06-12 | Exact pass boundary and unmanaged capability remain distinct | FAIL | No literal ID; inspect semantic family coverage |
| M07-01 | Package and transfer pricing parity | PASS | No literal ID; inspect semantic family coverage |
| M07-02 | Quote change and no rule | PASS | No literal ID; inspect semantic family coverage |
| M07-03 | Completed fare tamper and cross-owner denial | PASS | No literal ID; inspect semantic family coverage |
| M07-04 | Seat count and forged named passengers | FAIL | No literal ID; inspect semantic family coverage |
| M07-05 | Same-key concurrency and commit replay | PASS | No literal ID; inspect semantic family coverage |
| M07-06 | Browser reload after lost committed response | PASS | No literal ID; inspect semantic family coverage |
| M07-07 | Cancellation versus driver start | PARTIAL | No literal ID; inspect semantic family coverage |
| M07-08 | Port gate return exemption and timing | PASS | No literal ID; inspect semantic family coverage |
| M07-09 | Notification failure after committed booking | NOT RUN | No literal ID; inspect semantic family coverage |
| M07-10 | Payment order binding, mock forgery and terminal state | PASS | No literal ID; inspect semantic family coverage |
| M07-11 | Payment order provider succeeds before DB failure | PASS | No literal ID; inspect semantic family coverage |
| M07-12 | Invitation reactivation, privacy and terminal states | FAIL | No literal ID; inspect semantic family coverage |
| M07-13 | Alternate driver start and premature return completion | PASS | No literal ID; inspect semantic family coverage |
| M07-14 | Port deactivation at booking commit | FAIL | No literal ID; inspect semantic family coverage |
| M07-15 | Crew history bounded review hydration | PASS | No literal ID; inspect semantic family coverage |
| M07-16 | Review must target the assigned driver or visited stop | PASS | No literal ID; inspect semantic family coverage |
| M07-17 | Booking OTP is absent from generic provider and driver payloads | PASS | No literal ID; inspect semantic family coverage |
| M08-01 | Aggregator credential update authorization | FAIL | No literal ID; inspect semantic family coverage |
| M08-02 | Wrong-port, inactive and wrong-type acceptance | NOT RUN | No literal ID; inspect semantic family coverage |
| M08-03 | Two eligible providers accept concurrently | PARTIAL | No literal ID; inspect semantic family coverage |
| M08-04 | Reject only eligible requests and unify terminal result | BLOCKED | No literal ID; inspect semantic family coverage |
| M08-05 | Reject replay and simultaneous final declines | PARTIAL | No literal ID; inspect semantic family coverage |
| M08-06 | Active driver availability across existing assignments | PASS | No literal ID; inspect semantic family coverage |
| M08-07 | Assignment commit and magic-link failure recovery | PASS | No literal ID; inspect semantic family coverage |
| M08-08 | Concurrent driver choices cannot overwrite winner | PASS | No literal ID; inspect semantic family coverage |
| M08-09 | Inactive provider old-session access and onboarding | BLOCKED | No literal ID; inspect semantic family coverage |
| M08-10 | Driver reset without predictable credentials | PASS | No literal ID; inspect semantic family coverage |
| M08-11 | Dashboard pagination scope and port-local Today | FAIL | `tests/test_provider_dashboard_and_eligibility.py` |
| M08-12 | Driver deletion preserves trip attribution | PASS | `tests/test_driver_retirement.py`<br>`../handoff-frontend/tests/driver-retirement.spec.ts` |
| M08-13 | Agency transfer and direct cab driver status consistency | PASS | No literal ID; inspect semantic family coverage |
| X02-01 | Compromised provider identity cannot cross principal scope | PASS | No literal ID; inspect semantic family coverage |
| X02-02 | Anonymous seats and opaque booking owner HPID | FAIL | No literal ID; inspect semantic family coverage |
| X02-03 | Port publication switch spans marketplace and booking | FAIL | No literal ID; inspect semantic family coverage |
| X02-04 | Provider accept, Crew cancel and Driver active integrity | PARTIAL | No literal ID; inspect semantic family coverage |
| M05-12 | Password reset per-challenge attempts and shared-ship internet | FAIL | No literal ID; inspect semantic family coverage |
| M05-13 | Session revocation after credential change and account suspension | PASS | No literal ID; inspect semantic family coverage |
| M05-14 | Driver invitation is single-use time-limited and never plaintext | PASS | No literal ID; inspect semantic family coverage |
| M06-13 | Disable standalone QR and manual venue review writes; retain historical data | PASS | No literal ID; inspect semantic family coverage |
| M06-14 | Facility QR validates registered venue and canonical port without GPS obligation | PASS | `tests/test_facility_scan_port_binding.py` |
| M06-15 | Preserve +100 port-interest arithmetic and separate counts from movement | PASS | `tests/test_port_interest_validation.py` |
| M06-16 | Retain historical listings while new standalone reviews stay off | PASS | No literal ID; inspect semantic family coverage |
| M07-18 | Lock exact package quote at booking submission | FAIL | No literal ID; inspect semantic family coverage |
| M07-19 | Reject arbitrary client fare on creation and after completion | PASS | No literal ID; inspect semantic family coverage |
| M07-20 | Every started extra hour billed in full at boundaries | PASS | No literal ID; inspect semantic family coverage |
| M07-21 | Driver MagicLink Final Fare to Collect and consistent cross-role reads | PASS | No literal ID; inspect semantic family coverage |
| M07-22 | GPS required on every reached stop including added stops and final port | PASS | No literal ID; inspect semantic family coverage |
| M07-23 | Port reached vs direct Complete Ride: one return, one fare, one review | FAIL | No literal ID; inspect semantic family coverage |
| M07-24 | Booking owner only, immutable review and no second submission | PASS | `../handoff-frontend/tests/booking-owner-reviews.spec.ts` |
| M07-25 | Rate only reached MagicLink itinerary stops including manual additions | PASS | No literal ID; inspect semantic family coverage |
| M07-26 | Ride History allows remaining unrated stops without edit | PASS | No literal ID; inspect semantic family coverage |
| M07-27 | Partial facility review API failure is reported and retriable | PASS | No literal ID; inspect semantic family coverage |
| M07-28 | One unfinished booking guard across devices and direct API | PASS | No literal ID; inspect semantic family coverage |
| M07-29 | Concurrent new booking requests cannot both succeed | PASS | No literal ID; inspect semantic family coverage |
| M07-30 | Anonymous passenger seats are not individual crew or SOS identities | FAIL | No literal ID; inspect semantic family coverage |
| M07-31 | Payment routes cannot manufacture Paid state while online checkout deferred | PASS | No literal ID; inspect semantic family coverage |
| M08-14 | Only Central Super Admin can create aggregator profiles | PASS | No literal ID; inspect semantic family coverage |
| M08-15 | Super Admin toggles and multiple authorized agency associations persist | FAIL | `tests/test_provider_dashboard_and_eligibility.py`<br>`../handoff-frontend/tests/provider-eligibility-controls.spec.ts` |
| M08-16 | Direct crew request honors opt-in at listing, notifications and acceptance | BLOCKED | No literal ID; inspect semantic family coverage |
| M08-17 | Crew request absent when no opted-in eligible provider exists | FAIL | No literal ID; inspect semantic family coverage |
| M08-18 | Agency transfer goes only to selected authorized provider | BLOCKED | No literal ID; inspect semantic family coverage |
| M08-19 | Enforce agency authorization on create, reassignment and cross-port edits | BLOCKED | No literal ID; inspect semantic family coverage |
| M08-20 | Single-winner acceptance with eligibility and rejection enforcement | NOT RUN | No literal ID; inspect semantic family coverage |
| M08-21 | One decline leaves remaining eligible aggregator requests open | NOT RUN | No literal ID; inspect semantic family coverage |
| M08-22 | Single provider final rejection and two-provider last-decline parity | NOT RUN | No literal ID; inspect semantic family coverage |
| M08-23 | Previously declined provider and terminally rejected booking cannot be accepted | NOT RUN | No literal ID; inspect semantic family coverage |
| M08-24 | Changing aggregator eligibility cannot corrupt decline audience | FAIL | No literal ID; inspect semantic family coverage |
| M08-25 | Automatic cross-dashboard refresh and Already Accepted messages | FAIL | No literal ID; inspect semantic family coverage |
| M08-26 | Agent reassigns declined AgencyTransfer while preserving its history | BLOCKED | No literal ID; inspect semantic family coverage |
| M08-27 | Suspended provider loses every new privileged operation immediately | PARTIAL | No literal ID; inspect semantic family coverage |
| M08-28 | Suspension does not strand an active driver with crew | BLOCKED | No literal ID; inspect semantic family coverage |
| M08-29 | Driver deactivation preserves history and blocks new assignments | PASS | `tests/test_driver_retirement.py`<br>`../handoff-frontend/tests/driver-retirement.spec.ts` |
| M08-30 | Active driver retirement requires completion or audited handover | PASS | `tests/test_driver_retirement.py`<br>`../handoff-frontend/tests/driver-retirement.spec.ts` |
| M08-31 | Super Admin create/edit form and API schema must agree | FAIL | `../handoff-frontend/tests/provider-eligibility-controls.spec.ts` |
| M08-32 | Avoid adding driver calendar while preserving truthful assignment semantics | PASS | No literal ID; inspect semantic family coverage |
| X02-05 | Crew opt-in and agency-only aggregator isolation across dashboards | BLOCKED | No literal ID; inspect semantic family coverage |
| X02-06 | Cross-agency selector after authorization removal retains historical transfers | FAIL | `tests/test_provider_dashboard_and_eligibility.py` |
| X02-07 | One shared end-of-ride event drives fare, movement and reached reviews | FAIL | No literal ID; inspect semantic family coverage |
| X02-08 | Suspended private agency aggregator does not receive new transfer but finishes started one | BLOCKED | No literal ID; inspect semantic family coverage |
| X02-09 | Public aggregator update and stale tokens cannot seize provider accounts | PASS | No literal ID; inspect semantic family coverage |
| X02-10 | Port activation and aggregator authorization edits do not retroactively reassign active trips | FAIL | No literal ID; inspect semantic family coverage |
| M09-01 | Principal collision and refresh binding | NOT RUN | No literal ID; inspect semantic family coverage |
| M09-02 | Credential change and old sessions | FAIL | No literal ID; inspect semantic family coverage |
| M09-03 | OTP bypass and secret disclosure | PASS | No literal ID; inspect semantic family coverage |
| M09-04 | Competing starts across two entry points | NOT RUN | No literal ID; inspect semantic family coverage |
| M09-05 | Completion with and without GPS | PASS | No literal ID; inspect semantic family coverage |
| M09-06 | Reach and completion race preserves first return | PASS | No literal ID; inspect semantic family coverage |
| M09-07 | Driver onboarding and retirement access | PASS | No literal ID; inspect semantic family coverage |
| M09-08 | Terminal arrival and invalid bearer | FAIL | No literal ID; inspect semantic family coverage |
| M09-09 | Assignment failure and stale link | FAIL | `tests/test_magic_link_assignment_and_bearer.py` |
| M09-10 | Destination validation and concurrent append | PASS | No literal ID; inspect semantic family coverage |
| M09-11 | MagicLink lifecycle and payload | FAIL | `tests/test_magic_link_assignment_and_bearer.py` |
| M09-12 | Ride PIN shared attempt accounting across carriers | FAIL | No literal ID; inspect semantic family coverage |
| M10-01 | Mock prefix attack and cross-owner probe | NOT RUN | No literal ID; inspect semantic family coverage |
| M10-02 | Verify replay and downgrade | PASS | No literal ID; inspect semantic family coverage |
| M10-03 | Untrusted order amount and orphan failed order | PASS | No literal ID; inspect semantic family coverage |
| M10-04 | Locked price and rounding at first return | FAIL | `tests/test_booking_quote_notices_races.py` |
| M10-05 | Expense attachment access and cleanup | PASS | No literal ID; inspect semantic family coverage |
| M10-06 | Package pricing selection at booking submission | PASS | No literal ID; inspect semantic family coverage |
| M11-01 | Exact-call SOS in-app targeting | PASS | No literal ID; inspect semantic family coverage |
| M11-02 | Concurrent notification read | PASS | `tests/test_notification_read_race_and_paging.py` |
| M11-03 | Committed SOS delivery loss and per-recipient failure | FAIL | No literal ID; inspect semantic family coverage |
| M11-04 | Feed and unread list beyond hard cap | PASS | `tests/test_notification_read_race_and_paging.py` |
| M11-05 | Reminder dedup and failed provider outcome | PARTIAL | `tests/test_shore_pass_reminders.py` |
| M11-06 | Anonymous and wrong-port chat isolation | PASS | `tests/test_chat_port_eligibility.py` |
| M11-07 | Multiple sockets and cross-worker refresh | PASS | `tests/test_chat_transfer_history_and_presence.py` |
| M11-08 | Assignment and review message audience under retry | PARTIAL | No literal ID; inspect semantic family coverage |
| M12-01 | Duplicate SOS under race or lost response | PASS | No literal ID; inspect semantic family coverage |
| M12-02 | Crew cancel versus staff close and acknowledge | PASS | No literal ID; inspect semantic family coverage |
| M12-03 | Rollback before SOS persistence | PASS | No literal ID; inspect semantic family coverage |
| M12-04 | Eligibility boundary and mandatory GPS/email | PASS | No literal ID; inspect semantic family coverage |
| M12-05 | Incident author impersonation | NOT RUN | No literal ID; inspect semantic family coverage |
| M12-06 | Incident terminal update under contention | PASS | No literal ID; inspect semantic family coverage |
| M12-07 | Stale responder and closure evidence | PASS | No literal ID; inspect semantic family coverage |
| M12-08 | Case history no-change rules and scoped company disclosure | PASS | No literal ID; inspect semantic family coverage |
| M12-09 | Incident origin and restricted history after a new assignment | PASS | No literal ID; inspect semantic family coverage |
| X03-01 | Final return versus call closure and open SOS | PASS | No literal ID; inspect semantic family coverage |
| X03-02 | Historical routing and port-local evidence | PASS | No literal ID; inspect semantic family coverage |
| X03-03 | Agency transfer token isolation | FAIL | `tests/test_magic_link_assignment_and_bearer.py` |
| M09-13 | Pre-start transfer bearer after provider suspension | PASS | No literal ID; inspect semantic family coverage |
| M10-07 | Fail closed when a package quote cannot resolve | PASS | No literal ID; inspect semantic family coverage |
| M10-08 | Retained payment integration and expense isolation | PARTIAL | No literal ID; inspect semantic family coverage |
| M11-09 | Global chat pause on fresh and established sockets | PASS | No literal ID; inspect semantic family coverage |
| M11-10 | Original eligible join boundary and returning crew history | PASS | `tests/test_chat_transfer_history_and_presence.py`<br>`tests/test_chat_port_eligibility.py` |
| M12-10 | Fresh GPS acquisition and accuracy optionality | PASS | No literal ID; inspect semantic family coverage |
| M12-11 | Converge open Agent Admin and crew views against stale responses | FAIL | No literal ID; inspect semantic family coverage |
| M12-12 | Provider failure cannot masquerade as SOS delivery | FAIL | No literal ID; inspect semantic family coverage |
| M12-13 | Post-closure note handling and close-versus-add race | PASS | No literal ID; inspect semantic family coverage |
| M12-14 | Lost crew cancel response cannot cancel replacement case | PASS | No literal ID; inspect semantic family coverage |
| M12-15 | Historical safety snapshot access after agency suspension or correction | PASS | No literal ID; inspect semantic family coverage |
| M13-01 | Organization intake and verification | PASS | No literal ID; inspect semantic family coverage |
| M13-02 | Legacy direct member creation bypass | PASS | No literal ID; inspect semantic family coverage |
| M13-03 | Invitation identity, expiry and replay | PASS | `tests/test_company_invitation_delivery.py` |
| M13-04 | SMTP versus transaction failure | PARTIAL | No literal ID; inspect semantic family coverage |
| M13-05 | Fleet import, tenure and competing role | FAIL | No literal ID; inspect semantic family coverage |
| M13-06 | Overview evidence and call isolation | PASS | No literal ID; inspect semantic family coverage |
| M13-07 | Survey aggregation versus raw investigation | PASS | No literal ID; inspect semantic family coverage |
| M13-08 | Welfare comparison query amplification | PASS | `tests/test_welfare_feedback_http.py` |
| M13-09 | Escalation and approved scope enforcement | FAIL | No literal ID; inspect semantic family coverage |
| M13-10 | Hash-bound notes versus dynamic CALL ride scope | PASS | No literal ID; inspect semantic family coverage |
| M13-11 | Failure during report or disclosure artifact generation | PASS | `tests/test_company_disclosure_reports_http.py` |
| M13-12 | Saved report integrity and entitlement revocation | PASS | No literal ID; inspect semantic family coverage |
| M13-13 | Last admin, stale token and company suspend | PASS | No literal ID; inspect semantic family coverage |
| M13-14 | One active company under concurrent self-registration | PASS | No literal ID; inspect semantic family coverage |
| M13-15 | Reactivation after a user changes companies | PASS | No literal ID; inspect semantic family coverage |
| M14-01 | Cross-port writes to shared configuration | FAIL | `tests/test_port_registry_and_timezone.py` |
| M14-02 | Registry lifecycle and safe rename | FAIL | No literal ID; inspect semantic family coverage |
| M14-03 | Agency profile rules versus global defaults | PASS | No literal ID; inspect semantic family coverage |
| M14-04 | Global versus selected port on list and detail | FAIL | No literal ID; inspect semantic family coverage |
| M14-05 | DST gap, fold and historical rendering | FAIL | No literal ID; inspect semantic family coverage |
| M14-06 | Legacy aliases and disclosure of data quality | FAIL | No literal ID; inspect semantic family coverage |
| M15-01 | Five areas and support navigation | PASS | No literal ID; inspect semantic family coverage |
| M15-02 | Demo to Live while generating export | PASS | No literal ID; inspect semantic family coverage |
| M15-03 | Overview filters, suppression and geography | PASS | No literal ID; inspect semantic family coverage |
| M15-04 | Port operations return and estimate semantics | PASS | No literal ID; inspect semantic family coverage |
| M15-05 | Org-local facility onboarding and simulated roles | PASS | No literal ID; inspect semantic family coverage |
| M15-06 | Visit duration, unmatched scans and small cells | PASS | No literal ID; inspect semantic family coverage |
| M15-07 | Participation denominators and inference protection | PASS | No literal ID; inspect semantic family coverage |
| M15-08 | PDF, accessible HTML, workbook and scope labeling | PASS | No literal ID; inspect semantic family coverage |
| M15-09 | Revoked simulated role during report build | PASS | No literal ID; inspect semantic family coverage |
| M15-10 | Report failures and input validation in Demo | PASS | `../handoff-frontend/tests/welfare-demo-pdf-retry.spec.ts` |
| M16-01 | Fresh entitlements on JWT, magic link and WebSocket | FAIL | No literal ID; inspect semantic family coverage |
| M16-02 | Exact-origin browser allowlist | PARTIAL | No literal ID; inspect semantic family coverage |
| M16-03 | Constraint readiness after startup DDL failure | PASS | No literal ID; inspect semantic family coverage |
| M16-04 | Migration replay, legacy branches and rollback | PARTIAL | No literal ID; inspect semantic family coverage |
| M16-05 | Upload type, length and processing checks | PASS | No literal ID; inspect semantic family coverage |
| M16-06 | Private reference and storage isolation | PARTIAL | No literal ID; inspect semantic family coverage |
| M16-07 | Reminder restart and uncertain provider acknowledgement | PARTIAL | `tests/test_shore_pass_reminders.py` |
| M16-08 | Privacy request state and protected records | PASS | No literal ID; inspect semantic family coverage |
| M16-09 | Integration egress and operational isolation | PARTIAL | No literal ID; inspect semantic family coverage |
| M16-10 | Performance, lock and restart boundaries | PARTIAL | No literal ID; inspect semantic family coverage |
| X04-01 | Master→claim→visibility | PASS | No literal ID; inspect semantic family coverage |
| X04-02 | Agency handover and historical attribution | PARTIAL | No literal ID; inspect semantic family coverage |
| X04-03 | Hide or deactivate without disrupting existing rides | FAIL | No literal ID; inspect semantic family coverage |
| X04-04 | Deactivation while crew ashore and SOS open | PASS | No literal ID; inspect semantic family coverage |
| X04-05 | Crew identity transitions and institutional separation | PASS | No literal ID; inspect semantic family coverage |
| X04-06 | Final return and measured reboarding | PARTIAL | No literal ID; inspect semantic family coverage |
| X04-07 | Escalation and restricted sharing | FAIL | No literal ID; inspect semantic family coverage |
| X04-08 | Revocation against existing read tokens | PASS | No literal ID; inspect semantic family coverage |
| X04-09 | Timezone correction with historical artifacts | FAIL | No literal ID; inspect semantic family coverage |
| X04-10 | Facility verification versus institutional visits | FAIL | `tests/test_generic_facility_directory.py` |
| X04-11 | Survey from Crew to privacy-safe views | PASS | No literal ID; inspect semantic family coverage |
| X04-12 | Quotes, fare and financial semantics | PASS | No literal ID; inspect semantic family coverage |
| X04-13 | Complete SOS closure lock and retained exports | PASS | No literal ID; inspect semantic family coverage |
| X04-14 | Revocation fan-out across transport, chat and reports | FAIL | No literal ID; inspect semantic family coverage |
| X04-15 | Demo and Live mode while export pending | PASS | No literal ID; inspect semantic family coverage |
| X04-16 | Migration readiness across role, identity and geography | PARTIAL | No literal ID; inspect semantic family coverage |
| X04-17 | Provider/render failure and authoritative state | PARTIAL | No literal ID; inspect semantic family coverage |
| X04-18 | Concurrent authoritative transitions | PARTIAL | No literal ID; inspect semantic family coverage |

## Evidence capture for a new canonical verdict

For each executed case, retain the exact new backend/frontend SHA, test name and fixture identity, approved expected assertion, observed API/DB/UI values, zero-write denial evidence, audit actor/evidence, retained IDs/history, concurrency outcome when applicable and artifact hash. Register conditional/external branches explicitly rather than omit them. Independent release review decides canonical PASS; source presence, local commit completion and aggregate test counts are not substitutes.

Source inventory checksums (frozen inputs unchanged):

- `Canonical_342_Coverage.csv`: SHA256 `83d7a571004893312dd57118e7381d3c05e21414da6beb303ddc5424aa678b0d`
- `Historical_50_Case_Reconciliation.csv`: SHA256 `3fd1a3cc7bd971b4552c6f8634dca43e1f3c2073042f517a37f7afb59f87630f`
- `Canonical_Test_Ledger.json`: SHA256 `51fc8bfb2c9d7278f0c4c7155434e472d83f73e12a179ba2cbc6a6bb18dd94ad`
- `Regression_and_Acceptance_Plan.md`: SHA256 `e228f6aae4e5bffe4c80ac49a58e6e90e31ebc0b18eed426496617de114c3570`
