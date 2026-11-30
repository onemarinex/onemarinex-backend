"""F16-01/02/03 release readiness evidence. Read-only: it never writes.

  python scripts/release_readiness_check.py --api https://api.heyports.com \
      --origin https://heyports.com [--database-url postgresql://...] [--spaces]

Checks:
  schema  (--database-url)  claim exclusion guards are present, enabled and
                            correctly defined (catalog semantics, F16-01), and
                            every model column exists.
  cors    (--api)           the frontend origin is allowed with credentials and
                            a lookalike *.ondigitalocean.app origin is refused
                            (F16-02).
  upload  (--api)           unauthenticated upload and private-file reads are
                            refused, and private reads carry nosniff (F16-03).
  spaces  (--spaces)        with SPACES_* set, the bucket grants nothing to
                            AllUsers (F16-03 bucket posture).

Exit code 0 only when every check that ran passed.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

LOOKALIKE = "https://attacker-heyports.ondigitalocean.app"


def _request(method, url, headers=None, data=None):
    req = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}


def check_cors(api, origin):
    def preflight(candidate):
        return _request("OPTIONS", f"{api}/api/v1/auth/me", {
            "Origin": candidate, "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization"})[1]

    allowed = preflight(origin)
    refused = preflight(LOOKALIKE)
    return {
        "frontend origin allowed with credentials":
            allowed.get("access-control-allow-origin") == origin
            and allowed.get("access-control-allow-credentials") == "true",
        "lookalike DigitalOcean origin refused": refused.get("access-control-allow-origin") != LOOKALIKE,
    }


def check_upload(api):
    upload, _ = _request("POST", f"{api}/api/v1/files/upload", {"Content-Type": "application/json"}, b"{}")
    private, headers = _request("GET", f"{api}/api/v1/files/private/readiness-check-not-a-token")
    return {
        "unauthenticated upload refused": upload in (401, 403),
        "unknown private file refused": private in (401, 403, 404),
        "private read sends nosniff or refuses before content": private != 200
        or headers.get("x-content-type-options") == "nosniff",
    }


def check_schema(database_url):
    os.environ["DATABASE_URL"] = database_url
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from sqlalchemy.orm import Session

    from app.db.fleet_schema import fleet_guards_ready
    from app.db.schema_verification import missing_guarded_columns, missing_model_columns
    from app.db.session import engine

    with Session(engine) as db:
        db.connection().exec_driver_sql("SET TRANSACTION READ ONLY")
        guards = fleet_guards_ready(db)
        db.rollback()
    missing = {**missing_guarded_columns(), **missing_model_columns()}
    return {
        "claim exclusion guards present, enabled and correctly defined": bool(guards),
        "every model column present" + (f" (missing: {missing})" if missing else ""): not missing,
    }


def check_spaces():
    import boto3

    bucket = os.environ["SPACES_BUCKET"]
    region = os.getenv("SPACES_REGION", "blr1")
    client = boto3.client(
        "s3", region_name=region,
        endpoint_url=os.getenv("SPACES_ENDPOINT", f"https://{region}.digitaloceanspaces.com"),
        aws_access_key_id=os.environ["SPACES_KEY"], aws_secret_access_key=os.environ["SPACES_SECRET"])
    grants = client.get_bucket_acl(Bucket=bucket).get("Grants", [])
    public = [g for g in grants if g.get("Grantee", {}).get("URI", "").endswith("/AllUsers")]
    return {"bucket grants nothing to AllUsers": not public}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api")
    parser.add_argument("--origin", default="https://heyports.com")
    parser.add_argument("--database-url")
    parser.add_argument("--spaces", action="store_true")
    args = parser.parse_args(argv)
    results = {}
    if args.api:
        api = args.api.rstrip("/")
        results.update({f"cors: {k}": v for k, v in check_cors(api, args.origin).items()})
        results.update({f"upload: {k}": v for k, v in check_upload(api).items()})
    if args.database_url:
        results.update({f"schema: {k}": v for k, v in check_schema(args.database_url).items()})
    if args.spaces:
        results.update({f"spaces: {k}": v for k, v in check_spaces().items()})
    if not results:
        parser.error("nothing to check: give --api, --database-url and/or --spaces")
    print(json.dumps({name: "PASS" if ok else "FAIL" for name, ok in results.items()}, indent=2))
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
