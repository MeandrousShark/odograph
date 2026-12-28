from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = json.loads(
    (ROOT / "tests" / "fixtures" / "release_gate" / "preflight_runs.json").read_text()
)
sys.path.insert(0, str(ROOT / "scripts"))

import check_release_gate as gate
import check_release_preflight

COMMIT = "99c97985f0aa5b6e6768b81c98318fe71aa65e36"
# The recorded commit's own scripts/upgrade_drill_bases.json.
BASES = FIXTURES["full_push"]["bases"]


def recorded(label: str) -> tuple[dict, list[dict]]:
    fixture = copy.deepcopy(FIXTURES[label])
    return fixture["run"], fixture["jobs"]


def choose(*recordings: tuple[dict, list[dict]], commit: str = COMMIT) -> int:
    jobs = {run["id"]: run_jobs for run, run_jobs in recordings}
    return gate.choose_preflight_run([run for run, _ in recordings], jobs.__getitem__, commit, BASES)


def test_recorded_full_source_run_proves_its_commit():
    run, jobs = recorded("full_push")

    assert gate.run_failures(run, jobs, COMMIT, BASES) == []
    assert choose((run, jobs)) == run["id"]


def test_a_dispatched_source_run_counts():
    run, jobs = recorded("full_push")
    run["event"] = "workflow_dispatch"

    assert choose((run, jobs)) == run["id"]


def test_recorded_run_skipped_for_an_unchanged_version_does_not_count():
    run, jobs = recorded("skipped_push")
    assert run["conclusion"] == "success"

    problems = gate.run_failures(run, jobs, run["head_sha"], FIXTURES["skipped_push"]["bases"])

    assert "quality=skipped" in problems
    assert "expected two native-images jobs, found 0" in problems
    assert "no 'source-upgrade-drill / bases' job" in problems
    with pytest.raises(gate.GateError, match="no release-preflight.yml run proves"):
        choose((run, jobs), commit=run["head_sha"])


def test_recorded_published_mode_dispatch_never_proves_the_commit():
    run, jobs = recorded("published_dispatch")
    assert run["head_sha"] == COMMIT

    with pytest.raises(gate.GateError, match="quality=skipped"):
        choose((run, jobs))


@pytest.mark.parametrize("label", ["pull_request", "skipped_pull_request"])
def test_pull_request_runs_are_ignored_even_on_the_head_commit(label):
    run, jobs = recorded(label)
    full_run, full_jobs = recorded("full_push")
    run["head_sha"] = COMMIT
    run["conclusion"] = "success"
    run["event"] = "pull_request"

    with pytest.raises(gate.GateError, match="no push or dispatched"):
        choose((run, full_jobs))
    assert "event is 'pull_request', not push or workflow_dispatch" in gate.run_failures(
        run, full_jobs, COMMIT, BASES
    )
    assert choose((run, full_jobs), (full_run, full_jobs)) == full_run["id"]


def test_a_failed_drill_job_fails_the_gate():
    run, jobs = recorded("full_push")
    drill = next(job for job in jobs if job["name"].startswith("source-upgrade-drill / Drill"))
    drill["conclusion"] = "failure"

    with pytest.raises(gate.GateError, match="Drill from .*=failure"):
        choose((run, jobs))


def test_drill_needs_its_bases_job_and_at_least_one_base_drill():
    run, jobs = recorded("full_push")
    without_bases = [job for job in jobs if job["name"] != "source-upgrade-drill / bases"]
    only_bases = [
        job
        for job in jobs
        if not job["name"].startswith("source-upgrade-drill / ")
        or job["name"] == "source-upgrade-drill / bases"
    ]

    assert "no 'source-upgrade-drill / bases' job" in gate.run_failures(
        run, without_bases, COMMIT, BASES
    )
    assert "no source upgrade drill ran from a base release" in gate.run_failures(
        run, only_bases, COMMIT, BASES
    )


