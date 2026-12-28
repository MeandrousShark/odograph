#!/usr/bin/env python3
"""Gate a release tag on where its commit is and on its release preflight run."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import urllib.parse
from pathlib import Path
from typing import Callable, Iterable, Mapping

from check_release_preflight import (
    PreflightError,
    _github_resource,
    _registry_manifest_status,
)


PREFLIGHT_WORKFLOW = "release-preflight.yml"
# Only these events validate the commit itself; a pull request run reports the
# head commit but tests the merge ref.
SOURCE_EVENTS = frozenset({"push", "workflow_dispatch"})
# A maintenance branch such as release/1.x; release/v1.7.0 prepares a release
# and is not one.
MAINTENANCE_BRANCH_RE = re.compile(r"^release/[0-9]")
REMOTE = "origin"
DRILL_PREFIX = "source-upgrade-drill / "
DRILL_BASES_JOB = "source-upgrade-drill / bases"
# upgrade-drill.yml runs one job for each base in this file, and one that
# changes only the app image on the oldest 1.x install.
DRILL_BASES_FILE = "scripts/upgrade_drill_bases.json"
DRILL_IMAGE_ONLY_JOB = "source-upgrade-drill / Drill from v1.0.0 (image only)"
STABLE_TAG_RE = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")
BASE_TAG_RE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?")
NATIVE_PREFIX = "native-images ("
NATIVE_PLATFORMS = ("linux/amd64", "linux/arm64")
MAX_PAGES = 20


class GateError(PreflightError):
    pass


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args], cwd=root, check=False, capture_output=True, text=True
        )
    except OSError as exc:
        raise GateError(f"could not run git: {exc}") from exc


def release_branches(root: Path) -> list[str]:
    """Remote branches a release commit may come from: main and maintenance."""
    result = _git(
        root, "for-each-ref", "--format=%(refname:strip=3)", f"refs/remotes/{REMOTE}/"
    )
    if result.returncode != 0:
        raise GateError(f"could not list remote branches: {result.stderr.strip()}")
    names = result.stdout.split()
    if "main" not in names:
        raise GateError(f"{REMOTE}/main was not fetched")
    return ["main"] + sorted(name for name in names if MAINTENANCE_BRANCH_RE.match(name))


def containing_branch(root: Path, commit: str) -> str:
    branches = release_branches(root)
    for branch in branches:
        result = _git(
            root, "merge-base", "--is-ancestor", commit, f"refs/remotes/{REMOTE}/{branch}"
        )
        if result.returncode == 0:
            return branch
        if result.returncode != 1:
            raise GateError(
                f"could not compare {commit} with {REMOTE}/{branch}: "
                f"{result.stderr.strip()}"
            )
    raise GateError(
        f"{commit} is not on {REMOTE}/main or a maintenance branch "
        f"(checked: {', '.join(branches)})"
    )


def parse_drill_bases(text: str) -> list[str]:
    try:
        bases = json.loads(text)
    except ValueError as exc:
        raise GateError(f"{DRILL_BASES_FILE} is not valid JSON: {exc}") from exc
    if (
        not isinstance(bases, list)
        or not bases
        or not all(isinstance(base, str) and BASE_TAG_RE.fullmatch(base) for base in bases)
        or len(set(bases)) != len(bases)
    ):
        raise GateError(f"{DRILL_BASES_FILE} is not a nonempty list of distinct release tags")
    return bases


def drill_bases(root: Path, commit: str) -> list[str]:
    """The upgrade drill's base releases, as the commit itself lists them."""
    result = _git(root, "show", f"{commit}:{DRILL_BASES_FILE}")
    if result.returncode != 0:
        raise GateError(
            f"could not read {DRILL_BASES_FILE} at {commit}: {result.stderr.strip()}"
        )
    return parse_drill_bases(result.stdout)


