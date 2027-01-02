# Upgrading

There are two ways to stay current: track the `v1` image and pull, or pin an
exact release and change the pin. Both start with a backup. Each release's
notes are on the
[GitHub Releases page](https://github.com/MeandrousShark/odograph/releases)
and in [CHANGELOG.md](../CHANGELOG.md); anything a release changes on its
own is listed at the top of its notes.

With Podman, use `podman-compose` for `docker compose` throughout, and first run
`export CONTAINER_RUNTIME=podman COMPOSE_CMD=podman-compose`, so that
every script checks and uses the images in Podman even where Docker is installed
too.

## Before any upgrade

Take a backup and check it, and keep a current copy of `.env`
([Protecting `.env`](backups.md#protecting-env)):

```sh
scripts/backup_database.sh --output backups/pre-upgrade.dump &&
  scripts/restore_database.sh --verify-only backups/pre-upgrade.dump
```

A [minimal Compose installation](install-compose.md) runs its downloaded
`./backup_database.sh` and `./restore_database.sh` instead, here and below.

Record the image the running app container uses, before anything is pulled. A
rollback goes back to this release:

```sh
(
    set -e
    mkdir -p backups
    rm -f backups/pre-upgrade.image
    app="$(docker compose ps -q app)"
    case "$app" in "" | *[!0-9a-f]*) echo "error: need exactly one running app container" >&2; exit 1 ;; esac
    image="$(docker inspect --format '{{.Image}}' "$app")"
    record="$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}{{range .RootFS.Layers}} {{.}}{{end}} {{json .Config}}' "$image")"
    printf '%s\n' "$record" | grep -Eq '^v[0-9][^ ]*( sha256:[0-9a-f]{64})+ [{].*[}]$'
    printf '%s\n' "$record" > backups/pre-upgrade.image
    cut -d' ' -f1 backups/pre-upgrade.image
)
```

It must print the version; if not, nothing was recorded. The record also holds
the image's layer digests and configuration, which stay the same however the
image was pulled, unlike its ID and repository digest.

With Podman, use `podman inspect` and `podman image inspect`, and replace the
`app=` line with these. `podman-compose ps` lists every container of the
project, and only the name tells the service's own from a `podman-compose run`.
This assumes default container names, without a `container_name` in an override:

```sh
ids="$(podman-compose ps -q)"
found="$(podman inspect --format '{{$p := index .Config.Labels "com.docker.compose.project"}}{{if and .State.Running (eq .Name (printf "%s_app_1" $p) (printf "%s-app-1" $p))}}{{.Id}}{{end}}' $(printf '%s\n' "$ids"))"
app="$(printf '%s\n' "$found" | sed '/^$/d')"
```

Keep the archive until the new release has run for a while. It is the only
way back (see [Rollback](#rollback)). To try a release against a copy of
your data first, `scripts/rehearse_upgrade.sh` restores the archive into a
disposable, network-isolated project and reports what the upgrade changed.

## Track `v1`

Most installs can follow `v1`, which always points at the newest stable 1.x
release. Add a `compose.override.yaml` next to `compose.yaml` once:

```yaml
services:
  app:
    image: ghcr.io/meandrousshark/odograph:v1
    pull_policy: missing
```

To upgrade, back up and record the running image as
[above](#before-any-upgrade), then pull and recreate the app:

```sh
docker pull ghcr.io/meandrousshark/odograph:v1 &&
  docker compose up -d --force-recreate --no-deps app
```

`pull_policy: missing` keeps a plain `up` from upgrading, which is also why
the pull is a direct `docker pull` (`docker compose pull` would skip an image
that is already present). With Podman, use `podman pull` and
`podman-compose`.
`--force-recreate` matters there: podman-compose otherwise restarts the old
container, because the image name has not changed. podman-compose 1.3.0
ignores `--no-deps` with it and recreates the `db` container too; its volume
and data are kept.

With [cosign](https://docs.sigstore.dev/cosign/system_config/installation/)
installed, run `scripts/verify_image.sh --track v1` in place of the
`docker pull`. It checks that `v1` is
signed by this project's release workflow at a stable 1.x tag before
anything is pulled, pulls that one digest, and only then moves your local
`v1` to it. If any check fails, it pulls nothing and leaves `v1` as it was.
A [minimal installation](install-compose.md#upgrading) downloads the script
from a release. Without cosign, the `docker pull` is not signature-checked.

Every 1.x release keeps these promises, and a release that cannot is a 2.0:

- Pulling a newer `v1` image into a working 1.x install, with its existing
  `compose.yaml` and `.env`, keeps it working with no manual step.
- Anything the release does on its own, such as reprocessing trips or
  changing a default, is listed at the top of its release notes.
- The database image never changes by pulling the app. It stays pinned in
  your `compose.yaml` until you take a newer one and follow
  [Database image changes](#database-image-changes).

When a release's notes say its database image was rebuilt or changed, check
out that release (or, on a minimal install, download its `compose.yaml`) and
follow [Database image changes](#database-image-changes).
Until you do, the database keeps its old image and pulling `v1` keeps
working.

`v1` never points at a prerelease or a 2.x release, and there is no `latest`
tag. A `vX.Y` alias follows the newest patch of one minor release.

## Pin an exact release

The canonical checkout pins an exact release tag, and Compose never pulls
the app image itself (`pull_policy: never`). `scripts/verify_image.sh` pulls
the tag and checks its signature with
[cosign](https://docs.sigstore.dev/cosign/system_config/installation/).

1. Read the notes of every release between yours and the target. Any 1.x
   release upgrades directly to any later 1.x release. For 2.0, see
   [Upgrading to 2.0](#upgrading-to-20) first.
2. Back up and record the running image as [above](#before-any-upgrade).
3. Check out the target release:

   ```sh
   git fetch --tags &&
     git checkout vX.Y.Z
   ```

4. **If the database image is unchanged, verify the app image, start it and
   check health.** If the target's `compose.yaml` changes `db.image`, stop
   and follow [Database image changes](#database-image-changes) instead.

   ```sh
   scripts/verify_image.sh &&
     docker compose up -d &&
     until curl -fsS http://127.0.0.1:8077/healthz; do sleep 5; done
   ```

   The app is not started if `verify_image.sh` fails. Startup applies migrations
   before `/healthz` answers; follow `docker compose logs -f app` for a long
   one. Then sign in and check a recent trip.

`verify_image.sh` refuses an app `pull_policy` other than `never` or
`missing`, since starting the app could then replace the image it checked. It
also refuses another default Compose file beside `compose.yaml`, such as
`docker-compose.yml` or `podman-compose.yaml`, which podman-compose would
merge: remove it, or export `COMPOSE_FILE` with the files you mean to run. A
hand-edited `compose.yaml` is refused when the script cannot tell for certain
what it runs, such as one with a second `app` service.

If you set `COMPOSE_CMD`, it must be the same command you start the app with. A
minimal installation
upgrades by downloading the new release's `compose.yaml` asset instead, as
[its guide](install-compose.md#upgrading) describes, with no
`verify_image.sh`.

## Upgrading to 2.0

2.0 upgrades an install that runs 1.9.1 or any later 1.x release. From
anything older, first upgrade to the newest 1.x release, start it once and
check that it is healthy, then take a new backup and upgrade that to 2.0.

Then follow [Pin an exact release](#pin-an-exact-release) for the 2.0
release. An install that follows `v1` stops following it first, since `v1`
never points at 2.x: after the backup, remove the `image:` and `pull_policy:`
lines for `app` from `compose.override.yaml`. From then on it is a pinned
install, also where [Database image changes](#database-image-changes) asks
which kind you have, so leave out `--track v1`.

The same limit applies to what you bring to a 2.0 install:

- **Database backups** must come from 1.9.1 or later. The restore script
  refuses an older one before it changes anything. Restore it with the
  newest 1.x release, start that once, and back up again.
- **Portable JSON exports** must come from 1.9.1 or later. See
  [Taking data out](usage.md#taking-data-out) for converting an older one.

An upgrade in place keeps you signed in. Restoring a backup signs out every
browser and app, as [always](backups.md#restoring). That includes an upgrade
that [restores into a fresh database](#upgrading-the-postgis-database-image).

To see whether an upgrade would change any of your trips, run
`scripts/rehearse_upgrade.sh` on a backup first. It compares every trip and
its linked expenses before and after, and reports how many differ in each
field. Pass `--keep` to keep the details. It leaves the whole rehearsal behind,
with a running copy of your database and raw logs, so remove it when you are
done.

The rehearsal does not compare yearly report totals.
`scripts/trip_record.py --help` explains how to capture those yourself, for
every enabled account and each year with a trip, and how to compare trips on
an install the rehearsal cannot run on.

## What happens on its own

- **Migrations** run at startup in one transaction, together with the
  database roles' rights. A failure in either rolls back completely, so the
  database is unchanged: read the error, fix the cause, and start again or go
  back to the previous image. A migration that
  commits is permanent; there are no down migrations.
- **Databases a release does not support are refused** before anything
  changes. Since 1.0, an image refuses to start against a database a newer
  release has migrated. 2.0 also refuses one older than 1.9.1, one with a
  migration it does not know, one whose record of migrations is damaged, and
  one that holds data but no such record. A database that was set up before but
  lost its `odograph_service` schema, which holds the restricted roles'
  passwords, is refused too. The message names what was found and what to do.
- **Detector version changes**, below.

## Detector version changes

When a release changes `DETECTOR_VERSION`, the detector reprocesses every
enabled, unrevoked device's history after the upgrade. Trips that still
match keep their tags; a trip that is no longer detected is deleted and its
expenses are detached, and only the pre-upgrade backup brings it back. With
`DETECTOR_TURN_MAX_POINTS` set, a device over the limit is deferred and
logged; run `python -m app.reprocess_detector --account ACCOUNT_ID` in the
app container for each one
([Large detector windows](configuration.md#large-detector-windows)).

## Database image changes

A release that changes `db.image` says which kind of change it is. Both
kinds need the backup and restore scripts, and neither happens by pulling
the app. On a minimal install, each `git checkout vX.Y.Z` below means
keeping the current file as `compose.yaml.previous`, downloading the target
release's `compose.yaml` asset and backup and restore scripts in their place;
going back means restoring `compose.yaml.previous`.

Both blocks below verify the app image with `scripts/verify_image.sh`, which is
right for a checkout that pins its release. Any other install replaces that
line:

| Installation | Verify with |
| --- | --- |
| Checkout that follows `v1` | `scripts/verify_image.sh --track v1` |
| Minimal, following `v1` | `./verify_image.sh --track v1` |
| Minimal, pinned | nothing, remove the line: its `compose.yaml` pins a digest |

`--track v1` also moves the app to the newest 1.x release. Without cosign, an
install that follows `v1` runs
`docker pull ghcr.io/meandrousshark/odograph:v1` instead (`podman pull` with
Podman), unchecked.

### Database image security rebuilds

The same PostgreSQL and PostGIS versions with refreshed packages, so the new
image runs on the existing volume. Record the running app image as
[above](#before-any-upgrade), then run this in `sh` or `bash`. It stops at the
first command that fails, including a failed verification:

```sh
(
    set -e
    docker compose stop app
    scripts/backup_database.sh --output backups/pre-upgrade.dump
    scripts/restore_database.sh --verify-only backups/pre-upgrade.dump
    docker compose exec -T db psql -U mileage -d mileage -Atc 'SELECT version(), postgis_full_version()' > versions-before.txt
    test -s versions-before.txt
    docker compose stop db
    git fetch --tags
    git checkout vX.Y.Z
    scripts/verify_image.sh
    docker compose pull db
    docker compose up -d db
    until docker compose exec -T db pg_isready -U mileage -d mileage; do sleep 2; done
    db_image="$(sed -n '/^  db:/,/^  [^ ]/s/^    image: *//p' compose.yaml)"
    test -n "$db_image"
    db="$(docker compose ps -q db)"
    case "$db" in "" | *[!0-9a-f]*) echo "error: need exactly one running db container" >&2; exit 1 ;; esac
    running="$(docker inspect --format '{{.Image}}' "$db")"
    pinned="$(docker image inspect --format '{{.Id}}' "$db_image")"
    test -n "$running"
    test "$running" = "$pinned"
    echo "db runs $db_image"
    docker compose exec -T db psql -U mileage -d mileage -Atc 'SELECT version(), postgis_full_version()' > versions-after.txt
    diff versions-before.txt versions-after.txt
    echo "versions match"
)
```

It must print `db runs`, since the version check alone cannot tell a swap from
the old image still running, and end with `versions match`. If it stops
earlier, do not start the app: stop the database, check out the previous
release and start its database again on the same volume. When both appear,
start the app with `docker compose up -d`.

With Podman, use `podman-compose`, `podman inspect` and
`podman image inspect`, and replace the `db=` line with those from
[Before any upgrade](#before-any-upgrade), with `db` for each `app`.

### Upgrading the PostGIS database image

A version change needs a fresh database: back up, start the target release
in a new Compose project and restore into it. The old project and volume
stay untouched until the new one passes its checks. Never run
`docker compose down -v`, reuse the old volume or attempt a downgrade.
Record the running app image as [above](#before-any-upgrade) first, since
step 1 stops the app.

1. Stop writes and back up under the old project:

   ```sh
   docker compose stop app &&
     scripts/backup_database.sh --output backups/pre-upgrade.dump &&
     scripts/restore_database.sh --verify-only backups/pre-upgrade.dump &&
     docker compose stop db &&
     cp .env .env.pre-upgrade
   ```

2. Check out the target and give it a new project name: set
   `COMPOSE_PROJECT_NAME` in `.env` to a new unused value (replace the line,
   or add one if there is none), changing nothing else. Without a new name,
   the new database image would start on the old volume.

   ```sh
   git fetch --tags &&
     git checkout vX.Y.Z &&
     unset COMPOSE_PROJECT_NAME &&
     docker compose config >/dev/null &&
     scripts/verify_image.sh && echo "ready to restore"
   ```

   Go on only when it prints `ready to restore`.

3. Start the new database, restore, then start the app:

   ```sh
   docker compose up -d db &&
     scripts/restore_database.sh backups/pre-upgrade.dump &&
     docker compose up -d app &&
     until curl -fsS http://127.0.0.1:8077/healthz; do sleep 5; done
   ```

If OSRM is enabled, provision the new project's `osrmdata` volume before
enabling its profile.

To go back, an install that pins its release stops the new project, restores
`.env` from `.env.pre-upgrade`, checks out the previous release, verifies it
with the same line as in step 2 and starts the old project, which still holds
the pre-upgrade data. An install that follows `v1` must not start the old
project: its override would run the newest app there and migrate the old
volume. It follows [Rollback](#rollback) instead, which removes those override
lines and verifies the previous release before anything starts.

## Rename or move the directory

Compose names the database volume after the project. If `.env` has no
`COMPOSE_PROJECT_NAME`, as in a checkout installed before 1.10, that is the
directory name, and a renamed directory starts with a new, empty database.
Before renaming, find the project in use:

```sh
docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$(docker compose ps -aq db)"
```

With Podman, `podman volume ls` shows it: for `odograph_dbdata` it is
`odograph`. Add it to `.env` as `COMPOSE_PROJECT_NAME=NAME`, run `docker compose down`
(without `-v`), rename or move the directory, then run `docker compose up -d`
from it.

If you already renamed it, the data is still in the old volume. Run
`docker compose down` (without `-v`) to stop the new project, then set the old
name in `.env` and start again.

## Rollback

Migrations are forward-only, so going back means restoring the pre-upgrade
backup with the previous release into a fresh Compose project. Everything
written after that backup is lost. Running an older image against a migrated
database is not supported, and 1.0 and later refuse to start that way.

`PREVIOUS` below is the version at the start of `backups/pre-upgrade.image`, and `NEWEST` is
the newest 1.x release. `backups/pre-upgrade.dump` is the backup from before
the upgrade, which the minimal guide names `backups/pre-vX.Y.Z.dump`. A
rollback pins `PREVIOUS`, also on an install that follows `v1`: `v1` already
points at a newer release, so `--track v1` cannot go back.

With Podman, use the Podman forms from
[Before any upgrade](#before-any-upgrade) in step 6.

1. Take the verify and restore scripts from the newest release, since your own
   copies, and those of the previous release, may lack later fixes:

   ```sh
   mkdir -p backups/rollback &&
     curl -fsSL -o backups/rollback/verify_image.sh https://github.com/MeandrousShark/odograph/releases/download/NEWEST/verify_image.sh &&
     curl -fsSL -o backups/rollback/restore_database.sh https://raw.githubusercontent.com/MeandrousShark/odograph/NEWEST/scripts/restore_database.sh &&
     chmod 700 backups/rollback/*.sh
   ```

2. Stop the old project with `docker compose stop` and give the install a new
   project name, as in steps 1 and 2 of
   [Disaster recovery](backups.md#disaster-recovery).
3. If a `compose.override.yaml` follows `v1`, remove its `image` and
   `pull_policy` lines, or move the file away if it holds nothing else.
4. Put the previous release back and verify its image. With a checkout:

   ```sh
   git fetch --tags &&
     git checkout PREVIOUS &&
     backups/rollback/verify_image.sh && echo "ready to restore"
   ```

   A minimal installation downloads that release's `compose.yaml` instead. It
   verifies here too, even if it has not used `verify_image.sh` before:

   ```sh
   curl -fsSL -o compose.yaml https://github.com/MeandrousShark/odograph/releases/download/PREVIOUS/compose.yaml &&
     backups/rollback/verify_image.sh --version PREVIOUS && echo "ready to restore"
   ```

   Go on only when it prints `ready to restore`. This needs
   [cosign](https://docs.sigstore.dev/cosign/system_config/installation/).
5. Restore, then start the app:

   ```sh
   docker compose up -d db &&
     backups/rollback/restore_database.sh backups/pre-upgrade.dump &&
     docker compose up -d app
   ```

6. Check that the container runs the image you recorded:

   ```sh
   (
       set -e
       grep -Eq '^v[0-9][^ ]*( sha256:[0-9a-f]{64})+ [{].*[}]$' backups/pre-upgrade.image
       app="$(docker compose ps -q app)"
       case "$app" in "" | *[!0-9a-f]*) echo "error: need exactly one running app container" >&2; exit 1 ;; esac
       image="$(docker inspect --format '{{.Image}}' "$app")"
       docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}{{range .RootFS.Layers}} {{.}}{{end}} {{json .Config}}' "$image" > backups/rollback/running.image
       diff backups/pre-upgrade.image backups/rollback/running.image
       echo "same image"
   )
   ```

   If it does not print `same image`, stop the app.

To follow `v1` again later, put the override back and upgrade as usual.

## Support policy

The latest 1.x release is supported, best effort, by one maintainer (see
[SECURITY.md](../SECURITY.md)). Fixes ship as new releases, not backports.
Each 1.x release is drilled from v1.0.0 and from the previous release, and
from v1.0.0's own `compose.yaml` and `.env` with only the app image changed.
2.0 is drilled from v1.9.1 and from each later 1.x release.
After 2.0 ships, 1.x gets critical security fixes for 6 months.

Upgrading from 0.x, or from an install older than the account ownership
migration (schema 26), follows the
[v1.4.1 upgrade guide](https://github.com/MeandrousShark/odograph/blob/v1.4.1/docs/upgrading.md#upgrading-to-10).
