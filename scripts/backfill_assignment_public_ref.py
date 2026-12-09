"""Issue opaque references only to an explicitly verified assignment subset.

Dry run by default. A bare preview reports missing counts without changing data.
Scoped preview and apply require the exact reviewed IDs, a Super Admin actor,
evidence reference and reason. Existing references and all assignment history
remain unchanged. Apply and its per-assignment audit records commit atomically.

Usage (from onemarinex-backend/):
    PYTHONPATH=. python scripts/backfill_assignment_public_ref.py
    PYTHONPATH=. python scripts/backfill_assignment_public_ref.py \
        --assignment-id 12 --assignment-id 34 --actor-user-id 1 \
        --evidence-reference CASE-123 --reason 'Verified original call records'
    # Add --apply to the reviewed scoped preview command to write.
"""
import argparse
import sys

import app.db.base  # noqa: F401 — registers every model on Base

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.db.session import SessionLocal
from app.services.assignment_ref import generate_assignment_ref

# Attempts at a free value for one row before giving up. At 128 bits a single
# clash is already implausible; five in a row means something is wrong with the
# generator, not with luck, and the run should stop rather than spin.
_ATTEMPTS = 5


def _counts(db):
    row = db.execute(text(
        "SELECT count(*) AS total, "
        "count(*) FILTER (WHERE public_ref IS NULL) AS missing "
        "FROM crew_assignments"
    )).one()
    return row.total, row.missing


def _issue(db, assignment_id):
    """Give one row a reference. Returns False if the row was taken already.

    The unique index is the authority, not the pre-check: two runs against the
    same database would both see a free value and only one would win. A loser
    retries with a new value.
    """
    for _ in range(_ATTEMPTS):
        candidate = generate_assignment_ref()
        try:
            with db.begin_nested():
                updated = db.execute(text(
                    "UPDATE crew_assignments SET public_ref = :ref "
                    "WHERE id = :id AND public_ref IS NULL"
                ), {"ref": candidate, "id": assignment_id}).rowcount
        except IntegrityError:
            continue          # the value was taken between generating and writing
        return updated == 1   # 0 means another run reached this row first
    raise RuntimeError(
        f"Could not find an unused reference for assignment {assignment_id} "
        f"in {_ATTEMPTS} attempts"
    )


def verified_subset(db, assignment_ids, *, actor_user_id, evidence_reference, reason, apply=False):
    """Preview or issue references to exactly the operator's reviewed IDs."""
    from app.db.models.user import User
    from app.db.models.crew_assignment import CrewAssignment
    from app.db.models.shipping_company import CompanyAuditEvent

    if not assignment_ids or any(type(identifier) is not int or identifier < 1 for identifier in assignment_ids):
        raise ValueError("At least one positive verified assignment ID is required")
    if len(set(assignment_ids)) != len(assignment_ids):
        raise ValueError("Verified assignment IDs must be distinct")
    evidence_reference = (evidence_reference or "").strip()
    reason = (reason or "").strip()
    if not evidence_reference or len(evidence_reference) > 255 or len(reason) < 10 or len(reason) > 2000:
        raise ValueError("An evidence reference (1-255 characters) and reason (10-2000 characters) are required")
    actor_query = db.query(User).filter(User.id == actor_user_id)
    actor = (actor_query.with_for_update().one_or_none() if apply else actor_query.one_or_none())
    if actor is None or actor.role != "superadmin":
        raise ValueError("A current Super Admin actor is required")
    query = db.query(CrewAssignment).filter(CrewAssignment.id.in_(assignment_ids)).order_by(CrewAssignment.id)
    rows = query.with_for_update().all() if apply else query.all()
    if len(rows) != len(assignment_ids):
        raise ValueError("Every verified assignment ID must exist; no references were issued")

    planned = [row.id for row in rows if row.public_ref is None]
    if not apply:
        return planned
    written = []
    for row in rows:
        if row.public_ref is not None or not _issue(db, row.id):
            continue
        db.expire(row, ["public_ref"])
        reference = row.public_ref
        written.append(row.id)
        db.add(CompanyAuditEvent(
            actor_user_id=actor.id, target_type="crew_assignment", target_id=row.id,
            action="assignment_public_ref_backfilled",
            before_state={"public_ref": None, "vessel_call_id": row.vessel_call_id},
            after_state={"public_ref": reference, "vessel_call_id": row.vessel_call_id},
            evidence_type="verified_assignment_subset", evidence_reference=evidence_reference,
            reason=reason,
        ))
    db.flush()
    return written


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write only the explicit verified subset")
    parser.add_argument("--assignment-id", action="append", type=int, default=[], help="verified assignment ID; repeat for each reviewed row")
    parser.add_argument("--actor-user-id", type=int, help="Super Admin responsible for the review")
    parser.add_argument("--evidence-reference", help="reference to the evidence verifying this exact subset")
    parser.add_argument("--reason", help="reason for issuing the missing references")
    parser.add_argument("--batch", type=int, default=500, help="legacy preview batch size; scoped apply is atomic")
    parser.add_argument("--limit", type=int, default=None, help="legacy unscoped preview count limit")
    args = parser.parse_args(argv)

    if args.batch < 1:
        parser.error("--batch must be at least 1")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.apply and not args.assignment_id:
        parser.error("--apply requires explicit verified --assignment-id values; global backfill is prohibited")
    scoped = bool(args.assignment_id)
    if scoped and args.limit is not None:
        parser.error("--limit cannot change an explicitly verified subset")
    if scoped and (not args.actor_user_id or not args.evidence_reference or not args.reason):
        parser.error("Scoped preview/apply requires --actor-user-id, --evidence-reference and --reason")

    db = SessionLocal()
    try:
        if scoped:
            try:
                planned = verified_subset(db, args.assignment_id, actor_user_id=args.actor_user_id,
                    evidence_reference=args.evidence_reference, reason=args.reason, apply=args.apply)
            except ValueError as exc:
                parser.error(str(exc))
            if args.apply:
                db.commit()
                print(f"Wrote {len(planned)} reference(s) with retained audit.")
            else:
                print(f"Dry run. Would write {len(planned)} reference(s) for verified assignment IDs: {planned}")
            return 0
        total, missing = _counts(db)
        print(f"crew_assignments: {total}")
        print(f"without a reference: {missing}")
        planned = missing if args.limit is None else min(missing, args.limit)
        print(f"Dry run. {planned} missing reference(s); apply requires an explicit verified subset.")
        return 0
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