def run_failures(
    run: Mapping, jobs: Iterable[Mapping], commit: str, bases: Iterable[str]
) -> list[str]:
    """Why a preflight run does not prove the commit; empty when it does."""
    problems = []
    if not str(run.get("path", "")).endswith(f".github/workflows/{PREFLIGHT_WORKFLOW}"):
        problems.append(f"workflow is {run.get('path')!r}")
    if run.get("event") not in SOURCE_EVENTS:
        problems.append(f"event is {run.get('event')!r}, not push or workflow_dispatch")
    if run.get("head_sha") != commit:
        problems.append(f"head_sha is {run.get('head_sha')!r}")
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        problems.append(
            f"run is {run.get('status')!r} with conclusion {run.get('conclusion')!r}"
        )

    jobs = list(jobs)

    def failed(selected: list[Mapping]) -> list[str]:
        return [
            f"{job.get('name')}={job.get('conclusion')}"
            for job in selected
            if job.get("status") != "completed" or job.get("conclusion") != "success"
        ]

    for name in ("prepare", "quality"):
        named = [job for job in jobs if job.get("name") == name]
        if len(named) != 1:
            problems.append(f"expected one {name!r} job, found {len(named)}")
        problems.extend(failed(named))

    native = [job for job in jobs if str(job.get("name", "")).startswith(NATIVE_PREFIX)]
    if len(native) != 2:
        problems.append(f"expected two native-images jobs, found {len(native)}")
    for platform in NATIVE_PLATFORMS:
        if not any(platform in str(job.get("name")) for job in native):
            problems.append(f"no native-images job for {platform}")
    problems.extend(failed(native))

    drill = [job for job in jobs if str(job.get("name", "")).startswith(DRILL_PREFIX)]
    if not any(job.get("name") == DRILL_BASES_JOB for job in drill):
        problems.append(f"no {DRILL_BASES_JOB!r} job")
    if not any(job.get("name") != DRILL_BASES_JOB for job in drill):
        problems.append("no source upgrade drill ran from a base release")
    for name in [f"{DRILL_PREFIX}Drill from {base}" for base in bases] + [DRILL_IMAGE_ONLY_JOB]:
        found = sum(job.get("name") == name for job in drill)
        if found != 1:
            problems.append(f"expected one {name!r} job, found {found}")
    problems.extend(failed(drill))
    return problems


def choose_preflight_run(
    runs: Iterable[Mapping],
    jobs_for_run: Callable[[int], list[Mapping]],
    commit: str,
    bases: Iterable[str],
) -> int:
    """Return the id of a run that proves the commit, or explain why none does."""
    bases = list(bases)
    reasons = []
    for run in runs:
        if run.get("head_sha") != commit or run.get("event") not in SOURCE_EVENTS:
            continue
        run_id = run["id"]
        problems = run_failures(run, jobs_for_run(run_id), commit, bases)
        if not problems:
            return run_id
        reasons.append(f"run {run_id}: " + "; ".join(problems))
    if not reasons:
        raise GateError(
            f"no push or dispatched {PREFLIGHT_WORKFLOW} run exists for {commit}"
        )
    raise GateError(
        f"no {PREFLIGHT_WORKFLOW} run proves {commit}:\n  " + "\n  ".join(reasons)
    )


def _paged(
    repository: str, path: str, key: str, token: str, require_complete: bool
) -> list[Mapping]:
    """Collect every page; with require_complete, a short listing is an error."""
    items: list[Mapping] = []
    separator = "&" if "?" in path else "?"
    for page in range(1, MAX_PAGES + 1):
        status, body = _github_resource(
            repository, f"{path}{separator}per_page=100&page={page}", token
        )
        if status != 200:
            raise GateError(f"GitHub returned HTTP {status} for {path}")
        try:
            payload = json.loads(body)
            batch = payload[key]
            total = int(payload["total_count"])
            if not isinstance(batch, list):
                raise TypeError(f"{key} is not a list")
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise GateError(f"GitHub returned an invalid response for {path}") from exc
        items.extend(batch)
        if len(items) >= total:
            return items
        if not batch:
            # A truncated job list could hide a failed job. Fewer runs can only
            # fail the gate, so a short run listing is accepted.
            if require_complete:
                raise GateError(
                    f"{path} returned {len(items)} of {total} items; refusing to guess"
                )
            return items
    raise GateError(f"{path} has more than {MAX_PAGES} pages; refusing to guess")


def check_preflight(repository: str, commit: str, token: str, bases: Iterable[str]) -> int:
    if not token:
        raise GateError("GITHUB_TOKEN is required to read preflight runs")
    query = urllib.parse.urlencode({"head_sha": commit, "exclude_pull_requests": "true"})
    runs = _paged(
        repository,
        f"actions/workflows/{PREFLIGHT_WORKFLOW}/runs?{query}",
        "workflow_runs",
        token,
        require_complete=False,
    )
    return choose_preflight_run(
        runs,
        lambda run_id: _paged(
            repository, f"actions/runs/{run_id}/jobs", "jobs", token, require_complete=True
        ),
        commit,
        bases,
    )


