# Changelog

All notable changes to this project are documented in this file. The format is
based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Development history before the first public release is private and is not
reproduced here.

## [Unreleased]

### Added

- `scripts/trip_record.py` compares trips with their linked expenses, and the
  yearly report totals of enabled accounts, before and after an upgrade.
  `scripts/rehearse_upgrade.sh` uses it to report how many trips an upgrade
  would change; it does not compare report totals.

### Changed

- **Upgrading to this release needs 1.9.1 or later.** An older database is
  refused at startup, and an older backup by `scripts/restore_database.sh`,
  before anything changes. Upgrade to the newest 1.x release first; see
  [Upgrading to 2.0](docs/upgrading.md#upgrading-to-20).
- A database or backup is also refused when it has a migration this release
  does not know, a damaged record of migrations, or data but no such record.
  The message says which, and what to do.
- A database that lost the stored state of its restricted roles is refused, and
  so is a backup of one. 1.x set the roles up again without a word.
- An upgrade sets the database roles' rights in the same transaction as its
  migrations, so a failure in either leaves the database unchanged. It first
  refuses a database whose roles or tables were changed by hand.
- `scripts/restore_database.sh` runs the release's migrations as part of the
  restore instead of leaving them to the next start.
- The validation of the database roles runs at startup and every hour, no
  longer on every new connection. A mismatch found while the app runs makes
  `/healthz` fail and stops the process.
- Maintenance commands such as `python -m app.manage_account` refuse a database
  that has yet to be upgraded and say to start the app first.
- **Portable JSON exports must come from 1.9.1 or later.** To use an older
  one, import it into an empty account on the newest 1.x release and export it
  again there. An export from a newer release is refused with the advice to
  update, instead of being called malformed.
- The trip archive's filters take two rows on a desktop instead of three and
  fill the width on a phone. Dropdowns show their label inside and are
  highlighted while they filter. Progress and success messages are announced
  to screen readers without being shown; errors stay visible.
- Report workbooks store money, percentages and trip dates as numbers and dates
  instead of text, name exclusions in words, and keep each trip's deduction
  unrounded, so a spreadsheet sum matches the total. The Trips CSV and XLSX
  exports are unchanged.

### Fixed

- Next on Review keeps a purpose or note you did not edit exactly as stored,
  instead of dropping its line breaks and outer spaces.
- Saving a trip's edit form does the same, so it no longer marks the trip as
  tagged by you when only spaces around its purpose differed.
- Undo Last on Review, pressed while a field was still saving, no longer shows
  a card inside the card.
- Undo Last is disabled while a Next, Skip or delete is waiting or being sent,
  so it cannot undo the action before it.
- On Review, a press of Next or Skip always waits for a save in progress. One
  that the browser had stopped earlier could make the next press skip the wait.
- A manual trip dated at the very start or end of the calendar gets an error
  instead of a server error, and an overnight trip's end is checked for clock
  changes on the day it falls on.
- Shutdown no longer hangs in a rare case where the last security email had just
  finished sending.

## [1.10.0] - 2026-12-27

This release adds no migration and keeps 1.9.1's database image, so from
1.9.0 or 1.9.1 a plain `up -d` is enough. Take a backup you have validated
before upgrading all the same.

Before you upgrade, record the running image as
[Rollback](docs/upgrading.md#rollback) describes: going back to an earlier
release is now a pinned, verified restore on every install.

`scripts/verify_image.sh` refuses more setups than before (see Changed). If it
stops an install or upgrade step that used to pass, its message says what to
change.

### Changed

- `scripts/restore_database.sh` no longer writes uncompressed copies of the
  archive to temporary space. `pg_restore` loads the database directly in one
  transaction and its errors are shown. After a failed load the script checks
  the database and says whether nothing was restored or the result is unclear
  ([Restoring](docs/backups.md#restoring)).
- `scripts/restore_database.sh --verify-only` prints the archive's schema
  version.
- `scripts/generate_env.sh` writes `COMPOSE_PROJECT_NAME`, taken from the
  directory name, so a new install keeps its database when the directory is
  renamed. An existing install is not changed; add the line before renaming
  its directory
  ([Rename or move the directory](docs/upgrading.md#rename-or-move-the-directory)).
- `scripts/verify_image.sh` refuses more setups in which Compose could run
  another image than the one it checked: an app `pull_policy` other than
  `never` or `missing`, another default Compose file beside `compose.yaml`
  such as `docker-compose.yml` or `podman-compose.yaml` (unless `COMPOSE_FILE`
  is exported), a `COMPOSE_PROJECT_DIR` that names another directory, and an
  app service with an unresolved `extends` or YAML merge key. Without an
  override it also refuses an app that is built, and a `compose.yaml` it cannot
  read with certainty, such as one with a second `app` service. With
  `COMPOSE_ENV_FILES` set, or `COMPOSE_FILE` in any form Docker Compose reads
  from `.env`, it asks Compose what will run. It asks the Compose command that
  goes with the engine, so `CONTAINER_RUNTIME=podman` uses `podman-compose` also
  where Docker is installed; set `COMPOSE_CMD` if you start the app another way.
- Going back to an earlier release is now a pinned, verified restore on every
  install, also one that follows `v1`, and uses the newest release's scripts.
  Record the running image before you upgrade
  ([Rollback](docs/upgrading.md#rollback)).
- Review no longer preselects the default vehicle for a trip without one. The
  card shows the stored vehicle, and **Next**, **Skip** and the exclusion field
  save one only when you pick it.
- A place's page lists its trips a page at a time, with **Load more**. Its
  totals and report still cover the whole year.
- The annual report page says why a vehicle's standard versus actual comparison
  is Provisional when it has odometer readings: no value for January 1 and how
  far the nearest reading is, one reading serving both ends of the year, or
  readings that were ignored. Figures, workbooks and the API are unchanged.
- Opening the **Sign in with OIDC** address while signed in goes to the
  dashboard, or to a waiting mobile app sign-in, and leaves the session as it
  is. It used to start a provider sign-in, which could switch the browser to
  another account. A session that has ended is cleared and the provider sign-in
  starts.

### Fixed

- Tagging, editing, deleting and acknowledging a trip on a place's page work
  again. Every one was refused because the page sent an empty security token.
  The page's totals and report summary now change with the trip.
- The Review count in the navigation updates when a trip is tagged, edited or
  deleted, without reloading the page.
- **Time spent** on the Places heatmap counts time once when two of your
  devices were in the same spot together.
- A restore refuses an archive newer than the installed release before it
  changes anything, instead of failing after the data is loaded.
- Restoring one backup twice no longer lets a browser session or signed-in app
  from the first restore work after the second. A restore of a backup from
  v0.8 to v0.11 now signs out old browser sessions too.
- `scripts/restore_database.sh` refuses an archive that changed after it was
  checked, and exits with an error when one changed during the load.
- The install, upgrade, database image and restore steps in the guides stop
  when the app image fails verification or a check cannot run, and say what an install that follows `v1` runs.
- A purpose saved by **Skip** or the exclusion field on Review is no longer
  replaced by an auto-tag rule. Purpose and notes you did not edit are kept as
  stored, and when nothing on the card changed, the trip is not written.
- Editing a manual trip keeps its exact stored times and distance unless you
  change them. Saving only its notes, for example, rounded the distance to a
  tenth of a mile and dropped the seconds.
- Settings refuses an odometer reading above 10,000,000 miles. An extremely
  large entry was stored as infinite. Delete a reading like that in Settings,
  or the annual report and the portable export can fail.
- A portable import holding an integer too large to read as a number is refused
  like any other invalid file, instead of failing with a server error.
- A press on Review right after the next trip appears is no longer lost.

### Migrations

- None. The schema stays at 52, and the database image is 1.9.1's, unchanged.

### Supported upgrade path

- Every 1.x release upgrades directly. From 1.9.0 or 1.9.1, a plain `up -d` is
  enough, since the database image is unchanged. Earlier 1.x releases swap the
  database image in place through
  [Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds),
  and read the notes of each release in between. A 0.x installation first
  upgrades to `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.9.1` and `v1.9.0` in standard mode, from
  `v1.8.2`, `v1.8.0`, `v1.7.0`, `v1.6.0`, `v1.5.1`, `v1.5.0`, `v1.4.2`,
  `v1.4.1`, `v1.4.0`, `v1.3.1`, `v1.3.0`, `v1.2.0`, `v1.1.0` and `v1.0.0` in
  database image swap mode, and the image-only drill from `v1.0.0`, before this
  release was tagged.

### Breaking changes

- None in the application, the database or the configuration.
  `scripts/verify_image.sh` can refuse a setup it accepted before, as
  described above.

## [1.9.1] - 2026-12-23

This release corrects the built-in 2026 mileage rate. The IRS raised the
business rate from 72.5 to 76 cents per mile on July 1, 2026, and Odograph used
72.5 cents for the whole year.

- Migration 052 (`rewrite`) adds the July change to every account whose 2026
  rate is still a flat 0.7250. It goes by the value, so it also changes a flat
  0.7250 saved on purpose. To go back, clear **split from** for 2026 in
  **Settings > Mileage rates** and save. Any other 2026 rate is kept.
- Deductions for July to December 2026 can go up. Export 2026 workbooks again,
  and recheck figures copied from earlier exports or emails.
- Importing a data export that holds a flat 2026 rate brings that rate back.
  Check the 2026 rate after importing one made before this release.
- Odograph will not ship rates for later years. Add each year's rate in
  **Settings**, which now links to the IRS page. Until then a year uses the
  latest earlier rate and says so.

Take a backup you have validated before upgrading. Going back to an earlier
release needs that backup, and loses anything recorded after it.

### Changed

- Settings links to the IRS standard mileage rates and says that Odograph does
  not update rates.

### Fixed

- The built-in 2026 rate includes the July 1 change, for new accounts and for
  accounts still on the original rate.

### Migrations

- `052_correct_2026_mileage_rate.sql` (`rewrite`) moves the schema from 51 to
  52. It changes at most one mileage rate row per account and the built-in 2026
  rate, so the first startup is not noticeably longer. The database image is
  1.9.0's, unchanged.

### Supported upgrade path

- Every 1.x release upgrades directly. From 1.9.0, a plain `up -d` is enough,
  since the database image is unchanged. Earlier 1.x releases swap the database
  image in place through
  [Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds),
  and read the notes of each release in between. A 0.x installation first
  upgrades to `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.9.0` in standard mode, from `v1.8.2`,
  `v1.8.0`, `v1.7.0`, `v1.6.0`, `v1.5.1`, `v1.5.0`, `v1.4.2`, `v1.4.1`,
  `v1.4.0`, `v1.3.1`, `v1.3.0`, `v1.2.0`, `v1.1.0` and `v1.0.0` in database
  image swap mode, and the image-only drill from `v1.0.0`, before this release
  was tagged.

### Breaking changes

- None. There is no configuration change. Migration 052 changes saved 2026
  rates that are still a flat 0.7250, as described above.

## [1.9.0] - 2026-12-19

The database image is rebuilt with unchanged versions for security fixes
(see Security). After a backup you have validated, stop the database and
swap the image in place as
[Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds)
describes, rather than running a plain `up -d`.

The new limits on place and vehicle names and place radii apply when you
change a value (see Changed); existing names and radii, and imports, are
not changed.

### Added

- The desktop navigation shows the Review count, as the mobile navigation
  does.
- The manual trip form and the trip edit card say when a trip ends the
  next day.
- Trip detail fields show a brief Saved mark after they save.

### Changed

- Place and vehicle names are limited to 100 characters, and a place radius
  to 1 m through 5 km. Existing longer names and radii outside that range
  stay as they are and still save while unchanged; imports are not limited.
- A place's radius shows on Settings as stored, instead of rounded to whole
  meters, so saving the row no longer rewrites it.
- Review's undo notice says what it reversed: after a Next, the category
  is reset; after a Skip, the trip is back in the queue.

### Fixed

- Application database sessions now run with JIT compilation off, which
  avoids multi-second compile time on larger trip archives.
- A Review card for a detected trip without coordinates, such as an
  imported one, no longer stops the page's script, which left later cards
  without a map.
- The vehicle, purpose and notes fields on Review and trip detail, and the
  exclusion field on trip detail, have accessible names.
- A dashboard week near the start of year 1 or the end of year 9999 no
  longer returns an error: a week outside 1900 through 9998 shows the
  current week, and the week links stop at that range.

### Security

- Upgrade Debian's `login.defs` and `passwd` to `1:4.17.5-0+deb13u1` in the
  application image for CVE-2026-150246, a local privilege escalation in
  shadow-utils. The app container runs as a non-root user with
  `no-new-privileges`; the base image and Python version are unchanged.
- The PostGIS database image is rebuilt for Debian's shadow-utils fix for
  the same CVE (`login` and `passwd` `1:4.13.1+dfsg1-0+deb12u1`), taking
  Debian's package fixes only, and its gosu is built with Go 1.27.5 for
  CVE-2026-97044, CVE-2026-97047 to CVE-2026-97050 and CVE-2026-97053 in
  the Go standard library. PostgreSQL, PostGIS, GEOS and PROJ are
  unchanged.

### Migrations

- This release adds no migration; the schema stays at 51. The database
  image is 1.8.2's rebuilt with unchanged versions.

### Supported upgrade path

- Every 1.x release upgrades directly. Each one's database image has the
  same versions as this release's, so each upgrades in place through
  [Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds)
  and reads the notes of each release in between. A 0.x installation first
  upgrades to `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.8.2`, `v1.8.0`, `v1.7.0`, `v1.6.0`,
  `v1.5.1`, `v1.5.0`, `v1.4.2`, `v1.4.1`, `v1.4.0`, `v1.3.1`, `v1.3.0`,
  `v1.2.0`, `v1.1.0` and `v1.0.0` in database image swap mode, and the
  image-only drill from `v1.0.0`, before this release was tagged.

### Breaking changes

- None. There is no migration and no configuration change. The database
  image was rebuilt with unchanged versions; stop the database and swap it
  in place as the upgrading guide describes rather than running a plain
  `up -d`. Place and vehicle edits that exceed the new limits are refused
  (see Changed).

## [1.8.2] - 2026-12-15

The database image is rebuilt with unchanged versions for Debian security
fixes (see Security). After a backup you have validated, stop the database
and swap the image in place as
[Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds)
describes, rather than running a plain `up -d`.

### Fixed

- A trip row's More menu in the trip archive opens above the rows below it
  instead of underneath them.
- Trip row More menus, on the dashboard and in the archive, and the archive
  selection bar's More menu close when you click elsewhere or press Escape,
  as the header menus already did.
- Escape no longer closes the trip archive's selection dialogs (Merge,
  Delete selected and the bulk edits) or the narrow-screen Actions sheet
  while their request is still running, so a failed request's error stays
  in view. In browsers without support for the dialog `closedby`
  attribute, pressing Escape again may still close them.

### Security

- Upgrade Debian's `libc6` and `libc-bin` to `2.41-12+deb13u6` in the
  application image for CVE-2026-136270, a privilege escalation through
  setuid programs. The app container runs as a non-root user with
  `no-new-privileges`, so setuid programs gain nothing there; the base image
  and Python version are unchanged.
- The PostGIS database image is rebuilt for Debian's glibc fix for the same
  CVE (`2.36-9+deb12u15`) and its `util-linux` fix for CVE-2026-53613
  (`2.38.1-5+deb12u4`), taking Debian's package fixes only. PostgreSQL,
  PostGIS, GEOS and PROJ are unchanged.

### Migrations

- This release adds no migration; the schema stays at 51. The database
  image is 1.8.0's rebuilt with unchanged versions.

### Supported upgrade path

- Every 1.x release upgrades directly. Each one's database image has the
  same versions as this release's, so each upgrades in place through
  [Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds)
  and reads the notes of each release in between. A 0.x installation first
  upgrades to `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.8.0`, `v1.7.0`, `v1.6.0`, `v1.5.1`,
  `v1.5.0`, `v1.4.2`, `v1.4.1`, `v1.4.0`, `v1.3.1`, `v1.3.0`, `v1.2.0`,
  `v1.1.0` and `v1.0.0` in database image swap mode, and the image-only
  drill from `v1.0.0`, before this release was tagged.

### Breaking changes

- None. There is no migration and no configuration change. The database
  image was rebuilt with unchanged versions; stop the database and swap it
  in place as the upgrading guide describes rather than running a plain
  `up -d`.

## [1.8.1] - 2026-12-15

Unpublished: the release workflow's test suite failed on a test database
port conflict before any image was built. The immutable source tag is
retained; use v1.8.2 instead, which carries the same changes.

## [1.8.0] - 2026-12-08

OIDC sign-in now sends a PKCE challenge with the `S256` method (see
Changed). Providers that support PKCE, as most do, need no change; if
sign-in fails after upgrading, allow PKCE with `S256` for this client at
the provider. Take a backup you have validated before upgrading, as for
any release.

The release images are built and published by the gated release workflow
on native amd64 and arm64 runners. Nothing changes in how you pull or run
them, and `scripts/verify_image.sh` is now also attached to each release.

### Added

- `scripts/verify_image.sh --track v1` verifies the floating `v1` image
  against a stable 1.x release signature before anything is pulled, pulls
  that digest and then moves the local `v1` tag to it
  ([Track `v1`](docs/upgrading.md#track-v1)). Releases attach
  `verify_image.sh`, so a minimal installation can run it too.
- `THIRD_PARTY_NOTICES.md` lists the published database image and the native
  libraries bundled in the Python wheels.

### Changed

- Release images are built and smoke-tested on native amd64 and arm64 runners,
  install hash-checked dependencies, and are published only from a commit on
  `main` or a maintenance branch whose release preflight passed.
- Opening the OIDC sign-in link while signed in no longer signs the browser
  out.
- OIDC sign-in, linking, re-authentication and invitation redemption send a
  PKCE challenge (`S256`).
- HTML responses' Content-Security-Policy sets `default-src 'self'`.
- An invitation link with a malformed token is refused before its password is
  processed.
- The startup warning for an empty or unset `FORWARDED_ALLOW_IPS` describes
  what each one trusts.
- With an override file beside `compose.yaml`, or `COMPOSE_FILE` set,
  `scripts/verify_image.sh` asks Compose which app image it will run and
  refuses when that is not the verified image or the app is built. This
  check needs `.env`.
- `scripts/rehearse_upgrade.sh --candidate-image` takes a digest, or an exact
  `vX.Y.Z` tag of this project's image, which it verifies with cosign and
  runs by its verified digest. Other tags are refused.
- `scripts/generate_env.sh` passes the generated secrets to `awk` through its
  environment instead of its arguments, and refuses a symlink at `.env`.

### Fixed

- `scripts/provision_osrm.sh` keeps an extract filename that contains a space
  intact when it copies the download into the volume.

### Migrations

- This release adds no migration; the schema stays at 51. The database
  image is unchanged from 1.7.0's.

### Supported upgrade path

- Every 1.x release upgrades directly. 1.7.0 upgrades with a plain
  `up -d`. An earlier 1.x release also swaps its database image in place
  through
  [Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds),
  as 1.7.0's notes describe, and reads the notes of each release in
  between. A 0.x installation first upgrades to `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.7.0` in standard mode, from `v1.6.0`,
  `v1.5.1`, `v1.5.0`, `v1.4.2`, `v1.4.1`, `v1.4.0`, `v1.3.1`, `v1.3.0`,
  `v1.2.0`, `v1.1.0` and `v1.0.0` in database image swap mode, and the
  image-only drill from `v1.0.0`, before this release was tagged.

### Breaking changes

- None. There is no migration and no configuration change. An identity
  provider that refuses PKCE needs it allowed for this client (see the
  note above).

## [1.7.0] - 2026-12-07

The expense comparison's figures change for every year, including years
already filed (see Fixed). If you filed from the comparison, recheck the
business share and the standard-method estimate.

The app now exits when it cannot confirm that the database released a lock
it held, and relies on its supervisor to start it again (see Fixed). The
shipped `compose.yaml` restarts it. If you run the image another way, check
its restart policy: under systemd, use one that keeps retrying, such as
`Restart=always` with `RestartSec=5` and `StartLimitIntervalSec=0`. The
default start limit gives up after a few quick failures while the database
is still down. Podman does not restart a container while a container it
depends on is stopped: if you stopped or killed the database container
yourself, start the app again after it.

An install that has no account yet and signs in only through OIDC must set
`ALLOWED_EMAIL` to the administrator's email, or run `create-admin`, before
its first sign-in (see Changed).

The database image is rebuilt with unchanged versions for Debian security
fixes (see Security). After a backup you have validated, stop the database
and swap the image in place as
[Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds)
describes, rather than running a plain `up -d`.

### Added

- Settings diagnostics show when a worker's run in progress started.
- The API's week dashboard, stats and expense comparison responses carry
  `carried_rate_year`: the year whose mileage rate priced the response's
  year when that year has no rate of its own, otherwise null.

### Changed

- While no account exists, OIDC sign-in is offered only when `ALLOWED_EMAIL`
  is set, and the first administrator account can be claimed over OIDC only
  with that email and only when the provider reports it as verified
  (`email_verified`). Otherwise the sign-in page points to `create-admin`.
  A claim started before upgrading must sign in through the provider again.
- Fixes dated before 2010, as from a device with an unset clock, are now
  dropped on `/ingest` and `/ingest/traccar`; the message is still archived.

### Fixed

- A database connection lost during background work, a report or an export
  no longer stops that work until a manual restart. When the app cannot
  confirm that the database released the lock the work held, it logs why at
  critical level and exits after 10 seconds, which closes its connections;
  before, the work waited forever, held its slot and made shutdown hang.
  `python -m app.resnap` and `python -m app.reprocess_detector` end with an
  error in the same case instead of hanging. Pooled connections the
  database closed while idle are replaced before use.
- `psycopg-pool` moves from 3.3.1 to 3.3.3 in `requirements.lock`, and
  `requirements.txt` now requires 3.3.2 or later. Before 3.3.2, a cancel
  that arrived while the pool checked a connection was lost, which could
  hang shutdown with the check above in place.
- `/healthz` answers `503` with `{"ok": false}`, without querying the
  database, while the app is about to exit for that reason or when a
  background worker has stopped unexpectedly. It answered `{"ok": true}` in
  both cases.
- The odometer-backed business share in the expense comparison no longer
  spans more than the year. It used the nearest readings on either side of
  January 1, so quarterly readings entered a few days late stretched the
  odometer span to about 15 months and read the share about a fifth low.
  The reading at January 1 is now estimated from the readings either side
  when one is within 31 days of it, a vehicle with no reading before (or
  after) the year starts (or ends) at its first (or last) reading if it has
  no trips outside it, and equal readings no longer mark the span
  inconsistent. A report note says when a share was estimated this way.
- The standard-method estimate adds only Fully business parking and tolls
  to the mileage deduction. Other Fully business expenses, such as fuel,
  were added too, although the standard rate already covers them; they now
  count toward the actual-expense estimate only, with a report note. The
  API's `standard_total` carries the corrected value.
- A mileage rate above 5 per mile asks for confirmation before it is saved,
  and a year outside 1 to 9999 is refused with a message instead of a
  server error, in Settings and in bundle import.
- The trip archive's month summary says when no rate gives a deduction, and
  its trip count leaves out trips marked Not one of my vehicles, as its
  miles already did.
- The report's unclassified-trips note no longer counts trips marked Not one
  of my vehicles.

### Security

- Upgrade Debian's OpenSSL packages (`libssl3t64`, `openssl` and
  `openssl-provider-legacy`) to `3.5.10-1~deb13u1` for CVE-2026-107494 and
  CVE-2026-124709, and `libzstd1` to `1.5.7+dfsg-1+deb13u1` for
  CVE-2026-124851, in the application image. The base image and Python
  version are unchanged.
- The PostGIS database image is rebuilt for Debian's fixes to `libheif1`,
  the `libpam` packages, `libtiff6`, `libzstd1`, `zstd` and `zlib1g`,
  taking Debian's package fixes only. PostgreSQL, PostGIS, GEOS and PROJ
  are unchanged.

### Migrations

- This release adds no migration; the schema stays at 51. The database image
  is 1.6.0's rebuilt with unchanged versions.

### Supported upgrade path

- Every 1.x release upgrades directly. Each one's database image has the
  same versions as this release's, so each upgrades in place through
  [Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds)
  and reads the notes of each release in between. A 0.x installation first
  upgrades to `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.6.0`, `v1.5.1`, `v1.5.0`, `v1.4.2`,
  `v1.4.1`, `v1.4.0`, `v1.3.1`, `v1.3.0`, `v1.2.0`, `v1.1.0` and `v1.0.0`
  in database image swap mode, and the image-only drill from `v1.0.0`,
  before this release was tagged.

### Breaking changes

- None. There is no migration. The database image was rebuilt with
  unchanged versions; stop the database and swap it in place as the
  upgrading guide describes rather than running a plain `up -d`. The only
  configuration step is for an install that has no account yet and signs in
  only through OIDC: it sets `ALLOWED_EMAIL` or runs `create-admin` before
  its first sign-in (see the note above).

## [1.6.0] - 2026-11-20

Nothing in this release runs on its own. One step is for you to choose:
road-snapped distances stored before this release that the new snap ceiling
declines (see Fixed) stay in place until you run the correction below, after
a backup you have validated. It lowers the affected trips' distances,
including business miles in years already filed.

### Correcting existing trips

A road-snapped distance more than 1.5 times the trip's raw GPS distance is no
longer used (see Fixed), but trips snapped earlier keep it until it is
cleared. After upgrading, and after a backup you have validated, run this
once for each account:

```sh
docker compose exec -T app python -m app.resnap --account ACCOUNT_ID --declined --dry-run
docker compose exec -T app python -m app.resnap --account ACCOUNT_ID --declined > "declined-ACCOUNT_ID-$(date +%Y%m%d%H%M%S).csv"
# podman-compose:
podman-compose exec -T app python -m app.resnap --account ACCOUNT_ID --declined --dry-run
podman-compose exec -T app python -m app.resnap --account ACCOUNT_ID --declined > "declined-ACCOUNT_ID-$(date +%Y%m%d%H%M%S).csv"
```

The `--dry-run` line shows the list without changing anything. The file
lists every trip cleared, with its local start date, category, snap status,
raw distance and the snapped distance cleared, in metres. Keep it with your
backups: it is the only record of the old values, and lets the correction be
reversed without restoring a backup. Each run writes its own list, so keep
every earlier list too.

Every affected trip's distance goes down, to its raw GPS distance. Where an
affected trip is business, business miles and the deduction go down with it,
in every year that holds one, including years already filed.

A disabled account is refused; run the command for it after re-enabling it.
After a rollback to an earlier release and a later upgrade, run it again,
since the earlier release stores such distances for trips it snaps. A
portable export taken before the correction carries the old distances into
any import, so take a new export afterwards. See
[osrm.md](docs/osrm.md#clearing-declined-snapped-distances).

### Added

- Each GitHub release attaches an install `compose.yaml` that pins the app
  image by digest and pulls it. The
  [minimal Compose installation](docs/install-compose.md) now starts from it
  and `.env.example` alone, makes `.env` in one block, and lists what the
  route leaves out and how to add each piece. A minimal install upgrades by
  downloading the new release's `compose.yaml`, with no `verify_image.sh`.

### Fixed

- A road snap far longer than the trip no longer sets its distance. A walk
  matched to a car route that detoured along roads showed about four times
  its raw GPS distance, in the trip, every total and the deduction, although
  the match was marked low confidence. A snapped route more than 1.5 times
  the raw GPS distance of a trip without a recording gap is now marked low
  confidence and the trip keeps its raw distance; the route is still drawn
  beneath the raw track. Trip Detail reads **Road-snap not used, showing raw
  GPS distance** for this and for a route that covers too little of the trip
  (previously **Road-snap incomplete**), and the review card draws the raw
  track for both. The report caveat now reads "N trip(s) have a
  low-confidence road snap.", since such a trip has no snapped distance. Trips
  snapped earlier need the step above
  ([osrm.md](docs/osrm.md#routes-far-longer-than-the-trip)).

### Migrations

- This release adds no migration; the schema stays at 51. The database image
  is unchanged from 1.5.1.

### Supported upgrade path

- Every 1.x release upgrades directly, by either path in the
  [upgrading guide](docs/upgrading.md). `v1.4.0` and earlier also take
  1.4.1's database image rebuild
  ([Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds))
  and read the notes of each release in between. A 0.x installation first
  upgrades to `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.5.1`, `v1.5.0`, `v1.4.2` and `v1.4.1` with
  the database image unchanged, from `v1.4.0`, `v1.3.1`, `v1.3.0`,
  `v1.2.0`, `v1.1.0` and `v1.0.0` in database image swap mode, and the
  image-only drill from `v1.0.0`, before this release was tagged.

### Breaking changes

- None. There is no migration and no configuration or environment change.

## [1.5.1] - 2026-11-12

Nothing in this release runs on its own, and there is no step to take after
upgrading from 1.5.0.

### Fixed

- With an avatar picture set, **Places** often opened with "The heatmap
  could not load. Change a control to try again.", or without the header
  avatar: the server refused one of the two as busy because they started
  together. The avatar no longer competes with a page's own requests,
  including the trip archive's request that restores a deeper **Load
  more** on reload. The heatmap now sends one request at a time, so quick
  control changes no longer refuse each other, and waits and tries again
  when the server is busy. See
  [Known issues](docs/known-issues.md#places-heatmap-could-not-load).

### Migrations

- This release adds no migration; the schema stays at 51. The database image
  is unchanged from 1.5.0.

### Supported upgrade path

- Every 1.x release upgrades directly, by either path in the
  [upgrading guide](docs/upgrading.md). `v1.4.0` and earlier also take
  1.4.1's database image rebuild
  ([Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds))
  and read the notes of each release in between. A 0.x installation first
  upgrades to `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.5.0`, `v1.4.2` and `v1.4.1` with the
  database image unchanged, from `v1.4.0`, `v1.3.1`, `v1.3.0`, `v1.2.0`,
  `v1.1.0` and `v1.0.0` in database image swap mode, and the image-only
  drill from `v1.0.0`, before this release was tagged.

### Breaking changes

- None. There is no migration and no configuration or environment change.

## [1.5.0] - 2026-11-10

Nothing in this release runs on its own. One change can refuse to start an
installation after upgrading: startup now requires the `DATABASE_URL` role
to be a superuser (see Fixed). The Compose database role is a superuser, so
a Compose installation has no step to take. An installation whose
`DATABASE_URL` names a `BYPASSRLS` role that is not a superuser points it
back at a superuser role before upgrading. The refusal comes before any
migration, so nothing is written, and the previous release still starts.

### Added

- **Places** lists each saved place with its trips and miles this year and
  its last visit. A place's page shows its map and radius and, for a chosen
  year, its arrivals, departures, trips and miles, a report summary, the
  trips themselves and the auto-tag rules that name it. A trip from and to
  the same place counts once.
- **Places** shows a heatmap of where you go: trip starts and ends, by
  category and vehicle, or time spent at stays, for chosen dates, grouped
  into cells about 50 m across.
- **Calendar** shows a month with each day's miles by category, counted
  as the Dashboard's week chart counts them. A day opens its trips in the
  archive. The Dashboard's week and Stats link to it.
- The trip archive takes a `place` filter, shown as a removable chip, that
  carries through paging, **Select all matching**, review and both exports.
  The API v1 export accepts `place` too.

### Changed

- Stats' **Most-used places** notes that it counts trip ends, so a trip from
  and to one place counts twice. The number is unchanged.
- `docs/security.md` and `docs/privacy.md` are shorter: what Odograph
  protects, a hardening checklist and a compromise checklist, then one entry
  per optional integration and what the logs leave out. The former detail
  remains in the v1.4.1
  [security](https://github.com/MeandrousShark/odograph/blob/v1.4.1/docs/security.md)
  and [privacy](https://github.com/MeandrousShark/odograph/blob/v1.4.1/docs/privacy.md)
  guides.
- `docs/configuration.md` and `docs/backups.md` are shorter: one table per
  group of settings, and the steps to make, schedule, verify and restore a
  backup, protect `.env` and recover from a failure. The former detail
  remains in the v1.4.2
  [configuration](https://github.com/MeandrousShark/odograph/blob/v1.4.2/docs/configuration.md)
  and [backups](https://github.com/MeandrousShark/odograph/blob/v1.4.2/docs/backups.md)
  guides.
- `docs/usage.md` is shorter: what each page is for and its non-obvious
  rules, not step-by-step clicks. The README and the smaller guides drop
  repeated and general advice. The former detail remains in the v1.4.2
  [usage guide](https://github.com/MeandrousShark/odograph/blob/v1.4.2/docs/usage.md).

### Fixed

- Startup now refuses a `DATABASE_URL` role that is not a superuser.
  Previously a `BYPASSRLS` role passed the check, migrations ran, and first
  setup or a restore then failed in role setup with "application database
  setup failed". An installation whose `DATABASE_URL` was later switched to a
  `BYPASSRLS` role that is not a superuser starts today and will be refused
  after upgrading; the Compose database role is a superuser and is
  unaffected. See
  [account ownership and database roles](docs/configuration.md#account-ownership-and-database-roles).

### Migrations

- This release adds no migration; the schema stays at 51. The database image
  is unchanged from 1.4.2.

### Supported upgrade path

- Every 1.x release upgrades directly, by either path in the
  [upgrading guide](docs/upgrading.md). `v1.4.0` and earlier also take
  1.4.1's database image rebuild
  ([Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds))
  and read the notes of each release in between. A 0.x installation first
  upgrades to `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.4.2` and `v1.4.1` with the database image
  unchanged, from `v1.4.0`, `v1.3.1`, `v1.3.0`, `v1.2.0`, `v1.1.0` and
  `v1.0.0` in database image swap mode, and the image-only drill from
  `v1.0.0`, before this release was tagged.

### Breaking changes

- A `DATABASE_URL` role that is not a superuser is refused at startup, as
  described above. Such a role could not finish first setup or a restore.
  There is no migration and no other configuration or environment change.

## [1.4.2] - 2026-11-09

Nothing in this release runs on its own, and there is no step to take after
upgrading from 1.4.1.

### Changed

- Tracking the `v1` image is now a supported upgrade path, with a promise
  every 1.x release keeps: a newer `v1` image runs a working 1.x install with
  its existing `compose.yaml` and `.env` and no manual step, anything a
  release does on its own is listed at the top of its notes, and the database
  image never changes by pulling the app. Release preflight drills it from
  v1.0.0's files. See [Track `v1`](docs/upgrading.md#track-v1).
- `docs/upgrading.md` is rewritten around the two upgrade paths and is
  about a quarter of its former length. Upgrade notes for each release now
  live at the top of its changelog section; earlier per-version sections
  remain in the
  [v1.4.1 guide](https://github.com/MeandrousShark/odograph/blob/v1.4.1/docs/upgrading.md).
- A deduction priced with an earlier year's mileage rate, because its own
  year has none saved, now says so: the dashboard, Trips, Stats, Settings,
  the report page and workbook, and the monthly summary and filing reminder
  emails name the year and rate used. No figure changes.

### Security

- Upgrade Debian's `zlib1g` to `1:1.3.dfsg+really1.3.1-1+deb13u1` in the
  application image for CVE-2026-85091 and CVE-2026-76844. Both are in
  zlib's `gz*` file write functions, which Python's `zlib` and `gzip`
  modules do not use; the base image and Python version are unchanged.

### Migrations

- This release adds no migration; the schema stays at 51. The database image
  is unchanged from 1.4.1.

### Supported upgrade path

- Every 1.x release upgrades directly, by either path in the
  [upgrading guide](docs/upgrading.md). `v1.4.0` and earlier also take
  1.4.1's database image rebuild
  ([Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds))
  and read the notes of each release in between. A 0.x installation first
  upgrades to `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.4.1` with the database image unchanged, from
  `v1.4.0`, `v1.3.1`, `v1.3.0`, `v1.2.0`, `v1.1.0` and `v1.0.0` in database
  image swap mode, and the image-only drill from `v1.0.0`, before this
  release was tagged.

### Breaking changes

- None. There is no migration and no configuration or environment change.

## [1.4.1] - 2026-11-06

### Fixed

- Road snapping no longer splits a trip at every stop of a minute or more.
  A tracker that reports by distance, such as Traccar Client, leaves a gap in
  its fixes at each wait at a light, and the distance between the pieces was
  lost: one 7.2 mi drive showed 6.2 mi and was marked low confidence. OSRM
  match requests now use `gaps=ignore`, so the route is matched across those
  gaps on roads. Operators: trips snapped earlier keep their split route
  until you run `python -m app.resnap --account ACCOUNT_ID` once for each
  account after upgrading ([osrm.md](docs/osrm.md#snapping-split-trips-again)).
- A trip is no longer marked **Possible missing trip** when another of the
  account's tracking devices recorded the drive in between, as when switching
  between OwnTracks and Traccar Client. The warning still compares each trip
  with its own device's previous trip, and is now cleared when another
  device's trip ended within `MISSING_TRIP_GAP_M` of where this one starts.

### Security

- Upgrade Debian's `apt` and `libapt-pkg7.0` from 3.0.3 to 3.0.4 in the
  application image for CVE-2026-109518. The running app does not use apt;
  the base image and Python version are unchanged.
- The PostGIS database image is rebuilt for the same CVE (`apt` and
  `libapt-pkg6.0` 2.6.1 to 2.6.2), taking Debian's package fixes only.
  PostgreSQL 16.15, PostGIS 3.6.4, GEOS 3.11.1, PROJ 9.8.1, glibc 2.36 and
  ICU 72.1 are unchanged, so the image was rebuilt with unchanged versions
  and upgrades in place on the existing volume.

### Migrations

- This release adds no migration; the schema stays at 51. The database image
  is a rebuild of 1.4.0's with unchanged versions.
- See [Upgrading from 1.4](https://github.com/MeandrousShark/odograph/blob/v1.4.1/docs/upgrading.md#upgrading-from-14).

### Supported upgrade path

- Every 1.x release upgrades directly. Each one's database image has the
  same versions as this release's, so each upgrades in place through
  [Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds)
  and also reads [Upgrading from 1.4](https://github.com/MeandrousShark/odograph/blob/v1.4.1/docs/upgrading.md#upgrading-from-14).
  `v1.3.1` and `v1.3.0` also read the 1.4.0 notes and
  [Upgrading from 1.3](https://github.com/MeandrousShark/odograph/blob/v1.4.1/docs/upgrading.md#upgrading-from-13), since the
  `DETECTOR_VERSION` 3 reprocess still applies to them; `v1.2.0` also reads
  the 1.3 notes and [Upgrading from 1.2](https://github.com/MeandrousShark/odograph/blob/v1.4.1/docs/upgrading.md#upgrading-from-12);
  `v1.1.0` and `v1.0.0` also read the earlier notes. A 0.x installation first
  upgrades to `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.4.0`, `v1.3.1`, `v1.3.0`, `v1.2.0`, `v1.1.0`
  and `v1.0.0` in database image swap mode before this release was tagged.

### Breaking changes

- None. There is no migration and no configuration or environment change.
  The database image was rebuilt with unchanged versions; stop the database
  and swap it in place as the upgrading guide describes rather than running a
  plain `up -d`. Run `python -m app.resnap --account ACCOUNT_ID` once for each
  account after upgrading so trips snapped in pieces are snapped again.

## [1.4.0] - 2026-11-04

### Added

- `compose.try.yaml`, attached to each GitHub release with its image digest,
  runs a local trial: synthetic trips, no sign-in, nothing kept, published on
  `127.0.0.1:8079` only. It has no authentication and must
  never be exposed beyond loopback. The image now carries `scripts/dev_seed.py`
  for it.
- `DEMO_MODE=1` shows a banner on pages built on the app shell and logs the
  same sentence at startup. It requires `DEV_NO_AUTH=1`, and `DEV_NO_AUTH=1` alone shows no
  banner.

### Changed

- Operators: `MISSING_TRIP_GAP_M` now defaults to 500 instead of 1000, so
  installations that do not set it get the Possible missing trip warning at
  500 m on upgrade. Set `MISSING_TRIP_GAP_M=1000` to keep the old distance, or
  `0` to turn the warning off. The change applies when pages are shown, with no
  reprocess.
- Trip detection is much less likely to turn a brisk walk into trips when
  uneven reporting makes one leg read fast: a leg up to 3.0 m/s
  (`WALK_LEG_MAX_SPEED_MS`) stays on foot while the trailing five minutes
  average at most `WALK_MAX_SPEED_MS`. A walk close to about 4.5 mph can still
  make a trip. A crawl under about 4.5 mph can still split a trip and lose
  those miles, depending on GPS noise.
- A slow move of up to about 600 m right after a stop, with every leg at or
  under 3.0 m/s (about 6.7 mph), can now be absorbed into the stop and make no
  trip, because the minutes parked count toward the average. If the phone
  reported rarely during the stop, that can reach close to 900 m. On upgrade, a
  trip like that is deleted.
- Operators: `DETECTOR_VERSION` is now 3, so upgrading re-detects each enabled,
  unrevoked device's full history in the background. Trips that still match
  keep their tags. A trip that is no longer detected is deleted and its
  expenses are detached, which rolling back does not restore, so take a backup
  first. With `DETECTOR_TURN_MAX_POINTS` set, see
  [Detector version changes](docs/upgrading.md#detector-version-changes).
- The Dashboard week key hides Unclassified and Non-deductible when they have
  no miles, and its labels stay on one line.
- Hovering, focusing or tapping a day in the Dashboard week chart shows a
  tooltip with its total and each category's miles.

### Fixed

- Operators: under podman-compose 1.3.0, the version in Debian 13, `app`
  reported `unhealthy` while it worked, because its healthcheck used the
  `CMD` form. It now uses `CMD-SHELL`. Take the release's `compose.yaml` to
  pick this up; nothing else changes.
- Email sends no longer wait on a lookup of the app's own hostname, which
  could cost seconds per send where reverse lookups are slow. The EHLO name is
  now the address literal of the connection, such as `[192.0.2.10]`. Operators:
  if you set a `hostname:` with a dot on `app`, the relay now sees the literal
  instead of that name.

### Security

- Upgrade joserfc from 1.7.3 to 1.7.7 for CVE-2026-119283 and CVE-2026-119284,
  two denial-of-service issues in JWE recipient handling and compact JWS size
  checks. Authlib uses joserfc to verify ID tokens during single sign-on.
  Odograph does not decrypt JWE, and those tokens come from the configured
  provider rather than from the browser.

### Migrations

- This release adds no migration; the schema stays at 51. The database image
  is the same as 1.3.1's.
- See [Upgrading from 1.3](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#upgrading-from-13).

### Supported upgrade path

- `v1.3.1` and `v1.3.0` upgrade directly with the standard procedure; also
  read [Upgrading from 1.3](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#upgrading-from-13). `v1.2.0`
  also upgrades directly and reads the 1.3 notes and
  [Upgrading from 1.2](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#upgrading-from-12). `v1.1.0` and
  `v1.0.0` also upgrade directly; their database images have the same
  versions as this release's, so they upgrade in place through
  [Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds)
  and also read the earlier notes. A 0.x installation first upgrades to
  `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.3.1`, `v1.3.0` and `v1.2.0` in standard mode
  and from `v1.1.0` and `v1.0.0` in database image swap mode before this
  release was tagged.

### Breaking changes

- None. No configuration change is required. Two upgrade effects need
  attention first: the `DETECTOR_VERSION` 3 reprocess can delete trips that
  are no longer detected, which rolling back does not restore, so take a
  backup; and the Possible missing trip warning now starts at 500 m unless
  `MISSING_TRIP_GAP_M` is set. Take the release's `compose.yaml` for the
  healthcheck fix.

## [1.3.1] - 2026-10-28

### Fixed

- On iOS Safari, the account menu behind the header avatar and the bottom
  bar's More menu stayed on screen after closing, so only choosing an item
  dismissed them. They now close on a tap outside them or on their own
  button, as they do in other browsers.

### Migrations

- This release adds no migration; the schema stays at 51. The database image
  is the same as 1.3.0's.

### Supported upgrade path

- `v1.3.0` and `v1.2.0` upgrade directly with the standard procedure; a
  `v1.2.0` installation also reads the 1.3.0 notes and
  [Upgrading from 1.2](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#upgrading-from-12). `v1.1.0` and
  `v1.0.0` also upgrade directly; their database images have the same
  versions as this release's, so they upgrade in place through
  [Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds)
  and also read the earlier notes. A 0.x installation first upgrades to
  `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.3.0` and `v1.2.0` in standard mode and from
  `v1.1.0` and `v1.0.0` in database image swap mode before this release was
  tagged.

### Breaking changes

- None. There is no migration and no Compose, configuration or environment
  change.

## [1.3.0] - 2026-10-27

### Security

- Upgrade Authlib from 1.7.2 to 1.9.1 for CVE-2026-96760, CVE-2026-114614,
  CVE-2026-114615, CVE-2026-114616, CVE-2026-114617, CVE-2026-114618 and
  CVE-2026-114620, which include an ID token nonce check that a token could
  switch off and a JWS signature verification bypass. Odograph uses Authlib
  for single sign-on.

### Added

- Traccar Client ingest. `POST /ingest/traccar` accepts locations from the
  Traccar Client app. With a new or replaced password, Settings > Tracking
  shows a Traccar Server URL and an `org.traccar.client://` configuration
  link beside the OwnTracks values. Traccar Client cannot send an HTTP
  username and password, so the credential travels in the URL query string;
  Odograph's own access log drops it, and it is never stored. Each post is
  stored as received with a marker naming Traccar as its source, and the
  route shares the ingest capacity lane. See
  [Connecting Traccar Client](docs/traccar.md), including the heartbeat
  setting and how to keep the key out of a reverse proxy's access log.

### Changed

- Stats: the filter disclosure stays closed until opened, and its summary
  names the active filters, as Reports does.
- Trip detail: the buttons use the shared control styles, and on phones
  Delete sits apart from the trip tools.

### Fixed

- A typed trip distance (manual trip, manual trip edit, and API create and
  edit) is capped at 10,000 km (about 6,214 miles), so very large values no
  longer overflow the totals on Trips and Stats. Detected trips and existing
  rows are unchanged.
- `/trips` and `/stats` with a to-date of `9999-12-31` treat it as no upper
  bound instead of failing with a server error.
- A Places-mode manual trip that cannot be routed keeps its selected places
  with the entered distance.
- A phone that reports steadily no longer holds back trip detection until the
  15-minute sweep: detection runs within the debounce after the first new
  point since the last run. The detector and `DETECTOR_VERSION` are
  unchanged.

### Migrations

- This release adds no migration; the schema stays at 51. The database image
  is the same as 1.2.0's.
- See [Upgrading from 1.2](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#upgrading-from-12).

### Supported upgrade path

- `v1.2.0` upgrades directly with the standard procedure. `v1.1.0` and
  `v1.0.0` also upgrade directly; their database images have the same
  versions as this release's, so they upgrade in place through
  [Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds)
  and also read the 1.2 and earlier notes. A 0.x installation first upgrades
  to `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.2.0` in standard mode and from `v1.1.0` and
  `v1.0.0` in database image swap mode before this release was tagged.

### Breaking changes

- None. There is no migration and no Compose, configuration or environment
  change. A reverse proxy that forwards only listed paths needs
  `/ingest/traccar` before Traccar Client can post.

## [1.2.0] - 2026-10-26

### Security

- Rebuild the native PostGIS database image with `libbrotli1`
  `1.0.9-2+deb12u1` (CVE-2026-111497). PostgreSQL 16.15, PostGIS 3.6.4,
  GEOS 3.11.1, PROJ 9.8.1, glibc 2.36 and ICU 72.1 are unchanged, so the
  image was rebuilt with unchanged versions and upgrades in place on the
  existing volume.

### Added

- A database image rebuilt with unchanged versions is swapped in place on
  the existing volume instead of the fresh-volume database-image migration.
  See [Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds).

- Mobile app sign-in for the first-party Odograph app, off by default. Set
  `MOBILE_SIGNIN=1` to allow new sign-ins; it needs HTTPS. The browser
  approves each sign-in, and an app holds its own revocable grant. See
  [Mobile app sign-in and signed-in apps](docs/accounts.md#mobile-app-sign-in-and-signed-in-apps).
- **Signed-in apps** in Account Settings lists the apps signed in to an
  account and revokes any of them. Sign out everywhere, a password change or
  reset, a login-email change, linking or unlinking a sign-in provider and
  disabling an account sign out every app.
- `/api/v1` foundation endpoints for the mobile app: capabilities (public),
  the signed-in account, token exchange and refresh, and sign-out. Apart from
  capabilities and the token endpoint they accept a bearer token only.
- `/api/v1` data endpoints for the mobile app: the trip archive with keyset
  paging, trip detail, edits, manual trips and deletes, the review queue,
  vehicles and recent purposes, the weekly dashboard, Stats totals, the
  expense ledger and its actual-expense comparison, trip exports as CSV or a
  workbook, and the annual and range report workbooks. They accept a bearer
  token only and act on that token's account. Creates need an
  `Idempotency-Key` header, so a retried create never makes a second record.
  Nothing can reach them until an app has signed in.

### Changed

- Reports: filters sit in the shared disclosure, the summary comes first,
  tables use consistent headings and the notes are gathered at the end.
  Figures are unchanged.
- Expenses: the add form opens from a disclosure (open when the ledger is
  empty), and deleting an expense asks in an in-page dialog, as Trips does.
- Settings is grouped into sections (Account and storage, Preferences,
  Notifications, Vehicles and rates, Places and rules, Data, System) with a
  section list on wide screens and a jump menu on phones. Time zone and
  notifications save separately, the tracking link moves into Account, and
  destructive actions ask in an in-page dialog.

### Fixed

- A manual trip or trip edit whose distance is outside the range the database
  can store shows the form's distance error instead of failing with a server
  error.
- Tagging a review card with a vehicle id outside the range the database can
  store answers "No such vehicle" (400), as a missing vehicle already did,
  instead of failing with a server error.

### Migrations

- Migration 048 (`additive`) adds the API grants table and its protected
  functions.
- Migration 049 (`additive`) adds the mobile authorization request and code
  tables and their protected functions.
- Migration 050 (`additive`) adds the protected function behind the signed-in
  apps list.
- Migration 051 (`additive`) adds idempotency key columns to trips and
  expenses for creates through the API.
- See [Upgrading from 1.1](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#upgrading-from-11).

### Supported upgrade path

- `v1.1.0` and `v1.0.0` upgrade directly. Both database images have the
  same versions as this release's, so either upgrades in place through
  [Database image security rebuilds](docs/upgrading.md#database-image-security-rebuilds);
  a `v1.0.0` installation also reads the 1.1 notes. A 0.x installation
  first upgrades to `v1.0.0`.
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.1.0` and from `v1.0.0` in database image
  swap mode before this release was tagged.

### Breaking changes

- None. Mobile sign-in is off unless `MOBILE_SIGNIN=1` is set, so the new
  `/api/v1` data endpoints cannot be reached until an app signs in. The
  database image was rebuilt with unchanged versions; stop the database and
  swap it in place as the upgrading guide describes rather than running a
  plain `up -d`.
- As with any release that adds migrations, rollback to 1.1 restores the
  verified pre-upgrade backup and loses writes made after it. See
  [Rollback](docs/upgrading.md#rollback).

## [1.1.0] - 2026-10-23

### Security

- Update the bundled certifi CA store to 2026.10.19, which removes the
  compromised eMudhra intermediates under `emSign ECC Root CA - G3`
  (PYSEC-2026-4320).
- Rebuild the native PostGIS database image with `libexpat1`
  `2.5.0-1+deb12u5` (CVE-2025-59375, CVE-2026-77214) and `gosu` built with
  Go 1.27.3 (CVE-2026-111943). PostgreSQL 16.15 and PostGIS 3.6.4 are
  unchanged.

### Added

- Administrators can set each member's storage limit in **Accounts**: follow
  the instance default, no limit, or a custom size in GiB. Changes take effect
  immediately and a restart keeps them; raw and enhancement limits of a custom
  account follow the configured defaults, capped at its limit. A finite limit
  must fit the instance budget. Lowering a limit below usage keeps existing
  data and refuses only growth. Administrator accounts always have no limit.
  Migration 047 (class `rewrite`) adds the protected functions behind the
  editor and makes each restart apply the sub-limit defaults to custom
  accounts. See
  [Edit a member's storage limit](docs/accounts.md#edit-a-members-storage-limit).

### Changed

- Storage limits are off unless `STORAGE_ACCOUNT_LIMIT_BYTES` is set. Without
  it no account has an allowance, nothing is refused for storage, and
  Settings shows usage only. Set `STORAGE_ACCOUNT_LIMIT_BYTES=2147483648` to
  keep the 1.0 limits; raw and enhancement limits then default to 256 MiB and
  128 MiB. Setting either sub-limit without an account limit refuses startup.
  See [Upgrading from 1.0](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#upgrading-from-10).
- The administrator account never has a storage limit and uses none of the
  instance budget. With an account limit set, the budget funds member
  accounts only.
- A restart applies the configured default only to accounts that follow it.
  Migration 046 (class `rewrite`) makes existing administrator grants
  unlimited and every member grant follow the default.
- Storage messages for members say to ask an administrator for more space.

### Fixed

- Stats: Recent weekly miles now has a legend, and chart bars for
  Unclassified and Non-deductible use the same colors as their legend
  swatches and the Dashboard.
- A detected trip now appears within a few minutes of arrival when OwnTracks
  reports a region or an iOS visit at the destination, instead of waiting for
  the phone's next report, which could be hours later. Existing
  trips are unchanged and no reprocessing is needed. Until the stop is
  confirmed, delete, merge and split refuse the trip and ask you to try again
  once it ends, or once the phone has been silent for 24 hours. See
  [A point arrived, but no trip appeared](docs/usage.md#a-point-arrived-but-no-trip-appeared).
- `scripts/restore_database.sh` no longer refuses every full restore under
  podman-compose 1.3.0 and 1.4.0, which set only the Docker Compose service
  label.

### Migrations

- Migration 046 (`rewrite`) makes existing administrator grants unlimited and
  every member grant follow the instance default. Usage counters and stored
  data are unchanged.
- Migration 047 (`rewrite`) adds the protected functions behind the storage
  limit editor and makes each restart apply the sub-limit defaults to custom
  accounts.
- See [Upgrading from 1.0](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#upgrading-from-10) for their
  operator impact.

### Supported upgrade path

- `v1.0.0` may upgrade directly to 1.1 through the database-image migration
  below. A 0.x installation first upgrades to `v1.0.0`; see
  [Upgrading to 1.0](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#upgrading-to-10).
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v1.0.0` to this release in database-image
  migration mode before it was tagged.

### Breaking changes

- The `db` service moves to the rebuilt PostGIS image, so every 1.0
  installation upgrades through
  [Upgrading the PostGIS database image](docs/upgrading.md#upgrading-the-postgis-database-image):
  a verified backup restored into a fresh project and volume. Do not run
  `up -d` against the existing project for this upgrade.
- Storage limits are off unless `STORAGE_ACCOUNT_LIMIT_BYTES` is set. To keep
  the 1.0 member limits, set `STORAGE_ACCOUNT_LIMIT_BYTES=2147483648` before
  upgrading.
- Startup refuses `STORAGE_RAW_LIMIT_BYTES` or
  `STORAGE_ENHANCEMENT_LIMIT_BYTES` without `STORAGE_ACCOUNT_LIMIT_BYTES`.
- Rollback across migration 046 or 047 restores the verified pre-upgrade
  backup and loses every write made after it. See
  [Rollback](docs/upgrading.md#rollback).

## [1.0.0] - 2026-10-16

### Added

- Multi-account operation. The administrator invites members from
  **Accounts**; each member signs in with a password or the configured OIDC
  provider and keeps private trips, places, vehicles and settings. The
  administrator can disable, re-enable, schedule deletion of and purge member
  accounts, and queue their password recovery. The first account stays the
  only administrator, and public signup still closes after it is created.
  Migration 045 removes the database guard that limited an installation to one
  account. See [Account management](docs/accounts.md#administrator-account-management)
  and [OIDC sign-in](docs/oidc.md).
- The storage grant budget is the account limit: on the defaults, five
  accounts including the administrator. Creating an invitation while no grant
  is fundable is refused with a message naming `STORAGE_INSTANCE_BUDGET_BYTES`,
  and accepting an invitation after the budget ran out shows a distinct
  capacity message, creates no account and leaves the invitation unused.
- **Forgot password?** on the sign-in page emails a 30-minute reset link to the
  account's verified login email, and an administrator can queue the same link
  for a member from **Accounts**. A reset ends every session for that
  account. Delivery needs `SMTP_HOST`, `EMAIL_FROM` and `APP_URL`; see
  [Reset a forgotten password](docs/accounts.md#reset-a-forgotten-password).
  Schema 31 adds the reset challenges.
- Account Settings can verify the current login email and change it after the
  new address is confirmed from an emailed link. The change needs the current
  password, and the old email stays the login until the new one is confirmed.
  An OIDC-only account continues automatically after provider confirmation,
  with one address entry and no second request form. See
  [Login email](docs/accounts.md#login-email) and [OIDC sign-in](docs/oidc.md).
  Schema 30 adds the challenges.
- **Sign out everywhere** in Account Settings ends every browser session for
  the account, including the current one. A stale tab left over from a
  previous account or session returns to the app with a clean request instead
  of replaying a form, and private pages are kept out of browser caches. See
  [Sessions and sign out everywhere](docs/accounts.md#sessions-and-sign-out-everywhere).
  Schema 33 adds the session version.
- `python -m app.manage_account list-accounts` shows account IDs, and
  `python -m app.manage_account reset-password ACCOUNT_ID` resets a password
  from the server after a confirmation prompt. See
  [Recover from the server](docs/accounts.md#recover-from-the-server).
  Finishing a restore also ends all sessions and revokes outstanding
  invitations and email challenges.
- Per-account storage accounting and limits. Settings shows each account's
  used and reserved storage, with warnings from 80%. At a limit, new growth is
  refused with a message while existing data, reads, exports and sign-in keep
  working, and optional road matching and address lookup pause and resume when
  space returns. A tracking message resent after a lost response is recognized
  and not stored or charged twice. Imports check net growth even in a dry run.
  Schema 40 adds the counters and schema 42 the enforcement. Startup now scans
  the counters once, which takes longer on large histories, and validates the
  `STORAGE_*` settings. See
  [Logical storage accounting](docs/configuration.md#logical-storage-accounting).
- Bounded shared serving capacity. New `CAPACITY_*` settings reserve database
  connections for tracker intake, small requests, the full-week Dashboard and
  expensive operations such as reports and exports, so one account's heavy
  work cannot starve another's. A request that finds its lane full waits
  briefly, then receives `503` with `Retry-After`. XLSX exports are written
  incrementally. See [Shared capacity](docs/configuration.md#shared-capacity).
- Annual and date-range reports, generic trip exports, and digest, reminder
  and security email are prepared in supervised helper processes using a disk
  spool, with a 60-second preparation deadline, instead of in the web process.
  An occupied spool returns `503` with `Retry-After` before a response starts.
  New `PREPARATION_SPOOL_DIR` selects the spool root, which must be owned by
  the application user with mode `0700`. Monthly summary and filing reminder
  totals are streamed rather than loaded whole. See
  [Shared capacity](https://github.com/MeandrousShark/odograph/blob/v1.4.2/docs/configuration.md#shared-capacity).
- `DETECTOR_TURN_MAX_POINTS` (default `0`, unlimited) defers a device whose
  detector window is too large for one background turn, so other devices and
  accounts keep progressing. Deferred devices are listed under Workers in
  admin Settings, and `python -m app.reprocess_detector --account ACCOUNT_ID
  [--device DEVICE_ID]` processes them outside the scheduler without the
  limit. See
  [Large detector windows](docs/configuration.md#large-detector-windows).
- The manual trip form adds a **Search** route mode when a geocoder is
  configured. Search an address for each endpoint, pick a result, and the route
  previews as in Pick on map. The typed text goes to the geocoder before any
  trip exists; the trip stores coordinates only. See
  [Add a manual trip](docs/usage.md#add-a-manual-trip).
- Trips selection actions include direct **Business** and **Personal** buttons
  that apply immediately, on desktop and in the phone Actions panel. **Clear
  category** stays under More.
- `scripts/rehearse_upgrade.sh` restores a verified backup into a disposable,
  network-isolated Compose project, starts a candidate release against the
  copy and writes a summary of migration timings, the startup result and
  row-count changes. See
  [Rehearse an upgrade](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#rehearse-an-upgrade-against-your-own-backup).
- Startup and the account management, detector reprocessing, role
  verification and restore commands refuse a database migrated by a newer
  release, naming the database's schema version and the image's newest
  migration, instead of running against a schema they do not know. See
  [Rollback](docs/upgrading.md#rollback).
- Trip warnings can be acknowledged. **Acknowledge warnings** in a Trips or
  Dashboard row's More menu hides that row's **Recording gap** and **Possible
  missing trip** badges and removes an acknowledged missing trip from the
  Dashboard attention count. Trip Detail keeps showing each warning, now
  including possible missing trip, with an **Acknowledged** marker and **Show
  in lists again**. A warning shows again when the trip's times or its previous
  trip change. Schema 44 adds the acknowledgement table; trips, reports, CSV
  and the portable format are unchanged.
- An optional account display name, set in Account Settings under Profile,
  replaces the email-based name and initials in the header and report pages
  and appears in the administrator account list. Schema 43 adds the nullable
  column; existing accounts keep their current header until a name is set.
- Native signed PostgreSQL 16.15/PostGIS 3.6.4 images for supported Linux
  AMD64 and ARM64 hosts, published as the immutable
  `ghcr.io/meandrousshark/odograph-postgis` multi-architecture index.
- `scripts/verify_image.sh` pulls the app image named in `compose.yaml` and
  verifies its cosign signature by digest against the release workflow
  identity for that exact tag. See
  [Verifying image signatures and SBOMs](docs/security.md#verifying-image-signatures-and-sboms).

### Changed

- The canonical Compose file and CI database checks use the pinned native
  PostGIS image. Existing installations moving from `postgis/postgis:16-3.4`
  must follow the [fresh-target database image migration procedure](docs/upgrading.md#upgrading-the-postgis-database-image)
  before starting the target stack.
- Running `scripts/verify_image.sh` is now a required step before
  `docker compose up` in the install and upgrade guides, and `cosign` is a
  prerequisite. The app service sets `pull_policy: never`, so Compose no
  longer pulls the app image itself and `docker compose pull app` is replaced
  by the script. The guides describe the image as an exact release tag
  verified by digest. Upgrade and rehearsal scripts accept only a full digest
  or a `vX.Y.Z` tag for published images, not floating aliases such as `v1`,
  `v0.11` or `latest`.
- Schema 26 assigns existing personal data, settings, and tracker progress to
  the installation's established account, preserving its IDs and history.
  Requests, workers, and portable operations use explicit account-bound
  connections under restricted database roles whose exact permissions are
  validated at startup. The migration refuses a populated database that has
  no account; follow the
  [schema 26 upgrade notes](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#account-ownership-migration-schema-26).
- The `DATABASE_URL` role must be a superuser or have `BYPASSRLS`. Startup
  refuses to run migrations as any other role, because forced row-level
  security would make a data migration silently skip rows. The canonical
  Compose `mileage` role already qualifies.
- Personal settings and mileage-rate overrides are imported once from the old
  configuration and are then changed in Settings. Editing their environment
  variables no longer overrides stored preferences.
- Tracker labels become account-owned devices, and Settings > Tracking issues,
  rotates, and revokes per-device credentials. An issued username is a
  readable slug of the device name plus a short random suffix (for example
  `work-iphone-7k3q`), and the setup card adds a Copy button beside the URL,
  username, and password. `INGEST_USERNAME` and `INGEST_PASSWORD` are
  imported once on upgrade as a legacy adapter; editing them later does not
  rotate, restore, or recreate a credential.
- Temporary ingest throttling answers 503 instead of 429, because OwnTracks
  for iOS deletes a queued fix on any 4xx response.
- Portable exports use format 3. Imports still accept format 1 and 2 bundles.
- Schema-26 backups include protected database-role state, and the matching
  restore reconstructs permissions before startup. Rolling back after the
  migration requires restoring the verified pre-upgrade archive with the
  previous exact image.
- A Dashboard trip row opens the trip when clicked anywhere outside its
  category, edit, and More controls, as archive rows already did.
- The Dashboard's Needs attention link opens the whole Review queue, and its
  count covers every unclassified trip, not only the displayed week.
- Hovering or pressing Business or Personal previews that category's color
  instead of the accent color.
- In Review, entering or choosing a business purpose selects Business when no
  category is chosen yet. An existing choice is left alone.
- The archive's merge dialog shows and announces Processing... while a merge
  runs.
- Trip Detail's Advanced trip tools are one row of tools (Merge, Split, Name
  start, Name end) that opens one at a time. Merge uses one form with Merge
  with previous and Merge with next, and shows and announces Processing...
  while it runs.
- `APP_URL` must be an absolute `http` or `https` URL with a host and no user
  information, query or fragment to be used in emailed verification and
  password reset links. Otherwise startup logs a warning and those links are
  disabled, so check an existing value before relying on **Forgot password?**
  or login-email changes. See [Email](docs/configuration.md#email).
- The invitation and password reset pages check that the confirmation matches
  the new password before submitting, and a rejected submission explains how to
  recover the token.
- Imports are admitted per account instead of locking shared tables, so a large
  import no longer stalls tracker intake for other accounts. A competing
  import for the same account receives `503` with `Retry-After`; wait and
  submit it again. Detector runs and structural trip edits likewise lock per
  account, so one account's long detector run no longer blocks another's
  split, merge or import.
- Background workers take bounded turns. Accounts and worker types rotate
  after each device, trip, coordinate, email kind or retention batch (at most
  1,000 expired raw messages), and ready backlogs continue without waiting for
  the next sweep. Worker status reports completed, retryable and failed
  attempts truthfully, and idle detector runs no longer wake downstream
  workers.
- Road-snap and reverse-geocode failures no longer starve later work. Snap
  attempts are timestamped (schema 38) and retried oldest first, and geocode
  retries persist per coordinate with exponential backoff from 60 to 3,600
  seconds and resumable discovery in pages of 500 trips (schema 41), so both
  survive a restart. Reverse lookup, address search and diagnostics share one
  `GEOCODE_MIN_INTERVAL_S` pacer.
- Every email send runs under a fixed 30-second transport deadline covering
  DNS, connection, TLS, authentication and transfer. A timed-out digest is
  left for the next-hour retry and can duplicate a message the relay already
  accepted; a failed password-reset or confirmation send revokes its link. See
  [Email](docs/configuration.md#email).
- Annual and date-range reports no longer compute trip continuity badges they
  do not show, which makes large report selections much faster. Report content
  is unchanged.
- Settings > Device status shows one row per tracking device, with the latest
  payload `tid` as detail, so a `tid` change no longer splits a device into two
  rows. A startup security-contract mismatch now names the offending relation,
  role, privilege or policy, and startup rejects unexpected function and
  sequence privileges.
- `.env.example`, and so a configuration from `scripts/generate_env.sh`, now
  sets `INITIAL_ADMIN_SIGNUP=0`. Create the first administrator with
  `python -m app.manage_account create-admin`, or set it to `1` to allow one
  browser signup before any account exists.
- ntfy topics are validated against ntfy's topic format: 1 to 64 letters,
  digits, hyphens or underscores. Settings refuses any other topic, the topic
  is sent as one encoded URL path segment, and a saved topic that does not
  match is skipped with a logged warning instead of being sent.

### Fixed

- Restore legacy PostGIS backups into fresh images that do not pre-create
  extension schemas. Schema preparation and archive restore now share one
  transaction.
- Refuse to attach a newly created QA database container to an orphaned
  persistent volume; recover it with its original image or a verified backup.
- The inline edit card's recent-purpose picker no longer covers the purpose
  field, so the field accepts typing and shows the chosen purpose.
- A successful split no longer briefly reports that it did not complete
  before the trip list loads.
- Review announces the remaining count from a persistent live region after each
  card change, and reads trip distance with its unit.
- OIDC callback failures, such as the invitation capacity refusal or a sign-in
  by an account that was never invited, now show the sign-in or invitation page
  with the message instead of raw JSON; a failed link or reauthentication for a
  signed-in account returns to Account Settings. See
  [OIDC sign-in](docs/oidc.md).
- With a mileage rate on file but no business miles, the Trips year-to-date
  figure, annual and range reports, digests and vehicle stats show a `$0.00`
  deduction instead of reporting that no rate is on file.
- Portable exports read one consistent snapshot, so references created or
  deleted during an export can no longer produce an inconsistent bundle.
- Concurrent backups to the same output are refused instead of overwriting each
  other, and restore inspects the container state before it starts. See
  [One-off backup](https://github.com/MeandrousShark/odograph/blob/v1.4.2/docs/backups.md#one-off-backup).
- Ingest acknowledges and drops a body that is nested too deeply or holds an
  over-long integer instead of failing with a server error, and drops a fix
  whose `tst` is out of range. An out-of-range `acc`, `vel` or `alt`, or a
  `batt` outside 0 to 100, is stored as empty while the fix is kept. Portable
  import reports such a file as invalid JSON.
- Invitation pages check the form token before counting a failed attempt.

### Security

- Uvicorn access logs no longer record query strings. Client, method, path,
  HTTP version and status are still logged.
- XLSX exports and report workbooks store text as text, so imported or
  user-entered values beginning with `=` are not evaluated as formulas. CSV
  output is unchanged.
- Ingest stores only `location`, `transition`, `waypoint`, and `waypoints`
  messages. Other message types, including the configuration dump OwnTracks'
  Publish Settings button sends (which contains the tracker's plaintext
  password), are acknowledged and discarded instead of being stored in
  `raw_messages`.
- Schema 27 deletes the `dump` and `configuration` messages that earlier
  releases stored in `raw_messages`. Backups made before upgrading can still
  contain them; see [Backups](docs/backups.md#what-the-archive-covers-and-what-it-doesnt).
- Schema 28 enables and forces PostgreSQL row-level security on every
  account-owned table. The restricted runtime role reads and changes only the
  rows of the account bound to its transaction, and none without one. Startup
  and restore validate the `ownership-activated-v1` contract.
- Third-party GitHub Actions in the workflows are pinned to full commit SHAs,
  with the release tag recorded in a trailing comment.
- The signature verification documentation uses the exact certificate
  identity. The looser regular-expression fallback and the wildcard identity
  patterns in the release procedure are removed.
- Under `FORWARDED_ALLOW_IPS=*`, the client address is the rightmost
  `X-Forwarded-For` entry, the address the immediate proxy saw, instead of the
  leftmost entry. Values a client sends ahead of it no longer become the
  recorded address or the key of the address-based sign-in and ingest limits,
  even when the proxy appends to the incoming header. Exact addresses and
  CIDRs keep uvicorn's right-to-left handling. With a CDN, tunnel or second
  proxy in front of your reverse proxy and `*`, every client now shares the
  outer proxy's address and one rate limit; set `FORWARDED_ALLOW_IPS` to each
  proxy's exact address. See
  [Trusting forwarded headers](docs/reverse-proxy.md#trusting-forwarded-headers).
- The nginx example in [Reverse proxy and TLS](docs/reverse-proxy.md#nginx) now
  sets `X-Forwarded-For` to the connecting address instead of appending to the
  incoming header, so the application receives one value set by the proxy.
  The application no longer depends on this to record the right address, but
  if you copied the earlier example, changing that line to
  `proxy_set_header X-Forwarded-For $remote_addr;` and reloading nginx is
  recommended, so anything else that reads the header sees the same address.
  The Caddy example needs no change. See
  [Trusting forwarded headers](docs/reverse-proxy.md#trusting-forwarded-headers).
- The failed sign-in and password-reset limiters track up to 16,384
  addresses. When the table is full, the address whose last failure is
  oldest is dropped to make room, so a new address is never refused only
  because many others have failed recently.
- Local sign-in password checks share the same two-slot verification limit as
  the other sign-in paths. While both slots are busy, `/login/local` answers
  `429` without checking the password.

### Migrations

- Migrations 026 to 044 predate migration classes and carry no
  `-- migration-class:` header, so they have no per-migration label. The
  [Upgrading to 1.0](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#upgrading-to-10) section summarizes
  their operator impact, including a long first startup.
- Migration 045 (`rewrite`) drops the single-account unique index and
  administrator-only check on `accounts` and makes new accounts default to
  non-administrator. Stored rows are unchanged.

### Supported upgrade path

- Any published `v0.10.x` or `v0.11.x` release may upgrade directly to 1.0.
  Older releases should first follow the supported upgrade path to `v0.11.3`.
  An installation from `v0.11.0` or earlier must first apply the v0.11.1
  road-snap correction if it has not; see
  [Upgrading to 1.0](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#supported-starting-versions).
- Prior-release artifact upgrade gate: release preflight ran the Docker
  Compose upgrade drill from `v0.10.2`, `v0.11.0`, `v0.11.1` and `v0.11.3` to
  this release before it was tagged. `v0.10.0` and `v0.11.2` share these
  schema 25 upgrade paths.

### Breaking changes

- The `DATABASE_URL` role must be a superuser or have `BYPASSRLS`.
- An installation on the older `postgis/postgis:16-3.4` database image must
  follow the fresh-target database image migration procedure.
- Schema 27 permanently deletes stored OwnTracks `dump` and `configuration`
  messages.
- Startup refuses `WEB_CONCURRENCY` or `UVICORN_WORKERS` set to anything other
  than one, because shared capacity limits are per process. Unset them or set
  them to `1`. See [Shared capacity](https://github.com/MeandrousShark/odograph/blob/v1.4.2/docs/configuration.md#shared-capacity).
- Startup refuses a `public` schema whose relations do not match the
  application's table list exactly, so move any added table to another
  schema first.
- Startup refuses a `SESSION_SECRET` shorter than 32 characters. Before
  upgrading, replace a shorter value with one from `openssl rand -base64 32`;
  this signs out every browser.
- Startup refuses an `NTFY_TOPIC` that is not 1 to 64 letters, digits, hyphens
  or underscores.
- No exact-image rollback is supported from 1.0 to a 0.x release. Recovery
  restores the verified pre-upgrade backup into a fresh volume under the old
  image and loses every write made after that backup. See
  [Upgrading to 1.0](https://github.com/MeandrousShark/odograph/blob/v1.4.0/docs/upgrading.md#upgrading-to-10).

## [0.11.3] - 2026-10-12

### Security

- Refresh the Python 3.13 runtime base image to OpenSSL `3.5.7-1~deb13u3`,
  which fixes CVE-2026-84782, and apply the pending Debian security update
  for `liblzma5`.

### Correcting road-snapped trips from before v0.11.1

If you are upgrading from v0.11.0 or earlier and have not applied the v0.11.1
road-snap correction, apply it now. Save the values it changes first, so the
correction can be reversed without restoring a backup. In `psql`:

```sql
\copy (SELECT id, distance_snapped_m FROM trips WHERE distance_snapped_m IS NOT NULL AND distance_m > 0 AND distance_snapped_m / distance_m < 0.85) TO 'snap-correction.csv' CSV HEADER

UPDATE trips SET distance_snapped_m = NULL
WHERE distance_snapped_m IS NOT NULL
  AND distance_m > 0
  AND distance_snapped_m / distance_m < 0.85;
```

Keep `snap-correction.csv` with your backups. The saved file lives outside
the database, so it adds no table that a later upgrade would have to account
for.

### Supported upgrade path

- `v0.11.2`, `v0.11.1` and `v0.10.2` may upgrade directly to `v0.11.3`.
  Earlier releases should first follow the supported upgrade path to
  `v0.10.2`.

### Breaking changes

- There are no breaking application, database, configuration, or operational
  changes. Schema version 25, detector version 2, and portable format 2 are
  unchanged.

## [0.11.2] - 2026-09-23

### Changed

- The inline trip editor on the Dashboard and Trips list now shows the trip's
  date, time, route and distance above the form, so it is clear which trip is
  being edited.

### Fixed

- Split trip works again. Confirm split no longer relies on an
  expression the Content Security Policy blocks, which previously stopped the
  request from being sent in v0.6.0 through v0.11.1. Split mode now explains
  how to pick a point, keeps the map and confirmation together, marks the
  chosen point and shows progress. See [Known issues](docs/known-issues.md).
- Failed requests now show the reason in a banner instead of leaving the page
  unchanged.
- On desktop, the current-page bar under Settings and Account Settings now sits
  on the header line and spans the control, matching the other pages.

### Correcting road-snapped trips from before v0.11.1

If you are upgrading from v0.11.0 or earlier and have not applied the v0.11.1
road-snap correction, apply it now. Save the values it changes first, so the
correction can be reversed without restoring a backup. In `psql`:

```sql
\copy (SELECT id, distance_snapped_m FROM trips WHERE distance_snapped_m IS NOT NULL AND distance_m > 0 AND distance_snapped_m / distance_m < 0.85) TO 'snap-correction.csv' CSV HEADER

UPDATE trips SET distance_snapped_m = NULL
WHERE distance_snapped_m IS NOT NULL
  AND distance_m > 0
  AND distance_snapped_m / distance_m < 0.85;
```

Keep `snap-correction.csv` with your backups. The saved file lives outside
the database, so it adds no table that a later upgrade would have to account
for.

### Supported upgrade path

- `v0.11.1` and `v0.10.2` may upgrade directly to `v0.11.2`. Earlier releases
  should first follow the supported upgrade path to `v0.10.2`.

### Breaking changes

- There are no breaking application, database, configuration, or operational
  changes. Schema version 25, detector version 2, and portable format 2 are
  unchanged.

## [0.11.1] - 2026-09-20

### Fixed

- **A partial road-snap no longer reports itself as the whole trip.** When a
  trace leaves the provisioned OSRM extract, OSRM matches only the spans it
  has road data for and returns null tracepoints for the rest. The length of
  that fragment was stored and used as the trip's distance, so the unmatched
  miles left the displayed figure, every mileage total, and the deduction,
  and the map framed only the matched part. A snapped route covering less
  than 85% of the trip's own raw GPS distance is now recorded without a
  snapped distance, which falls the display back to the raw distance. The
  partial route is still drawn, beneath the raw track rather than in place of
  it, and no longer takes over the map framing. The trip page reads
  **Road-snap incomplete, showing raw GPS distance**. See
  [docs/osrm.md](docs/osrm.md).

### Correcting existing trips

Trips snapped before this release keep their stored partial distance until
they are next re-snapped. To correct them in place, against a database you
have backed up first:

```sql
UPDATE trips SET distance_snapped_m = NULL
WHERE distance_snapped_m IS NOT NULL
  AND distance_m > 0
  AND distance_snapped_m / distance_m < 0.85;
```

There is no schema change and nothing to migrate. The statement is not
reversible without that backup, because it discards the partial value.

### Supported upgrade path

- `v0.11.0` and `v0.10.2` may upgrade directly to `v0.11.1`. Earlier releases
  should first follow the supported upgrade path to `v0.10.2`.

### Breaking changes

- There are no breaking application, database, configuration, or operational
  changes. Schema version 25, detector version 2, and portable format 2 are
  unchanged.

## [0.11.0] - 2026-09-14

### Added

- **Archive matching selection.** **Select all matching** selects every trip
  matching the current filters across unloaded pages and months as a
  request-time snapshot. Explicit selections persist through pagination and
  successful bulk-update refreshes, while filter or history navigation clears
  them.

### Changed

- **Dashboard week navigation.** A **Current week** link appears beside the
  week arrows when viewing another week, and the week heading remains a
  shortcut to the current week.
- **Trips selection actions.** Failed requests and actions preserve the
  selection, and successful **Delete selected** clears it. Desktop keeps the
  bulk controls together; on phones, a compact selected-count strip has an
  **Actions** button that opens a panel with the same controls.

### Security

- Add release preflight checks for native amd64 and arm64 builds, dependency
  and image vulnerabilities, release metadata, and SBOM generation before
  creating an immutable release tag.

### Supported upgrade path

- `v0.10.0` and `v0.10.2` may upgrade directly to `v0.11.0`. Earlier releases
  should first follow the supported upgrade path to `v0.10.0`.

### Breaking changes

- There are no breaking application, database, configuration, or operational
  changes. Schema version 25, detector version 2, and portable format 2 are
  unchanged.

## [0.10.2] - 2026-09-12

### Added

- Delete selected trips from the Trips bulk action bar, with confirmation and
  all-or-nothing deletion that preserves linked expenses and location data.

### Fixed

- Oversized avatar uploads show an error within Account Settings and keep the
  upload form usable.
- Settings and Account Settings show the desktop navigation accent bar when
  they are the current page, with a matching mobile account indicator.
- The mileage rate explanation follows the Settings help-text width while
  keeping the rate table independently scrollable.
- Enable safe-area viewport sizing so mobile navigation can reserve space for
  the home indicator, with content padding for screen cutouts.

### Security

- Refresh the Python 3.13 runtime base image to include current OS package
  security patches.

### Supported upgrade path

- `v0.10.0` may upgrade directly to `v0.10.2`. Earlier releases should first
  follow the supported upgrade path to `v0.10.0`.

### Breaking changes

- There are no breaking application, database, configuration, or operational
  changes.

## [0.10.1] - 2026-09-12

Unpublished: image vulnerability scans failed before release publication. The
immutable source tag is retained; use v0.10.2 instead.

### Added

- Delete selected trips from the Trips bulk action bar, with confirmation and
  all-or-nothing deletion that preserves linked expenses and location data.

### Fixed

- Oversized avatar uploads show an error within Account Settings and keep the
  upload form usable.
- Settings and Account Settings show the desktop navigation accent bar when
  they are the current page, with a matching mobile account indicator.
- The mileage rate explanation follows the Settings help-text width while
  keeping the rate table independently scrollable.
- Enable safe-area viewport sizing so mobile navigation can reserve space for
  the home indicator, with content padding for screen cutouts.

### Supported upgrade path

- `v0.10.0` may upgrade directly to `v0.10.1`. Earlier releases should first
  follow the supported upgrade path to `v0.10.0`.

### Breaking changes

- There are no breaking application, database, configuration, or operational
  changes.

## [0.10.0] - 2026-09-10

Recordkeeping and interface redesign release. Odograph can now distinguish
trips that should not be included in particular mileage totals, attach
trip-specific expenses, and retain optional endpoint labels for manual trips.
The main pages also receive a responsive visual redesign, with a new weekly
Dashboard and denser trip workflows. This release includes migrations 022
through 025.

### Added

- **Trip exclusions.** Mark a trip as `Not one of my vehicles` when it does
  not belong in any vehicle total, or as `My vehicle, someone else drove`
  when the miles belong in the vehicle total but not the mileage deduction.
  Exclusions are available in Trip Detail, inline editing, Review, manual
  entry, batch actions, and archive filters, and are reflected in Dashboard,
  Reports, Stats, expenses, odometer reconciliation, notifications, exports,
  and portable bundles.

- **Trip-linked expenses.** Link an expense to the trip that incurred it and
  create trip-specific expenses from Trip Detail. Vehicle, date, and excluded
  trip conflicts are shown as warnings while preserving both records. A link
  is detached if its trip is deleted, including during reprocessing;
  reprocessing logs the detachment for operator visibility.

- **Account avatars.** Upload, display, and remove an administrator avatar
  from Account Settings. Avatar files are checked for supported image content,
  size, and dimensions before they are stored.

- **Manual trip endpoint labels.** Add optional custom start and end labels to
  unrouted manual trips. Labels are shown in trip details, archive results,
  editing surfaces, exports, portable bundles, and archive search, with a
  100-character limit.

- **Weekly Dashboard.** View weekly mileage totals, category and exclusion
  states, attention items, and dense trip rows with inline classification.

- **Public usage and installation guides.** The README now provides separate
  install and usage paths. New guides cover first use and a minimal two-file
  Compose installation, with updated OwnTracks and operator documentation.

### Changed

- **Interface redesign.** The application has a responsive desktop and mobile
  shell, shared controls and icons, System/Light/Dark themes, and browser-local
  Purple, Blue, Green, and Red accent choices. Dashboard, Trips, Review, Trip
  Detail, Report, Stats, Expenses, Settings, and authentication pages now use
  the redesigned layouts.

- **Trips archive.** The archive now uses dense responsive rows, date presets,
  filter controls, canonical filter URLs, in-place history updates, paginated
  month results, persistent selection for bulk actions, inline classification,
  and a dedicated manual-trip page.

- **Review and Trip Detail.** Review uses explicit Next, Skip, and Undo
  actions with redesigned category controls and mobile behavior. Category
  selection stays as a draft until Next saves it with the other visible fields
  and advances. Review has no custom keyboard shortcuts. Trip Detail provides
  the updated route, expense, edit, and endpoint-label presentation.

- **Portable data compatibility.** The portable bundle format advances from
  format 1 to format 2 to carry trip exclusions and expense links. Format 1
  bundles remain importable, with omitted new fields treated as unset.

### Fixed

- Responsive layouts and touch controls were corrected across the redesigned
  pages, including narrow screens, mobile action areas, native disclosure
  controls, manual-entry controls, file inputs, and expense forms.

- Archive edits, deletion, and classification refresh filtered results and
  month/year totals. Older navigation responses cannot overwrite newer changes.
  Totals continue to exclude `Not one of my vehicles` trips.

- Manual route previews discard stale results when endpoints change and
  preserve distances entered by the user.

- Review saves run in order so older autosaves cannot overwrite newer edits
  or race with Next and Skip.

### Supported upgrade path

- `v0.9.2` may upgrade directly to `v0.10.0`. Earlier releases should first
  upgrade to `v0.9.2`.
- The database schema advances from 21 to 25 through migrations 022, 023,
  024, and 025. The migrations add nullable trip exclusion, expense-link,
  account-avatar, and manual-endpoint-label fields, so existing records retain
  their prior behavior.
- Apply the migrations in order against the existing database. Take and
  validate a database backup before upgrading.

### Breaking changes

- None. There are no required configuration changes, route or API contract
  breaks, new runtime dependencies, or detector-version changes. OSRM remains
  optional.
- The migrations are forward-only. If an application rollback is required
  after migration, restore the validated pre-upgrade database backup and
  discard writes made after the upgrade before starting the earlier version.

## [0.9.2] - 2026-08-26

Release tooling maintenance. This release repairs the disposable upgrade and
rollback drill for the account model introduced in `v0.8.0`, and adds a
verified pre-deploy database backup path for installations managed directly by
Podman or Docker rather than Compose.

There is no application behavior change and no database migration. The schema
remains at 21.

### Added

- **Direct-container database backups.** `scripts/backup_database.sh` now
  accepts `--container NAME` and runs through an explicitly selected or
  autodetected Podman or Docker runtime. The direct-container path retains the
  same archive verification, checksum, manifest, overwrite protection, and
  failure cleanup as the existing Compose path. This gives Quadlet deployments
  a scripted, gated pre-deploy backup without requiring a Compose frontend.

### Fixed

- **Upgrade and rollback drills now support the current account model.** The
  drill capability-detects the legacy `/setup` flow or the `v0.8.0` and later
  `/signup` flow, validates the matching authentication schema after rollback,
  and reports missing environment keys instead of aborting silently. The
  legacy `v0.7.6` to `v0.8.0` path remains supported.

### Supported upgrade path

- `v0.9.1` may upgrade directly to `v0.9.2`. Earlier releases should upgrade
  to `v0.9.1` first.

### Breaking changes

- None. There is no migration; the schema stays at 21. There are no
  application, configuration, runtime-dependency, or detector-version changes.

## [0.9.1] - 2026-08-26

Interface, analytics, and manual-routing release. The trip archive is now
searchable, the Stats page supports longer-horizon analysis and drill-downs,
the review flow is faster from the keyboard, and a manual trip can carry a
router-computed path and distance. Authentication pages and narrow-screen
layouts also receive a consistency and accessibility pass.

There is no database migration in this release; the schema remains at 21.
OSRM remains optional, and every existing workflow continues to work without
it.

`0.9.0` was tagged but never published: its release build was stopped by the
blocking image scan, and a release is recut under a new version rather than
retried under the same one. `0.9.1` is that recut and carries the same
application changes plus the base-image refresh described under Security.

### Added

- **Routed manual trips.** When OSRM is configured, a manual trip can now be
  routed between two named places or two points selected on a map. The form
  previews the route, fills in the routed distance, and lets you override that
  distance before saving. The saved trip carries its route and endpoints, and
  its detail page shows the route on the existing map.

  Routing is an enhancement rather than a requirement. A trip with no route
  selection saves exactly as before. If routing is unavailable, a trip with a
  hand-entered distance still saves without geometry and explains what
  happened; a blank distance returns to the form for correction.

- **Text search across the trip archive.** `/trips` can search notes, business
  purpose, start and end place names, and cached start and end addresses,
  case-insensitively and by substring. Search combines with category, date,
  and vehicle filters and follows the trip set through archive pagination,
  export, and the review flow.

- **Long-horizon Stats views.** The Stats page gains year navigation,
  arbitrary date-range and vehicle filters, a five-year monthly comparison,
  a quarterly business-versus-personal share chart, and a per-vehicle table of
  mileage, expenses, and mileage deduction. Monthly, weekly, and year-over-year
  chart bars link to the corresponding filtered trip archive.

- **One-step review undo.** The review page now has a clickable `Undo (z)`
  action that restores the immediately preceding classification or skip,
  including after the final card. A status message confirms the restored trip
  and count. Undo is intentionally kept in browser memory for the current
  review pass rather than creating durable history.

### Changed

- **Review is more keyboard-friendly and preserves visible edits.** `b`, `p`,
  `s`, and unmodified `z` perform Business, Personal, Skip, and Undo while
  normal browser Ctrl/Cmd+Z behavior and focus and dialog guards remain intact.
  Purpose, Vehicle, and Notes now save atomically with either a classification
  or a skip, and an unassigned trip visually selects the active default vehicle
  until the next action saves it.

- **Stats charts are easier to read and explore.** All four bar charts now
  have numeric Y-axis labels, gridlines, and per-bar hover tooltips. Mileage
  axes use rounded mile values, the category-share chart uses percentages,
  and wide multi-quarter charts allocate enough space to keep their labels
  distinct.

- **Authentication and shared controls use a more consistent layout.** Sign
  in, initial signup, legacy account establishment, and Account Security now
  use centered card surfaces with consistent spacing. Repeated dialog, field,
  vehicle-selection, notes, and card patterns now share common components.
  Editable notes fields have more horizontal padding, Settings action columns
  align consistently, and the dashboard's manual-trip action matches its
  neighboring archive action.

- **The public documentation is easier to follow.** The README was rewritten
  in plain language, the OwnTracks guide now covers practical battery and
  region settings on iOS and Android, and the OSRM, privacy, security, and
  configuration guides describe routed manual trips. The install guide also
  documents floating minor image tags such as `v0.9` for operators who want
  patch updates without crossing a minor release.

- **Contributor test installs are reproducible.** CI and contributor guidance
  now use an exact Python 3.13 test-dependency lock, and a task-isolated helper
  starts disposable PostGIS databases safely for concurrent test runs.

### Fixed

- **OpenStreetMap tiles load again under the application's security headers.**
  The previous `same-origin` referrer policy suppressed the header that the
  public tile service requires, producing a 403 error tile on maps. The policy
  is now `strict-origin-when-cross-origin`, which sends only the deployment
  origin to a cross-origin tile host, never the viewed path or query string.

- **Narrow layouts keep content and controls usable.** Review actions now fit
  at 320px, report tables, the per-vehicle Stats table, and the Diagnostics
  Workers table scroll within their own sections, and native disclosure
  controls meet the existing 44px minimum height with centered labels. The
  trip search and filter bar also wraps without squeezing labels or creating
  horizontal page overflow.

### Security

- **Manual-route preview and saving do not trust the browser.** The preview is
  authenticated, same-origin, and CSRF-protected. Final submission resolves
  the selected endpoints and calls OSRM again on the server instead of
  accepting client-supplied geometry. Coordinates, distances, and GeoJSON are
  validated, and routing failures do not expose the OSRM address,
  configuration, coordinates, or internal exceptions.

- **Refreshed the container base image.** The base is repinned to a current
  `python:3.13-slim` digest, which picks up the distribution's fixes for four
  util-linux advisories, and the image additionally upgrades openssl to the
  version that fixes `CVE-2026-14456`. A digest pin is reproducible but does
  not receive rebuilt packages, so it is now re-resolved as part of preparing
  a release.

- **Removed pip from the published image.** Nothing at runtime resolves or
  installs packages, so pip and its vendored dependencies are no longer
  shipped. This removes the vendored `msgpack` and `setuptools` copies that
  recent pip releases declare in their own SBOM. The image scans with no
  fixable HIGH or CRITICAL findings and no scan acceptances.

### Supported upgrade path

- `v0.8.0` may upgrade directly to `v0.9.0`. Earlier releases should upgrade
  to `v0.8.0` first.

### Breaking changes

- None. There is no migration; the schema stays at 21. There are no required
  configuration changes, no new runtime dependencies, and no detector-version
  change. OSRM remains optional.

## [0.8.0] - 2026-08-11

Installation and sign-in release. A new instance is now set up the way most
self-hosted applications are: obtain the release files, generate `.env`, run
Compose once, and create the administrator account in the browser. There is no
bootstrap token to copy out of a log and no second edit of `.env`. Sign-in also
becomes a single account that can hold both a password and a linked identity
provider, replacing the two unrelated ways into the same instance.

Odograph is still a single-user application. Exactly one account exists, it is
always the administrator, and all trips and settings remain instance-wide. The
database enforces that limit. This release adds the account groundwork that a
future multi-user version can build on, without adding a second user.

This release contains two database migrations and takes the schema from 19 to
21. Read the "Breaking changes" and "Supported upgrade path" sections below
before upgrading, and take a verified backup first.

### Added

- **Create the first administrator in the browser.** A brand-new instance
  offers an account-creation form on first visit, where you choose an email
  address and password. That first account becomes the sole administrator, and
  both signup routes close permanently once it exists. Two people submitting
  the form at the same moment still produce exactly one account.

- **A new Account Security page, linked from Settings.** It shows your login
  email, lets you change your password, shows whether an identity provider is
  configured and linked, and offers the link and unlink actions along with
  short recovery guidance.

- **Optional linked single sign-on.** A signed-in administrator can
  deliberately link the configured OIDC provider to their account by re-entering
  their password and completing a provider authorization. After that, either the
  password or the provider signs you into the same account. The link is anchored
  to the provider's stable issuer and subject, so a changed email address at the
  provider does not break sign-in. A matching email address on its own never
  creates or selects a link. Unlinking asks for your current password and leaves
  password login working.

- **An operator recovery command.** If you are locked out or the provider is
  unavailable, you can create the missing first account or reset the existing
  password from inside the application container:

  ```sh
  docker compose exec app python -m app.manage_account create-admin
  docker compose exec app python -m app.manage_account reset-password
  ```

  The same commands work through `podman-compose exec app`. Passwords are read
  interactively or from protected standard input, never from a command-line
  argument, and no password, hash, or database URL is printed.

- **A grouped environment-variable reference at `docs/configuration.md`.**
  Every supported variable is documented there by area: authentication,
  detector behavior, interface, retention, external services, and worker
  scheduling.

- **A release consistency check.** Release preparation and the release workflow
  now verify that the changelog section, the Compose image tag, the documented
  install instructions, and the version the running application reports all
  agree before anything is published.

### Changed

- **`.env.example` is now the runnable baseline rather than a full catalog.**
  It contains the three generated secrets, the initial-signup setting, the
  display timezone, and the safe loopback proxy default. Optional integrations
  stay unset, and the exhaustive list moved to `docs/configuration.md`. The
  generator still refuses to overwrite an existing `.env`, applies restrictive
  permissions, and never prints a generated secret.

- **The README separates the install path from everything optional.** The
  critical path is a short ordered sequence pinned to an exact release tag,
  followed by a post-install checklist covering the reverse proxy, Account
  Security, OwnTracks, backups, optional services, and security hardening.

- **Sessions now identify an account rather than a standalone login.** Both
  password and provider sign-in produce the same kind of session and the same
  access.

### Removed

- **`ADMIN_TOKEN` and the `/setup` bootstrap page.** Neither is part of
  installation, sign-in, or recovery any more. An existing `.env` that still
  contains `ADMIN_TOKEN` starts normally; the value is ignored, is never
  printed, and cannot enable any authentication path.

### Security

- **Sensitive changes sign out other sessions.** Changing your password,
  resetting it with the operator command, and unlinking the provider all
  invalidate previously issued sessions for the account. The browser that
  changed the password keeps a valid replacement session.

- **Public registration cannot open by accident on upgrade.** The
  `INITIAL_ADMIN_SIGNUP` setting is treated as disabled whenever it is absent,
  so upgrading an existing installation never exposes an account-creation form.
  It is also ignored entirely once an account exists, so there is no cleanup
  step after signup.

- **The database, not only a route check, enforces the single-account limit.**
  A second account cannot be inserted while this constraint exists.

- **Account creation, password changes, recovery, linking, and unlinking are
  CSRF-protected** and use the existing failed-login rate limiter where
  credentials are checked. Failures are generic and do not reveal whether an
  unrelated identity exists.

- **Provider tokens are not retained.** Odograph stores the linked issuer,
  subject, and safe display metadata, and discards access, refresh, and ID
  tokens after the callback. No password material, token, or raw provider claim
  appears in the interface, logs, or errors.

### Supported upgrade path

- `v0.7.6` may upgrade directly to `v0.8.0`. Earlier releases should upgrade to
  `v0.7.6` first.

### Breaking changes

- **Two forward-only database migrations run, taking the schema from 19 to 21.**
  Migration 020 moves an existing local administrator into account ID 1 without
  changing its normalized email or password hash, so the old password keeps
  working. Migration 021 adds the linked-identity table. No trip, point, report,
  or settings row becomes user-owned.

- **Once those migrations commit, starting the previous image against the same
  database is not a supported rollback.** The supported way back is restoring
  the verified pre-upgrade backup into a fresh volume, which also discards any
  account or linked identity created after that backup. Take and verify a
  backup before upgrading.

- **`/setup` no longer exists and `ADMIN_TOKEN` no longer does anything.** Any
  bookmark, script, or automation that relies on either will fail.

- **An installation that previously used the identity provider with no local
  account must complete a one-time transition.** Public signup stays closed on
  upgrade. Sign in with the existing provider and continue at
  `/account/establish`, which sets a local password and links the current
  provider identity together in one step. Where `ALLOWED_EMAIL` is configured it
  continues to gate that one transition; where it is not, any identity the
  provider accepts can reach it, which preserves the installation's existing
  trust boundary. Use the operator command instead if that boundary is too broad
  or the provider is down.

- **`ALLOWED_EMAIL` is no longer an authorization substitute for a linked
  identity.** It is retained only for the legacy transition above and is
  documented as deprecated.

## [0.7.6] - 2026-08-10

Maintenance release: punctuation consistency in the interface and exported
files, plus a large internal refactor and test cleanup. No user-facing feature
and no database migration; the schema stays at 19.

### Changed

- **Standard punctuation across the interface and exported files.** En and em
  dashes in on-screen text and in exported CSV and spreadsheet files are
  replaced with plain ASCII punctuation, so text renders consistently across
  fonts, terminals, and spreadsheet tools.

- **Substantial internal code consolidation.** Duplicated formatting, query,
  notification, report, and structural code now each have a single owner, and
  the test suite was audited and de-duplicated. These are internal changes with
  no effect on behavior.

### Supported upgrade path

- `v0.7.0`, `v0.7.1`, `v0.7.2`, `v0.7.3`, `v0.7.4`, and `v0.7.5` may upgrade
  directly to `v0.7.6`.

### Breaking changes

- None. There is no migration; the schema stays at 19. No configuration
  changes, and no operational changes beyond the usual image pin bump.

## [0.7.5] - 2026-08-09

Internal robustness release: concurrency correctness, background-worker
resilience, and event-loop responsiveness. No user-facing feature and no
database migration; the schema stays at 19.

### Changed

- **Large exports and trip detection no longer block other requests.**
  Building a large CSV or spreadsheet export, serialising a full-data JSON
  export, and running a trip-detection pass now happen off the main
  request-handling thread, so the app stays responsive to other requests
  while that work runs.

- **The Settings workers table shows a new "Last skip" column.** A background
  worker run that is skipped because another run already holds its lock is now
  recorded and shown separately, instead of being indistinguishable from a
  successful run.

### Fixed

- **A trip's snapped route can no longer be overwritten with a stale result.**
  If a trip's points changed through a background detection pass while its
  route was being matched to roads, the finished match could overwrite the
  updated trip with an out-of-date route. The result is now discarded when the
  trip changed underneath it, and the trip is re-matched on the next pass.

- **A hand classification can no longer be silently lost to a background
  detection pass.** Classifying a trip as business or personal at the moment a
  detection pass replaced that trip used to report success while dropping the
  classification. It now reports a clear error so the classification can be
  re-applied, and automatic rule-based tagging can never overwrite a trip that
  was classified by hand.

- **Splitting a trip and editing places or tagging rules are now fully
  transactional.** A trip split now holds the detector lock across its whole
  operation and reads the trip fresh under that lock, and a place or
  tagging-rule change now applies its re-tagging in the same transaction, so a
  failure part way through can no longer leave settings and trip
  classifications inconsistent.

- **The monthly summary and filing-reminder emails no longer risk stalling.**
  Each of these digests used to borrow a second database connection while
  already holding one, which could stall when the connection pool was busy.
  They now do all their work on the single connection they already hold.

- **Background workers fail more safely.** A worker that stops unexpectedly is
  now logged rather than disappearing silently, a failure during application
  startup now cleanly shuts down the database pool and any workers already
  started, and a run skipped for lock contention is no longer counted as a
  success.

- **Several invalid inputs now return a validation error instead of a server
  error.** A tagging rule referring to a non-numeric or since-deleted place,
  and an invalid vehicle filter on the expenses page, now return a clear
  rejection rather than an internal error. The diagnostics command no longer
  aborts when the geocoder is misconfigured; it names the misconfiguration
  instead. The statistics page's "Review" link now points at the review page.

### Supported upgrade path

- `v0.7.0`, `v0.7.1`, `v0.7.2`, `v0.7.3`, and `v0.7.4` may upgrade directly to
  `v0.7.5`.

### Breaking changes

- None. There is no migration; the schema stays at 19. No configuration
  changes, and no operational changes beyond the usual image pin bump.

## [0.7.4] - 2026-08-08

### Fixed

- **Numeric fields no longer accept the special values "not a number" or
  "infinity".** A mileage rate, an odometer reading, or a place radius could
  be submitted as one of these values and slip past the "must be positive"
  check, because neither that check nor the database catches them. They then
  produced blank or nonsensical figures in reports and exports. Each of these
  fields now rejects such a value with a validation error. A place's
  latitude or longitude that falls outside the valid range is likewise
  rejected now, rather than being silently adjusted to a different location,
  and a mileage rate set through the optional per-year environment variable is
  ignored with a logged warning if it is not a positive finite number.

- **Merging trips no longer silently changes a trip's business or personal
  classification.** Choosing "Keep" when merging now genuinely keeps each
  trip's existing category and its manual-or-automatic ownership, instead of
  quietly resetting the merged trip to unclassified and locking it. Merging
  from a trip's own page no longer defaults to reclassifying the result as
  business. And editing a trip's purpose now marks that trip as classified by
  hand, so a later automatic re-tag cannot revert the change.

- **The exported spreadsheet's two mileage-deduction totals now always
  agree.** The Trips sheet added up each trip's already-rounded deduction
  while the Summary sheet rounded once at the end, so the same workbook could
  show two totals that differed by a cent. Both are now derived the same way
  and match exactly.

- **The annual odometer coverage summary now recognises a fully covered
  year.** When a vehicle had odometer readings on the year's opening and
  closing boundaries, the report still described the coverage as spanning only
  part of the year, because the boundary reading was left out of the
  calculation. That reading is now included, so a fully bracketed year is
  reported as such.

- **A manual trip time that does not exist because of the spring
  daylight-saving change is now rejected.** On the day clocks jump forward,
  the skipped hour (for example 02:30 where the clock goes straight from 02:00
  to 03:00) has no real moment. Entering such a time used to store a different
  instant and display an hour off what was typed. It is now rejected with a
  clear message so the recorded time is always the one entered. Times during
  the autumn change, and overnight trips, are unaffected.

### Security

- **Sign-in, setup, ingest, and form submissions no longer fail with a server
  error on non-ASCII input.** A password, setup token, ingest credential, or
  security token containing non-ASCII characters caused an internal error
  instead of a clean rejection. That error also skipped the failed-attempt
  rate limiter, and an administrator email containing non-ASCII characters
  saved during first-run setup could permanently prevent sign-in. These inputs
  are now compared correctly and rejected cleanly, the rate limiter records
  the attempt, and a non-ASCII administrator email is refused at setup.

- **Signing in through the identity provider now starts a fresh session.** The
  callback that completes single sign-on now discards any pre-existing session
  contents and issues a new security token before establishing the signed-in
  session, closing a session-fixation vector and matching the local sign-in
  path.

- **Password hashing and verification now run off the main request loop**, so
  a sign-in or first-run setup can no longer briefly stall other requests
  while the password is processed.

### Supported upgrade path

- `v0.7.0`, `v0.7.1`, `v0.7.2`, and `v0.7.3` may upgrade directly to `v0.7.4`.

### Breaking changes

- None. There is no migration; the schema stays at 19. No configuration
  changes, and no operational changes beyond the usual image pin bump.

## [0.7.3] - 2026-08-08

### Fixed

- **Editing a place or a tagging rule no longer erases imported trips'
  locations and categories.** Trips brought in from a portable export carry
  their place labels and categories directly, because the export format holds
  no map coordinates. Any place or rule change in Settings re-derives every
  trip's start and end place from its coordinates, and imported trips have
  none, so the app wrote an empty answer over the labels the import had set. A
  second step then reverted every affected trip that a rule had tagged back to
  unclassified, because no rule matched a trip with no places. An imported
  history could silently lose its place names and its business or personal
  categories, dropping those trips out of the mileage totals, after an
  ordinary Settings edit. Imported trips are now left alone by that
  re-derivation, matching the protection they already had from the trip
  detector. Trips recorded normally are re-derived exactly as before.

- **A trip's "merge with previous" and "merge with next" buttons no longer
  appear when the only neighbouring trip is an imported one.** The buttons
  showed whenever any adjacent trip existed, but merging deliberately refuses
  to touch imported trips, so in that situation the button could only fail.
  This was most visible on the first normally recorded trip after an import.

- **A malformed message from a tracking device can no longer stall every
  later location update.** OwnTracks holds onto a message and retries it when
  the server reports an error, which is what stops a brief outage from losing
  a drive. Several malformed messages made the server report an error every
  time, so the device retried the same message indefinitely and every reading
  queued behind it was stuck with it. Trips simply stopped appearing, with
  nothing to indicate why. The affected shapes were a timestamp reported in
  milliseconds instead of seconds (a common device misconfiguration) or
  otherwise outside a sane range, a timestamp that was not a number at all, a
  trigger field arriving as something other than text, and any message
  carrying a value the message store cannot hold: a not-a-number or infinite
  value, a NUL character, or an unpaired surrogate inside a text field. Every
  one of these is now discarded quietly, the way other malformed input was
  already handled, so a single bad message can no longer block the messages
  behind it. Valid content that merely looks unusual, an emoji in a device
  name for example, is unaffected and still stored.

### Supported upgrade path

- `v0.7.0`, `v0.7.1`, and `v0.7.2` may upgrade directly to `v0.7.3`.

### Breaking changes

- None. There is no migration; the schema stays at 19. No configuration
  changes, and no operational changes beyond the usual image pin bump.

## [0.7.2] - 2026-08-07

### Fixed

- **The review page's map now appears with every trip.** Classifying a trip
  as business or personal, or skipping it, brings up the next unclassified
  trip. Its card used to arrive with everything else present but no map, and
  only reloading the page brought the route back. This mattered because the
  review page is meant to be worked through one trip after another from the
  keyboard, and the map is the main thing a trip is judged by. The map now
  appears with every trip as you work through them, with no reloading needed.
- The dashboard's "Add manual trip" link took you to the trips page but left
  the form collapsed, so the action looked like it had done nothing. It now
  arrives with the manual-trip form already open. This works whether or not
  JavaScript is enabled.
- The first column of every table now lines up with the heading above it and
  with the surrounding text. Previously it sat slightly further right than
  its own heading; it was most visible under "By vehicle" on the report page
  and under "Top named routes" and "Most-used places" on the stats page, and
  it applied to the settings page's tables too.
- The report page offered a link to the next tax year even before that year
  had started, which led to an empty report and a dead end. That link is now
  shown but disabled until the year begins, matching how the dashboard
  already treats the coming week. The current year is worked out in the
  display timezone, so it changes over at midnight where the operator is, not
  in UTC. Going to a future year directly by URL still works, which matters
  if a forward-dated expense has put records there.

### Changed

- **Settings now leads with settings.** The diagnostic information and the
  device status block have moved into a single collapsed section at the
  bottom of the page. Everything that was there before is still there, one
  click away.

### Added

- **Signed-in pages now carry a footer showing the running application
  version**, the quickest way to confirm what an installation is running. It
  does not appear on the sign-in or first-run setup pages, so the version is
  not disclosed to anyone who has not signed in, and `/healthz` continues to
  report no version, schema, or component identifiers. The footer carries no
  external links.

### Supported upgrade path

- Upgrade directly from 0.7.1 by pulling the new image. This release **runs
  no database migration**; the schema stays at 19 and no configuration change
  is required. Because nothing touches the database, rolling back is a matter
  of repointing at the previous image.

### Breaking changes

- None. There is no application, database, configuration, or operational
  break in this release.

## [0.7.1] - 2026-08-07

### Fixed

- **Signing out now signs you out.** On an installation using OIDC without a
  local administrator, the sign-out button appeared to do nothing. It really
  did clear the application's session, but the page it then sent the browser
  to redirected straight back to the identity provider, which still held its
  own sign-in and returned the browser with a fresh session before anything
  was visible. Sign-out now ends on the sign-in page, as it reads.
- The sign-in page offers the OIDC button on an installation that has OIDC
  configured but no local administrator. That combination previously rendered
  neither a password form nor an OIDC button, only the message that no
  administrator had been set up. It went unnoticed because that installation
  never reached the page before this release.
- `scripts/upgrade_check.sh` can now verify a release that runs a database
  migration. Its final comparison required the whole database manifest to be
  unchanged across the upgrade, and the manifest begins with the schema
  version, so any release running a migration failed the check by definition.
  The comparison now excludes the schema version, which the same step already
  asserts separately against the candidate's migration count. A second fix
  stops the `--keep` teardown message from crashing on an unset variable.

### Changed

- **The sign-in page is always shown.** An installation with OIDC configured
  and no local administrator used to be sent straight to the identity
  provider when it needed to sign in. It now sees the sign-in page with a
  "Sign in with OIDC" button on it. This is one extra click per sign-in and
  it is what makes signing out work, since a page that redirects on sight
  cannot show anyone that they are signed out. Installations that already
  showed a sign-in page are unaffected, no configuration changes, and every
  sign-in that worked before still works.
- `docs/releasing.md` now requires running `pip-audit` against the exact tree
  a release is about to tag. The dependency scan runs inside the release
  workflow, so a vulnerability found there burns an immutable tag that has
  already been pushed.

### Security

- Signing out ends this application's session. It does **not** end the
  identity provider's session, because the application performs no
  provider-side sign-out. After signing out, signing back in through OIDC may
  not prompt for credentials at all, since the provider still considers the
  browser signed in. To end both, sign out of the identity provider as well.
  The README's "Password recovery and session revocation" section now says
  so. This is unchanged behaviour that was previously undocumented, not a new
  limitation.

### Supported upgrade path

- Upgrade directly from 0.7.0. This release **runs no database migration**;
  the schema stays at 19 and no `.env` change is required. Pull the new image
  and recreate the app. Rolling back to 0.7.0 is a plain image change with no
  database work, since nothing about the stored data differs between the two.

### Breaking changes

- None. There is no application, database, configuration, or operational
  break. The sign-in page appearing where an automatic redirect used to
  happen is a visible change in behaviour, described under Changed, but it
  breaks no configuration or contract and every existing way of signing in
  still works.

## [0.7.0] - 2026-08-06

### Added

- Portable data export and import, so an installation's records can move to
  another instance or leave the application in a readable form. This is
  separate from the existing tax-report CSV/XLSX export, which produces
  formatted reports rather than a re-importable copy. A new "Data export /
  import" section on the Settings page drives both sides.
- Export downloads the whole ledger as a single versioned JSON file:
  vehicles, places, auto-tag rules, mileage rates, trips, expenses, odometer
  readings, and the application settings row. Rows reference each other
  through file-local ids rather than database ids, and expense amounts travel
  as decimal strings so a currency value cannot drift by a cent in a round
  trip.
- Import reads that file back, allocating fresh database ids and rewriting
  every reference through them, so a target instance whose id sequences sit
  at different values is safe. The whole import runs in one transaction: it
  either applies completely or leaves the database untouched. A "Dry run"
  option validates a file and reports exactly what it would do without
  writing anything.
- Three limits are deliberate in this first version and are reported rather
  than worked around. The file does not carry trip route geometry or raw
  location points, so an imported trip keeps its ledger fields, its start and
  end places, and the distance a report counts, but not its mapped path.
  Import requires a clean target: an instance that has been migrated but has
  no trips, expenses, odometer readings, or places yet, and still has only
  the vehicle and auto-tag rules a fresh install seeds. It refuses anything
  else and names what it found rather than merging. Import also requires the
  file's schema version to match the target's exactly.

### Changed

- `.env.example` now documents `INGEST_USERNAME` and
  `RAW_MESSAGE_RETENTION_DAYS`, and no longer lists
  `FULL_REPROCESS_WARN_POINTS`, which only selected the severity of a log
  line. No application default changed, and an existing `.env` needs no edit.

### Security

- `cryptography` moves from 49.0.0 to 50.0.0 in `requirements.lock`, picking
  up the fix for PYSEC-2026-3552. The flaw is a Bleichenbacher oracle in that
  library's PKCS#7 decryption helpers, reachable only by an application that
  decrypts attacker-supplied S/MIME `EnvelopedData` and reflects the outcome.
  Odograph never calls those helpers: `cryptography` is present only as
  Authlib's dependency for verifying OIDC tokens, so no installation was
  exposed. The upgrade keeps the release's blocking dependency scan clean
  without recording an acceptance.

### Supported upgrade path

- Upgrade directly from 0.6.1. Unlike 0.6.1, this release **runs a database
  migration** (schema 18 to 19) the first time the new app starts. Take a
  backup with `scripts/backup_database.sh` and verify it before pulling the
  new image, following the procedure in `docs/upgrading.md`. No `.env` change
  is required.

### Breaking changes

- None. There is no application, configuration, or operational break. The
  migration only adds one column to `trips` with a default, so it needs no
  operator action and rewrites no existing data. Migrations are forward-only:
  rolling back to 0.6.1 means restoring the pre-upgrade backup, not reversing
  the migration.

## [0.6.1] - 2026-08-03

### Changed

- The optional `osrm` service now checks `OSRM_DATASET` when it starts,
  rather than Compose requiring the variable to render the file. Starting
  `--profile osrm` before provisioning a dataset still gets an explanatory
  message: the container exits immediately instead of serving an empty
  `/data`. It just no longer affects anyone who leaves the profile off.

### Fixed

- A clean 0.6.0 installation could not start on either supported container
  runtime. The `osrm` service required `OSRM_DATASET`, which `.env.example`
  ships commented out by design, and Compose interpolates every service in
  the file before it applies profile filtering. Every Compose subcommand,
  `pull` and `up -d` and `ps` alike, failed with `required variable
  OSRM_DATASET is missing a value: set in .env`, even though the `osrm`
  profile was never enabled. The baseline `db` and `app` services now start
  from a freshly generated `.env` with no extra configuration, and the
  backup, restore, and provisioning scripts work again.

### Supported upgrade path

- Upgrade directly from 0.6.0. Pull the new image and recreate the app; no
  migration runs and no `.env` change is required.
- An operator who worked around the defect by setting `OSRM_DATASET` to a
  dummy value in `.env` should remove that line unless a real provisioned
  dataset backs it, so the `osrm` service's own check stays meaningful.

### Breaking changes

- None. Nothing in the application, database schema, configuration, or
  operational procedures breaks relative to 0.6.0.

## [0.6.0] - 2026-07-31

### Added

- Authenticated runtime diagnostics on the settings page and as
  `python -m app.diagnose`: versions, git revision, schema version, detector
  version, database and pool health, migration status, worker state,
  configuration presence, and on-demand OSRM/geocoder/ntfy/SMTP checks.
- `GEOCODE_PROVIDER` selects the reverse-geocoding/address-search provider:
  `geoapify` (hosted, needs `GEOCODE_API_KEY`) or `nominatim` (self-hosted
  only, needs `GEOCODE_NOMINATIM_URL`, which ships with no default). Left
  unset with `GEOCODE_API_KEY` set, it resolves to `geoapify`.
- `GEOCODE_OMIT_COUNTRY`: the trailing country suffix stripped from a
  geocoded address, now configurable and provider-agnostic. Defaults to
  `United States of America`, reproducing prior behavior exactly; set empty
  to disable stripping.
- `scripts/provision_osrm.sh` and `docs/osrm.md`: provisions a self-hosted
  OSRM dataset from an operator-chosen Geofabrik extract, replacing the need
  to inherit the maintainer's own Washington-state example region.
- `MAP_TILE_URL` and `MAP_TILE_ATTRIBUTION`.
- `HSTS_MAX_AGE`, unset by default.
- Multi-architecture `linux/amd64` and `linux/arm64` container release
  builds, with per-architecture SBOMs and cosign keyless signatures.
- PostGIS-backed continuous integration plus blocking dependency and
  container vulnerability scans for release builds.
- Artifact-based backup, upgrade, and rollback rehearsal using an exact
  candidate image tag or digest.
- `docs/security.md`.

### Changed

- Renamed the project from Mileage Tracker to Odograph: display name, page
  titles, notification headers, container identity, and documentation.
- `.env.example` now ships `OSRM_DATASET` commented out with no default
  region, so a fresh `--profile osrm` start without provisioning fails with
  the existing clear `:?` error instead of crash-looping against an empty
  dataset.
- The canonical Compose installation pulls a pinned release image.
  Contributors who build from source use `compose.build.override.yml`
  explicitly.
- The container runs as UID/GID 10001. Compose drops all capabilities and
  sets `no-new-privileges`, a read-only root filesystem, and a `/tmp` tmpfs.

### Fixed

### Security

- Security response headers and a nonce-based CSP on HTML responses.
- `/auth/callback` is rate-limited, checked before the token exchange.
- Startup warning when `FORWARDED_ALLOW_IPS` is `*` or empty outside dev.
- Failed geocoder and OSRM requests no longer log the request URL, which
  carried `GEOCODE_API_KEY` and trip coordinates.

### Supported upgrade path

- This is the first public release of Odograph. There is no prior public
  release to upgrade from; clean installation is the only supported path.
- Prior-release artifact upgrade gate: not applicable. No prior public
  release exists.

### Breaking changes

Nothing breaks relative to a prior public release, because there is none.
The constraints below are listed because a deployment that departs from the
shipped Compose file can trip over them on a first install.

- The container runs as UID/GID 10001 instead of root. A bind-mounted host
  path must be readable, and writable if written to, by UID/GID 10001.
- Compose defaults add a read-only root filesystem and drop all
  capabilities. A deployment that does not use the shipped compose file gets
  neither, and one that writes outside `/tmp` will fail.
- HTML responses carry a CSP with `script-src 'self' 'nonce-…'`. A
  customised template with an inline script or `on*` handler will not
  execute it.
- `img-src` is derived from `MAP_TILE_URL`; a tile host set anywhere other
  than that variable will be blocked.
- The canonical Compose file does not build the application image locally.
  Source builds must include the contributor override documented in the
  README.
- No application-data or database-schema breaking changes are included.
