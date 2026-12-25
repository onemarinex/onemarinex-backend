# Shore-leave closing-call metrics

The agent view is one call. Company reports sum closing-call snapshots for
vessels covered by the company's accepted relationship at the snapshot time.
The organisation endpoint sums calls by approved port, irrespective of agency.
A company event is included only if the company also held the vessel at the
event time. A call with no recorded assignments has an unknown complement.

## Definitions

* Closed calls are attributed to the period containing their recorded end.
  Open calls have provisional per-call snapshots and are excluded from the
  final company closing-call total.
* Onboard is the deduplicated recorded complement immediately before closure.
  Explicit sign-offs are excluded; unconfirmed sign-ons are excluded.
  A row ended exactly at call closure without a sign-off remains in the
  closing complement.
* Eligible is the recorded eligibility flag on those assignments. The database
  does not retain flag-change history, so past values cannot be reconstructed.
* Passenger seats include started qualifying cab bookings and started or
  completed agency TRANSFER records with crew assignment IDs for the same
  call. Cancelled bookings, OTHER passengers and SIGN_ON / SIGN_OFF / ONWARD
  agency transfers are excluded. A repeat passenger can contribute again.
* Participation percentage is seats / closing onboard complement * 100.
  This is a seat-based measure and can exceed 100%. It is not the percentage
  of unique people who went ashore. Do not sum percentages across calls.
* Unmanaged self-selected assignments are included as recorded, and are not
  independently verified. They do not establish the vessel's full complement.
  Missing records cannot be inferred from bookings or survey responses.
* Survey satisfaction remains based on separately published, voluntary
  survey responses and its existing privacy rules. It is not inferred from
  passenger seats.

For example, calls with 20 and 25 crew, 10 and 12 eligible, and 10 and 5
passenger seats produce 45 onboard, 22 eligible, 15 seats and 33.33%.

## API and rollout

Company call metrics and report payloads expose `shore_leave_rollup`. Agent
reports expose the same field. Existing operational analytics and survey fields
retain their own definitions; clients should use the new field for closing-call
totals and label seats accurately.

The organisation endpoint is
`GET /api/v1/welfare/organizations/{organization_id}/shore-leave-month?month=YYYY-MM`.
It accepts an optional approved `port_id`. It requires explicit `overview`
module, `crew_aggregate` category and `port` aggregate level, reviewed
geography, and active membership. Only closed local months are returned.
Port results with fewer than the configured minimum distinct linked profiles
are withheld, as are totals if any selected port is withheld. This endpoint
does not export individual records. Existing survey publication rules remain
unchanged.

Before release, update the web clients to display the new fields and labels,
review the new scope grant and privacy behaviour, and run the PostgreSQL,
HTTP and export regression suites. No database migration is included.