def test_the_recorded_run_is_checked_against_its_own_base_list():
    run, jobs = recorded("full_push")

    assert len(BASES) == 11
    assert "expected one 'source-upgrade-drill / Drill from v1.7.0' job, found 0" in (
        gate.run_failures(run, jobs, COMMIT, [*BASES, "v1.7.0"])
    )


@pytest.mark.parametrize("label", [*BASES, "v1.0.0 (image only)"])
def test_every_base_and_the_image_only_drill_are_required_by_name(label):
    run, jobs = recorded("full_push")
    name = f"source-upgrade-drill / Drill from {label}"
    without = [job for job in jobs if job["name"] != name]
    assert len(without) == len(jobs) - 1

    assert gate.run_failures(run, without, COMMIT, BASES) == [
        f"expected one {name!r} job, found 0"
    ]
    with pytest.raises(gate.GateError, match="no release-preflight.yml run proves"):
        choose((run, without))


@pytest.mark.parametrize(
    "text",
    ["", "{", "null", "{}", "[]", '"v1.0.0"', "[1]", '["v1.0.0", null]', '[""]', '["v1"]',
     '["v1.0.0\\n"]', '["v1.0.0 (image only)"]', '["v1.0.0", "v1.0.0"]'],
)
def test_a_malformed_base_list_is_refused(text):
    with pytest.raises(gate.GateError, match="upgrade_drill_bases.json is not"):
        gate.parse_drill_bases(text)


def test_the_shipped_base_list_and_image_only_job_match_the_drill_workflow():
    text = (ROOT / gate.DRILL_BASES_FILE).read_text()
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "upgrade-drill.yml").read_text())
    drill = workflow["jobs"]["drill"]
    [extra] = drill["strategy"]["matrix"]["include"]

    assert gate.parse_drill_bases(text) == json.loads(text)
    assert drill["name"].startswith("Drill from ${{ matrix.base }}")
    assert extra == {"base": "v1.0.0", "mode": "image-only"}
    assert gate.DRILL_IMAGE_ONLY_JOB == (
        f"{gate.DRILL_PREFIX}Drill from {extra['base']} (image only)"
    )


@pytest.mark.parametrize("platform", ["linux/amd64", "linux/arm64"])
def test_both_native_image_jobs_are_required(platform):
    run, jobs = recorded("full_push")
    jobs = [job for job in jobs if platform not in job["name"]]

    problems = gate.run_failures(run, jobs, COMMIT, BASES)

    assert "expected two native-images jobs, found 1" in problems
    assert f"no native-images job for {platform}" in problems


@pytest.mark.parametrize("name", ["prepare", "quality"])
def test_prepare_and_quality_must_succeed(name):
    run, jobs = recorded("full_push")
    next(job for job in jobs if job["name"] == name)["conclusion"] = "cancelled"

    assert f"{name}=cancelled" in gate.run_failures(run, jobs, COMMIT, BASES)


def test_a_failed_run_conclusion_fails_even_with_passing_jobs():
    run, jobs = recorded("full_push")
    run["conclusion"] = "failure"

    assert "run is 'completed' with conclusion 'failure'" in gate.run_failures(
        run, jobs, COMMIT, BASES
    )


def test_a_run_on_another_commit_does_not_count():
    run, jobs = recorded("full_push")

    with pytest.raises(gate.GateError, match="no push or dispatched"):
        choose((run, jobs), commit="0" * 40)
    assert f"head_sha is {COMMIT!r}" in gate.run_failures(run, jobs, "0" * 40, BASES)


def test_another_workflows_run_does_not_count():
    run, jobs = recorded("full_push")
    run["path"] = ".github/workflows/test.yml"

    assert "workflow is '.github/workflows/test.yml'" in gate.run_failures(
        run, jobs, COMMIT, BASES
    )


def test_one_passing_run_among_failed_ones_proves_the_commit():
    failed_run, failed_jobs = recorded("full_push")
    failed_run["id"] = 1
    failed_run["conclusion"] = "failure"
    run, jobs = recorded("full_push")

    assert choose((failed_run, failed_jobs), (run, jobs)) == run["id"]