def check_absent(
    repository: str, version: str, token: str, github_release: bool, image: bool
) -> None:
    """Only an explicit not-found counts as absent; any other answer fails."""
    if github_release:
        if not token:
            raise GateError("GITHUB_TOKEN is required to check the GitHub release")
        quoted = urllib.parse.quote(version, safe="")
        status, _body = _github_resource(repository, f"releases/tags/{quoted}", token)
        if status != 404:
            raise GateError(
                f"a GitHub release already exists for {version}; release tags are immutable"
            )
    if image:
        if _registry_manifest_status(repository, version) != 404:
            raise GateError(
                f"an image already exists for {version}; release tags are immutable"
            )


def published_releases(repository: str, token: str) -> list[Mapping]:
    if not token:
        raise GateError("GITHUB_TOKEN is required to list the GitHub releases")
    releases: list[Mapping] = []
    for page in range(1, MAX_PAGES + 1):
        path = f"releases?per_page=100&page={page}"
        status, body = _github_resource(repository, path, token)
        if status != 200:
            raise GateError(f"GitHub returned HTTP {status} for {path}")
        try:
            batch = json.loads(body)
        except ValueError as exc:
            raise GateError(f"GitHub returned an invalid response for {path}") from exc
        if not isinstance(batch, list) or not all(isinstance(item, dict) for item in batch):
            raise GateError(f"GitHub returned an invalid response for {path}")
        if not batch:
            return releases
        releases.extend(batch)
    raise GateError(f"more than {MAX_PAGES} pages of releases; refusing to guess")


def is_latest(version: str, releases: Iterable[Mapping]) -> bool:
    """Whether a new release is stable with no higher stable release published."""

    def key(tag: str) -> tuple[int, ...] | None:
        match = STABLE_TAG_RE.fullmatch(tag)
        return tuple(int(part) for part in match.groups()) if match else None

    own = key(version)
    if own is None:
        return False
    for release in releases:
        if release.get("draft") or release.get("prerelease"):
            continue
        other = key(str(release.get("tag_name")))
        if other is not None and other > own:
            return False
    return True


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    commit = subparsers.add_parser(
        "commit", help="require a release branch commit with a passing preflight"
    )
    commit.add_argument("--root", type=Path, default=Path("."))
    commit.add_argument("--repository", required=True)
    commit.add_argument("--commit", required=True)

    absent = subparsers.add_parser("absent", help="require an unused release version")
    absent.add_argument("--repository", required=True)
    absent.add_argument("--version", required=True)
    absent.add_argument("--github-release", action="store_true")
    absent.add_argument("--image", action="store_true")

    latest = subparsers.add_parser(
        "latest", help="print whether a new release is the highest stable one"
    )
    latest.add_argument("--repository", required=True)
    latest.add_argument("--version", required=True)
    args = parser.parse_args()
    if args.command == "absent" and not (args.github_release or args.image):
        parser.error("absent needs --github-release, --image or both")
    return args


def main() -> None:
    args = parse_args()
    token = os.environ.get("GITHUB_TOKEN", "")
    try:
        if args.command == "commit":
            branch = containing_branch(args.root.resolve(), args.commit)
            bases = drill_bases(args.root.resolve(), args.commit)
            run_id = check_preflight(args.repository, args.commit, token, bases)
            print(
                f"{args.commit} is on {REMOTE}/{branch}; "
                f"release preflight run {run_id} passed on it"
            )
        elif args.command == "latest":
            releases = published_releases(args.repository, token)
            print("true" if is_latest(args.version, releases) else "false")
        else:
            check_absent(
                args.repository, args.version, token, args.github_release, args.image
            )
            checked = []
            if args.github_release:
                checked.append("GitHub release")
            if args.image:
                checked.append("image")
            print(f"{args.version} has no published {' or '.join(checked)}")
    except (OSError, PreflightError) as exc:
        raise SystemExit(f"release gate error: {exc}") from exc


if __name__ == "__main__":
    main()
