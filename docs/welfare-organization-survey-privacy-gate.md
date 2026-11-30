# Live survey publication policy and release gates

The owner approved prospective frozen, closed port-local month publication. Older and
open-month survey results stay withheld in company and welfare analytics.
The first eligible month is the first complete month after activation at each port, using its reviewed local time zone.
Previously downloaded figures cannot be recalled. Organization survey endpoints now authorize participation and experience modules independently, require the survey/port scope, and read this same aggregate catalogue. Production publication remains gated by live release acceptance.

## Frozen aggregate cohorts with erasable personal links

The immutable catalogue contains cohort weights and screened aggregate events:
canonical local month label, port, vessel, frozen port time zone and public calendar boundaries, within-month order, allowlisted answers and
screened generic text. It contains no user IDs, source response IDs, exact source
timestamps or call IDs. A cohort contains at least the configured minimum distinct
people with an identical ordered monthly response profile, including duplicates.
The private, erasable ledger separately maps accounts to permanent cohorts and
records published source IDs to prevent republishing later source amendments.

Cohorts never split or shrink. In a later month, a cohort publishes only if every
original member contributes the same ordered monthly profile. Missing members,
rare answer/order patterns and inconsistent multiplicity withhold the affected
new canonical cells in full. A small or otherwise unsafe group at a cell also
withholds that entire cell, including overlapping safe groups. Unrelated safe
cohorts can continue. This is deliberately more conservative than separately
screening each question, month or tenant; a viewer cannot obtain a refined
subgroup of a previously disclosed cohort.

Publication stores one weighted aggregate event for each shared occurrence,
without expanding it into person rows. Reducers count each cohort's weight once
for distinct respondents and once per occurrence for response counts. Latest
answers use the latest experience month, then the frozen within-month source
update order. Multi-select answers count a cohort only once per category.

## Authorization and report contracts

Company access requires authorized claims covering the complete port-local month for
the event's vessel. The existing claim union and unique-IMO resolver remain the
source of authority; intervals cannot bridge gaps. Partial-month tenure never
subdivides a publication cohort. Country, port, vessel and calendar date selection can
only select complete month cells. Existing absolute reporting intervals retain their
instant meaning and select intersecting complete frozen local months; paired
local_start_date/local_end_date parameters explicitly select local calendar dates. Exact-call survey portions are withheld;
operational call figures remain available under their existing permissions.

All company summary, comparison, trend, vessel, feedback and report survey sinks
read the same frozen catalogue. Requests do not recompute eligibility over the
mutable global feedback universe. Empty and protected selections have the same
status, nullable counts and protected response shape. Synthetic demo fixtures
retain their explicit fictional empty-state presentation.

Saved survey-bearing reports must carry the current publication policy version
and matching support fingerprint. JSON, PDF preview and PDF/CSV downloads share
the same revalidation path. Older incompatible snapshots require regeneration.
An approved erasure does not recompute an aggregate from fewer remaining people;
its historical weight and values remain stable. Downloaded reports cannot be
recalled. Aggregate retention is a product privacy design, not a claim of legal
anonymity or full compliance.

## Approved survey erasure fulfillment

An approved privacy request's FULFILLED transition transactionally:

1. Locks the same publication policy row used by the publisher, then the account.
2. Permanently embargoes the affected cohort from new publication.
3. Deletes that person's survey feedback and private publication ledger entries.
4. Sets a minimal account publication opt-out, containing no feedback/history link.
5. Records successful fulfillment only after those changes succeed.

Surviving members keep their cohort mapping, so they cannot be recycled into a
fresh cohort after another member's erasure. The opted-out account cannot reenter
as a new contributor. Unrelated cohorts remain eligible. Previously published
aggregate events retain their weights and screened values without personal
links. Requests, approvals and unauthorized attempts erase nothing. Failure or
rollback restores the request, source records, private ledger and embargo as one
transaction. Other approved data categories still follow the existing operator
procedure; this survey hook does not erase operational, immigration or safety
records.

## Operations and remaining live release gates

The additive r4 migration creates the catalogue and private ledger, adds the
account publication preference, and installs PostgreSQL UPDATE/DELETE guards on
the policy, month, cohort, aggregate event and embargo tables. It does not activate
publication. Activation and publication fail closed on PostgreSQL unless all
five enabled immutability triggers are present; startup create_all is insufficient.
Downgrade retains aggregate disclosure history and opt-outs. Rolling the
application back must never re-enable old mutable-source survey sinks.

The publisher serializes month labels and erasures on the policy singleton.
A label is released only after its local month has closed at every eligible port.
India and New York can therefore have different absolute interval boundaries,
including daylight-saving transitions. Unknown, conflicting or invalid time zones
never publish; frozen historical zones cannot be relabeled by later configuration.
The unshipped universal-month fixture is refused rather than migrated by guessing
local attribution; publication policy version 3 identifies the new semantics. It finalizes
one eligible closed month atomically, including an empty month marker so late
submissions cannot amend a release. Concurrent first activation cannot reset the
singleton. No operational command has been run against production. The operator
CLI stays disabled while integration verification and live release gates remain
incomplete. Production activation requires the reviewed deployment sequence and
live sign-off; the demo-only human-gate deferral does not cover live release.

Focused verification covers frozen ordering and multiplicity, source amendments,
late arrivals, missing members, weighted distinct unions, full-month tenure,
unique-IMO ambiguity, erasure/rollback, opted-out reentry, unrelated continuing
cohorts, concurrent publishers, publisher/erasure serialization, migration retry
and PostgreSQL immutability. Organization survey scope integration is covered by HTTP and PostgreSQL request
tests. End-to-end live product acceptance and the live human review gates remain
outstanding.