def test_listing_pages_until_the_total_and_refuses_errors(monkeypatch):
    run, jobs = recorded("full_push")
    jobs = jobs + [
        {"name": f"unrelated {index}", "status": "completed", "conclusion": "skipped"}
        for index in range(100)
    ]
    calls = []

    def github_resource(repository, path, token):
        calls.append(path)
        if path.startswith("actions/workflows/"):
            return 200, json.dumps({"total_count": 1, "workflow_runs": [run]}).encode()
        page = int(path.rsplit("page=", 1)[1])
        batch = jobs[(page - 1) * 100 : page * 100]
        return 200, json.dumps({"total_count": len(jobs), "jobs": batch}).encode()

    monkeypatch.setattr(gate, "_github_resource", github_resource)

    assert gate.check_preflight("Example/Odograph", COMMIT, "token", BASES) == run["id"]
    assert calls[0] == (
        "actions/workflows/release-preflight.yml/runs?"
        f"head_sha={COMMIT}&exclude_pull_requests=true&per_page=100&page=1"
    )
    assert calls[1:] == [
        f"actions/runs/{run['id']}/jobs?per_page=100&page=1",
        f"actions/runs/{run['id']}/jobs?per_page=100&page=2",
    ]

    monkeypatch.setattr(gate, "_github_resource", lambda *args: (404, b"{}"))
    with pytest.raises(gate.GateError, match="HTTP 404"):
        gate.check_preflight("Example/Odograph", COMMIT, "token", BASES)
    with pytest.raises(gate.GateError, match="GITHUB_TOKEN"):
        gate.check_preflight("Example/Odograph", COMMIT, "", BASES)


def test_absent_requires_an_explicit_not_found(monkeypatch):
    monkeypatch.setattr(gate, "_github_resource", lambda *args: (404, b"{}"))
    monkeypatch.setattr(gate, "_registry_manifest_status", lambda *args: 404)
    gate.check_absent("Example/Odograph", "v1.8.0", "token", True, True)

    monkeypatch.setattr(gate, "_github_resource", lambda *args: (200, b"{}"))
    with pytest.raises(gate.GateError, match="GitHub release already exists"):
        gate.check_absent("Example/Odograph", "v1.8.0", "token", True, False)

    monkeypatch.setattr(gate, "_registry_manifest_status", lambda *args: 200)
    with pytest.raises(gate.GateError, match="image already exists"):
        gate.check_absent("Example/Odograph", "v1.8.0", "token", False, True)


def test_absent_fails_closed_on_any_other_answer(monkeypatch):
    # The shared helpers refuse to read anything but 200 or 404 as an answer.
    monkeypatch.setattr(gate, "_github_resource", check_release_preflight._github_resource)
    monkeypatch.setattr(
        check_release_preflight,
        "_http_request",
        lambda *args, **kwargs: (503, {}, b"unavailable"),
    )

    with pytest.raises(check_release_preflight.PreflightError, match="HTTP 503"):
        gate.check_absent("Example/Odograph", "v1.8.0", "token", True, False)
    with pytest.raises(check_release_preflight.PreflightError, match="HTTP 503"):
        gate.check_absent("Example/Odograph", "v1.8.0", "token", False, True)


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def history(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "gate@example.test")
    git(root, "config", "user.name", "Gate Test")
    commits = {}
    for name in ("base", "main", "maintenance", "preparation", "unpushed"):
        if name != "base":
            git(root, "checkout", "-q", "-B", name, commits["base"])
        git(root, "commit", "-q", "--allow-empty", "-m", name)
        commits[name] = git(root, "rev-parse", "HEAD")
    for branch, commit in {
        "main": commits["main"],
        "release/1.x": commits["maintenance"],
        "release/v1.7.0": commits["preparation"],
    }.items():
        git(root, "update-ref", f"refs/remotes/origin/{branch}", commit)
    return root, commits


