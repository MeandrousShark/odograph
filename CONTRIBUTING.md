# Contributing

Odograph is a self-hosted mileage tracker for an administrator and
the members they invite. Contributions are
welcome through pull requests. Keep changes focused, explain behavior changes,
and add regression coverage where practical.

## Development setup

Use Python 3.13 and the locked development requirements:

```sh
python3.13 -m venv .venv
.venv/bin/pip install -r requirements-dev.lock
```

Run the unit suite with:

```sh
.venv/bin/pytest -m unit
```

Database tests require a disposable Postgres/PostGIS container. Start one with
the repository helper, export the printed `TEST_DATABASE_URL`, run the tests,
then clean it up:

```sh
eval "$(scripts/test_db.sh start contributor)"
.venv/bin/pytest -m db
scripts/test_db.sh cleanup contributor
```

`scripts/devsite.sh` runs a local site with synthetic data, and keeps its
database between runs. `main` refuses a database older than schema 52, or one
with a migration it does not know, for example from another branch. Recreate
the site's database, which deletes the data in it:

```sh
scripts/devsite.sh down
podman rm odograph-devsite-db
podman volume rm odograph-devsite-dbdata
scripts/devsite.sh up
scripts/devsite.sh reseed
```

CI splits the suite into parallel jobs, each with its own database. A first
job collects the suite and plans whole test files into shards of about 225
model-seconds, using the per-case costs in `tests/suite_cost.py`, up to its
`SHARD_CAP`; a suite past the cap fails the plan with a capacity message.
Each shard job then runs every tier of its files, selected by
`ODOGRAPH_SHARD=K/N`, and stops if its own collection differs from the plan.
`ODOGRAPH_SHARD=2/3 .venv/bin/pytest` runs one share locally. Without that
variable every test is selected, so a bare `.venv/bin/pytest` still runs the
full suite.

Each test case, setup and teardown included, has a 60 second limit. A case
that runs longer dumps every thread's stack to stderr and stops the run. Under
`--pdb` the limit stops once a phase fails, so debugging is not cut short.

Every test carries one tier marker. Pure logic, rendering and validation
belong in `unit`; `db` is for SQL, row-level security, persistence, commits
and concurrency; `ops` is for scripts, workflows, Compose, the Dockerfile and
release tooling. A `_db` file suffix marks a test db, a module listed in
`_OPS_MODULE_STEMS` in `tests/conftest.py` marks it ops, and the rest are
unit, so a test that starts a subprocess goes in a listed module. Run an
exhaustive input matrix once, at the cheapest layer that catches the
regression. Review applies these rules to new tests; existing tests move only
when a change touches them.

Never point tests at real data. The database test suite resets its public
schema. Install the Gitleaks version pinned in `.github/workflows/test.yml`,
then run `python scripts/check_public_tree.py` before opening a pull request.

## Pull requests

Create a short-lived branch from current `main`, run the relevant tests during
development, and run the full suite before opening or merging a pull request.
`main` is the 2.0 line. `release/1.x` takes 1.x fixes only: security, wrong
figures, data loss and broken installs. A fix both lines need lands on `main`
first, then is cherry-picked to `release/1.x` in its own pull request; a fix
for code `main` no longer has targets `release/1.x` alone. Do not force-push
`main`, `release/1.x` or release tags. Maintainers merge approved pull
requests; releases are cut only from the exact reviewed merge commit.
See [the release procedure](docs/releasing.md) for release-specific checks.

AI-assisted contributions are held to the same standard as any other; see
[AI and contributions](ai-contribution.md).

## Out of scope

Odograph is a self-hosted tool for one operator and the people they invite.
It will not take on:

- a hosted multi-tenant service
- first-class mileage for non-driving modes such as cycling
- a bundled reverse proxy or automatic DNS and TLS
- a single-page app or frontend build tooling

Ideas outside this list are welcome.

## Load-bearing behavior

- Keep `detect()` pure and do not casually bump `DETECTOR_VERSION`.
- Human tags and manual trips remain protected from detector-owned changes.
- Keep OSRM match requests at `tidy=false` so dense valid fixes survive.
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
- Preserve CSRF, auth-before-body reads, exact OIDC identity matching,
  source-aware deletion, and graceful routing/geocoding fallback.
- Keep portable format compatibility and release image identity intact.

Use plain ASCII hyphens in new text. Do not add credentials, private hostnames,
or environment-specific operational details.

## Licensing

Contributions are licensed under AGPL-3.0, the same license as the project.
