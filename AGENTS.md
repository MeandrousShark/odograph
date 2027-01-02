# Contributor instructions

Odograph is a self-hosted mileage tracker for an administrator
and the members they invite. This public repository
is the source for application changes. Internal planning and private operating
procedures are outside this checkout.

## Development workflow

- Create a short-lived branch from current `main`, the 2.0 line. `release/1.x`
  is the 1.x line and takes fixes only: security, wrong figures, data loss and
  broken installs. A fix both lines need lands on `main` first, then is
  cherry-picked to `release/1.x` in its own pull request. A fix for code `main`
  no longer has branches from `release/1.x` and targets it. Never merge
  `release/1.x` into `main`.
- Keep changes focused and include regression tests for behavior changes.
- Commit each logical change separately rather than batching unrelated work.
- Do not co-author commits or add generated-by attribution to a commit message
  or a pull request description. Keep both concise and limited to what changed
  and why.
- Open a pull request for review. Do not force-push `main`, `release/1.x` or
  release tags.
- Run the full suite before merge. Maintainers review the complete PR diff and
  merge the approved result to the branch it targets.
- Releases are cut only from the exact reviewed merge commit: 1.x releases on
  `release/1.x`, later ones on `main`.

## Test setup

Use Python 3.13 and the locked development requirements:

```sh
python3.13 -m venv .venv
.venv/bin/pip install -r requirements-dev.lock
.venv/bin/pytest
```

Database tests need a disposable Postgres/PostGIS instance. Use
`scripts/test_db.sh` and never point `TEST_DATABASE_URL` at real data. Tests
reset the public schema. Install the Gitleaks version pinned in
`.github/workflows/test.yml`, then run `python scripts/check_public_tree.py`
before opening a pull request.

Each test case, setup and teardown included, has a 60 second limit (not
enforced under `--pdb` once a phase fails); a longer case dumps every thread's
stack and stops the run.

Every test carries one tier marker. Put pure logic, rendering and validation
in `unit`; `db` is for SQL, row-level security, persistence, commits and
concurrency; `ops` is for scripts, workflows, Compose, the Dockerfile and
release tooling. A `_db` file suffix marks a test db, a module listed in
`_OPS_MODULE_STEMS` in `tests/conftest.py` marks it ops, and the rest are
unit, so a test that starts a subprocess goes in a listed module. Run an
exhaustive input matrix once, at the cheapest layer that catches the
regression. Review applies these rules to new tests; existing tests move only
when a change touches them.

## Operator docs

The guides in `docs/` are for people running an instance. Keep them short:

1. Say what Odograph does, then what the operator can do. Leave out general
   advice a reader can find anywhere.
2. Give one way to do each thing; link alternatives.
3. Link, don't repeat: each fact lives in one guide.
4. No history in guides. A release's upgrade notes go at the top of its
   `CHANGELOG.md` section.
5. Implementation detail belongs in code, tests and comments.
6. Keep safety statements, short and plain: what is exposed, what is
   refused, what is lost.

## Load-bearing behavior

- Keep `detect()` pure and do not casually bump `DETECTOR_VERSION`.
- Human tags and manual trips remain protected from detector-owned changes.
- Keep OSRM match requests at `tidy=false` so dense valid fixes survive,
  and at `gaps=ignore` so a distance-based tracker's stops do not split
  the trace and drop miles.
- Applied migrations are immutable. Add a new migration for a correction.
- The database role contract is data in `app/application_roles.py`. A start
  that migrates applies it in the same transaction, and a start that does not
  only validates it, so drift is refused and never repaired. A new table needs
  its line in `TABLES`, and a new function its line in `FUNCTIONS`. A migration
  from 100 on has no ownership, policy, grant or transaction statement. A
  change to `scripts/sql` ships with a migration of its own, which may be only
  its header. A function that a migration drops moves to `RETIRED_FUNCTIONS`.
  `tests/test_role_contract.py` enforces these rules, but only a review can
  catch a changed row in its list of file digests. A migration that changes
  what the contract says of an existing table also lists the table's earlier
  entry in `EARLIER_ENTRIES`.
- A migration from 045 on starts with `-- migration-class: <class>`, one of
  `additive` (adds objects or nullable/defaulted columns only), `rewrite`
  (changes existing rows or constraints, keeps supported data) or
  `destructive` (drops data or narrows its meaning; major versions only).
  `tests/test_migration_class.py` enforces it.
- Migrations run as a superuser; startup refuses any other role. Under
  forced row-level security, data migrations must not rely on table
  ownership to see rows.
- Preserve CSRF, auth-before-body reads, exact OIDC identity matching,
  source-aware deletion, and graceful routing/geocoding fallback.
- Keep portable format compatibility and release image identity intact.

Use plain ASCII hyphens in new text. Do not add credentials, private hostnames,
or private operational details.