def test_release_commit_must_be_on_main_or_a_maintenance_branch(history):
    root, commits = history

    assert gate.release_branches(root) == ["main", "release/1.x"]
    assert gate.containing_branch(root, commits["base"]) == "main"
    assert gate.containing_branch(root, commits["main"]) == "main"
    assert gate.containing_branch(root, commits["maintenance"]) == "release/1.x"
    for name in ("preparation", "unpushed"):
        with pytest.raises(gate.GateError, match="not on origin/main or a maintenance"):
            gate.containing_branch(root, commits[name])


def test_release_commit_check_needs_fetched_main(history):
    root, commits = history
    git(root, "update-ref", "-d", "refs/remotes/origin/main")

    with pytest.raises(gate.GateError, match="origin/main was not fetched"):
        gate.containing_branch(root, commits["maintenance"])


def test_release_commit_check_refuses_an_unknown_commit(history):
    root, _commits = history

    with pytest.raises(gate.GateError, match="could not compare"):
        gate.containing_branch(root, "f" * 40)


def test_the_base_list_is_read_at_the_checked_commit(history):
    root, commits = history
    bases = root / gate.DRILL_BASES_FILE
    bases.parent.mkdir()
    bases.write_text('["v1.0.0"]')
    git(root, "add", ".")
    git(root, "commit", "-qm", "bases")
    listed = git(root, "rev-parse", "HEAD")
    bases.write_text('["v1.0.0", "v1.1.0"]')

    assert gate.drill_bases(root, listed) == ["v1.0.0"]
    with pytest.raises(gate.GateError, match="could not read scripts/upgrade_drill_bases.json"):
        gate.drill_bases(root, commits["main"])


def test_the_commit_command_requires_the_commit_own_bases(history, monkeypatch, capsys):
    root, commits = history
    seen = []

    def check_preflight(repository, commit, token, bases):
        seen.append((commit, bases))
        return 7

    monkeypatch.setattr(gate, "check_preflight", check_preflight)
    monkeypatch.setattr(gate, "drill_bases", lambda root, commit: [f"bases of {commit}"])
    monkeypatch.setattr(sys, "argv", [
        "check_release_gate.py", "commit", "--root", str(root),
        "--repository", "Example/Odograph", "--commit", commits["main"],
    ])

    gate.main()

    assert seen == [(commits["main"], [f"bases of {commits['main']}"])]
    assert "release preflight run 7 passed" in capsys.readouterr().out


@pytest.mark.parametrize("conclusion", ["failure", "skipped"])
def test_both_native_image_jobs_present_but_one_not_passing_fails(conclusion):
    run, jobs = recorded("full_push")
    arm64 = next(job for job in jobs if "linux/arm64" in job["name"])
    arm64["conclusion"] = conclusion

    problems = gate.run_failures(run, jobs, COMMIT, BASES)

    assert f"{arm64['name']}={conclusion}" in problems
    assert not any(problem.startswith("expected two native-images") for problem in problems)


def paged_resource(pages: dict[str, list[tuple[int, list]]]):
    def github_resource(repository, path, token):
        listing = "runs" if path.startswith("actions/workflows/") else "jobs"
        key = "workflow_runs" if listing == "runs" else "jobs"
        page = int(path.rsplit("page=", 1)[1])
        total, batch = pages[listing][page - 1]
        return 200, json.dumps({"total_count": total, key: batch}).encode()

    return github_resource


def test_a_truncated_job_listing_fails_closed(monkeypatch):
    run, jobs = recorded("full_push")
    monkeypatch.setattr(
        gate,
        "_github_resource",
        paged_resource({"runs": [(1, [run])], "jobs": [(len(jobs) + 1, jobs), (len(jobs) + 1, [])]}),
    )

    with pytest.raises(gate.GateError, match=f"returned {len(jobs)} of {len(jobs) + 1} items"):
        gate.check_preflight("Example/Odograph", COMMIT, "token", BASES)


def test_a_short_run_listing_is_accepted(monkeypatch):
    run, jobs = recorded("full_push")
    monkeypatch.setattr(
        gate,
        "_github_resource",
        paged_resource({"runs": [(2, [run]), (2, [])], "jobs": [(len(jobs), jobs)]}),
    )

    assert gate.check_preflight("Example/Odograph", COMMIT, "token", BASES) == run["id"]


@pytest.mark.parametrize("payload", [{"total_count": 1, "jobs": {"name": "prepare"}}, {"total_count": 1, "jobs": None}])
def test_a_non_list_listing_is_refused(monkeypatch, payload):
    monkeypatch.setattr(gate, "_github_resource", lambda *args: (200, json.dumps(payload).encode()))

    with pytest.raises(gate.GateError, match="invalid response"):
        gate._paged("Example/Odograph", "actions/runs/1/jobs", "jobs", "token", True)


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--github-release"], "v1.8.0 has no published GitHub release"),
        (["--image"], "v1.8.0 has no published image"),
        (["--github-release", "--image"], "v1.8.0 has no published GitHub release or image"),
    ],
)
def test_absent_reports_only_what_it_checked(monkeypatch, capsys, flags, message):
    monkeypatch.setattr(gate, "_github_resource", lambda *args: (404, b"{}"))
    monkeypatch.setattr(gate, "_registry_manifest_status", lambda *args: 404)
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.setattr(
        sys,
        "argv",
        ["check_release_gate.py", "absent", "--repository", "Example/Odograph", "--version", "v1.8.0", *flags],
    )

    gate.main()

    assert capsys.readouterr().out.strip() == message


def release(tag: str, **fields) -> dict:
    return {"tag_name": tag, "draft": False, "prerelease": False, **fields}


@pytest.mark.parametrize(
    ("version", "published", "expected"),
    [
        ("v1.10.0", [], True),
        ("v1.10.0", ["v1.9.1", "v1.2.0"], True),
        ("v1.10.1", ["v2.0.0", "v1.10.0"], False),
        ("v2.0.1", ["v1.10.1", "v2.0.0"], True),
        ("v2.0.0-rc.1", ["v1.10.0"], False),
        ("v1.10.0", ["not-a-version"], True),
    ],
)
def test_latest_is_the_highest_stable_release(version, published, expected):
    assert gate.is_latest(version, [release(tag) for tag in published]) is expected


@pytest.mark.parametrize("state", ["draft", "prerelease"])
def test_latest_ignores_releases_that_are_not_public_and_stable(state):
    assert gate.is_latest("v1.10.1", [release("v2.0.0", **{state: True})])


def test_release_listing_reads_every_page_and_fails_closed(monkeypatch):
    pages = {1: [release("v1.10.0")], 2: [release("v2.0.0")], 3: []}
    monkeypatch.setattr(
        gate,
        "_github_resource",
        lambda _repo, path, _token: (200, json.dumps(pages[int(path.rsplit("=", 1)[1])]).encode()),
    )
    tags = [item["tag_name"] for item in gate.published_releases("Example/Odograph", "token")]
    assert tags == ["v1.10.0", "v2.0.0"]

    with pytest.raises(gate.GateError, match="GITHUB_TOKEN"):
        gate.published_releases("Example/Odograph", "")
    for answer in [(404, b"[]"), (200, b"{}"), (200, b"not json"), (200, b"[1]")]:
        monkeypatch.setattr(gate, "_github_resource", lambda *args, answer=answer: answer)
        with pytest.raises(gate.GateError):
            gate.published_releases("Example/Odograph", "token")
    monkeypatch.setattr(gate, "_github_resource", lambda *args: (200, b'[{"tag_name": "v1.0.0"}]'))
    with pytest.raises(gate.GateError, match="refusing to guess"):
        gate.published_releases("Example/Odograph", "token")


def test_the_latest_command_prints_only_the_answer(monkeypatch, capsys):
    monkeypatch.setattr(gate, "published_releases", lambda *args: [release("v2.0.0")])
    monkeypatch.setattr(
        sys,
        "argv",
        ["check_release_gate.py", "latest", "--repository", "Example/Odograph", "--version", "v1.10.1"],
    )

    gate.main()

    assert capsys.readouterr().out == "false\n"
