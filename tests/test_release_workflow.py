import os
import subprocess
from pathlib import Path

import pytest
import yaml
from workflow_actions import is_pinned, pinned_names


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"


def load_workflow() -> dict:
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def steps_by_name(job: dict) -> dict:
    return {step.get("name"): step for step in job["steps"] if step.get("name")}


def test_release_is_tag_only_repo_scoped_and_serialized_per_tag():
    workflow = load_workflow()

    assert workflow["on"] == {"push": {"tags": ["v*"]}}
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"] == {
        "group": "release-${{ github.ref }}",
        "cancel-in-progress": "false",
    }

    prepare = workflow["jobs"]["prepare"]
    assert prepare["steps"][0]["with"]["ref"] == "${{ github.sha }}"
    assert prepare["steps"][0]["with"]["fetch-depth"] == "0"
    validate = steps_by_name(prepare)["Validate tagged release inputs"]
    assert validate["env"]["REPOSITORY"] == "${{ github.repository }}"
    assert 'image="ghcr.io/${REPOSITORY,,}"' in validate["run"]
    assert "git rev-parse HEAD" in validate["run"]
    assert "scripts/check_release_contract.py" in validate["run"]
    assert '--tag "$VERSION" --image "$image"' in validate["run"]
    absent = steps_by_name(prepare)["Refuse to replace an existing GitHub release"]
    assert "scripts/check_release_gate.py absent" in absent["run"]
    assert '--version "$VERSION" --github-release' in absent["run"]
    assert absent["env"]["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    image_absent = steps_by_name(prepare)["Refuse a version whose image tag exists"]
    assert "scripts/check_release_gate.py absent" in image_absent["run"]
    assert '--version "$VERSION" --image' in image_absent["run"]
    assert image_absent["env"] == {
        "REPOSITORY": "${{ github.repository }}",
        "VERSION": "${{ github.ref_name }}",
    }
    prepare_names = [step.get("name") for step in prepare["steps"]]
    assert prepare_names.index("Refuse to replace an existing GitHub release") < (
        prepare_names.index("Refuse a version whose image tag exists")
    )

    source = WORKFLOW.read_text()
    assert "ghcr.io/meandrousshark/odograph:" not in source.lower()
    assert source.count("ghcr.io/meandrousshark/odograph-postgis@sha256:a2be5d7e1bdb96843fb70fde58301ab72845d7cf3e708887e5352c96e5d14c1d") == 3
    assert ":latest" not in source


def test_first_job_gates_on_branch_and_preflight_with_actions_read_alone():
    jobs = load_workflow()["jobs"]
    prepare = jobs["prepare"]

    assert prepare["permissions"] == {"contents": "read", "actions": "read"}
    for name, job in jobs.items():
        if name != "prepare":
            assert "actions" not in job.get("permissions", {}), name

    names = [step.get("name") for step in prepare["steps"]]
    gate = steps_by_name(prepare)["Require a reviewed commit with a passing release preflight"]
    assert names.index(gate["name"]) == 1
    assert gate["env"] == {
        "GITHUB_TOKEN": "${{ secrets.GITHUB_TOKEN }}",
        "REPOSITORY": "${{ github.repository }}",
        "REVISION": "${{ github.sha }}",
    }
    run = gate["run"]
    assert "git fetch --no-tags origin" in run
    assert "'+refs/heads/main:refs/remotes/origin/main'" in run
    assert "'+refs/heads/release/*:refs/remotes/origin/release/*'" in run
    assert run.index("git fetch") < run.index("scripts/check_release_gate.py commit")
    assert '--repository "$REPOSITORY" --commit "$REVISION"' in run


def test_release_test_gate_runs_full_postgis_suite_and_pip_audit():
    test = load_workflow()["jobs"]["test"]

    assert test["needs"] == "prepare"
    assert test["env"]["TEST_DATABASE_URL"].startswith("postgresql://")
    postgres = test["services"]["postgres"]
    assert postgres["image"] == (
        "ghcr.io/meandrousshark/odograph-postgis@sha256:a2be5d7e1bdb96843fb70fde58301ab72845d7cf3e708887e5352c96e5d14c1d"
    )
    assert "pg_isready" in postgres["options"]

    steps = steps_by_name(test)
    setup_python = next(
        step for step in test["steps"] if is_pinned(step.get("uses"), "actions/setup-python")
    )
    assert setup_python["with"]["cache-dependency-path"] == "requirements-dev.lock"
    assert steps["Install test dependencies"]["run"] == (
        "python -m pip install -r requirements-dev.lock"
    )
    install = steps["Install Gitleaks"]
    assert install["env"] == {
        "GITLEAKS_VERSION": "8.30.1",
        "GITLEAKS_SHA256": "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
    }
    assert "gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}" in install["run"]
    assert "sha256sum --check -" in install["run"]
    assert 'echo "$install_dir" >> "$GITHUB_PATH"' in install["run"]
    assert test["steps"].index(install) < test["steps"].index(steps["Run full test suite"])
    assert steps["Run full test suite"]["run"] == "python -m pytest"
    assert steps["Check shell script syntax"]["run"] == (
        "git ls-files -z -- '*.sh' | xargs -0 -n1 bash -n"
    )
    assert steps["Read tag-scoped pip-audit acceptances"]["env"]["VERSION"] == (
        "${{ needs.prepare.outputs.version }}"
    )
    audit = steps["Audit locked Python dependencies"]
    assert is_pinned(audit["uses"], "pypa/gh-action-pip-audit")
    assert audit["with"] == {
        "inputs": "requirements.lock",
        "no-deps": "true",
        "ignore-vulns": "${{ steps.pip_acceptances.outputs.ids }}",
    }


def test_each_architecture_is_built_from_tagged_tree_and_scanned_by_digest():
    jobs = load_workflow()["jobs"]
    expectations = {
        "build-amd64": ("linux/amd64", "trivy-amd64.ignore", "ubuntu-24.04", "X64", "x86_64"),
        "build-arm64": (
            "linux/arm64", "trivy-arm64.ignore", "ubuntu-24.04-arm", "ARM64", "aarch64"
        ),
    }

    for job_name, (platform, ignore_file, runner, runner_arch, uname) in expectations.items():
        job = jobs[job_name]
        assert job["needs"] == ["prepare", "test"]
        assert job["runs-on"] == runner
        assert job["permissions"] == {"contents": "read", "packages": "write"}
        assert job["outputs"]["digest"] == "${{ steps.build.outputs.digest }}"

        checkout = dict(job["steps"][0])
        assert is_pinned(checkout.pop("uses"), "actions/checkout")
        assert checkout == {
            "with": {
                "ref": "${{ needs.prepare.outputs.revision }}",
                "persist-credentials": "false",
            },
        }
        steps = steps_by_name(job)
        build_name = f"Build and push untagged {platform.removeprefix('linux/')} image"
        build = steps[build_name]
        assert is_pinned(build["uses"], "docker/build-push-action")
        assert build["with"]["context"] == "."
        assert build["with"]["platforms"] == platform
        assert "VERSION=${{ needs.prepare.outputs.version }}" in build["with"]["build-args"]
        assert "GIT_REVISION=${{ needs.prepare.outputs.revision }}" in build["with"]["build-args"]
        assert build["with"]["labels"] == (
            "org.opencontainers.image.source=https://github.com/${{ github.repository }}"
        )
        assert build["with"]["outputs"] == (
            "type=image,name=${{ needs.prepare.outputs.image }},"
            "push-by-digest=true,name-canonical=true,push=true"
        )
        assert build["with"]["provenance"] == "false"
        assert build["with"]["sbom"] == "false"

        scan = steps[f"Scan {platform.removeprefix('linux/')} image"]
        assert is_pinned(scan["uses"], "aquasecurity/trivy-action")
        assert scan["with"]["image-ref"].endswith("@${{ steps.build.outputs.digest }}")
        assert scan["with"]["exit-code"] == "1"
        assert scan["with"]["ignore-unfixed"] == "true"
        assert scan["with"]["severity"] == "HIGH,CRITICAL"
        assert scan["with"]["trivyignores"] == ignore_file
        assert scan["with"]["scanners"] == "vuln"

        postgis_scan = steps[
            f"Scan {platform.removeprefix('linux/')} PostGIS image"
        ]
        assert is_pinned(postgis_scan["uses"], "aquasecurity/trivy-action")
        assert postgis_scan["env"] == {"TRIVY_PLATFORM": platform}
        assert postgis_scan["with"] == {
            "image-ref": "ghcr.io/meandrousshark/odograph-postgis@sha256:a2be5d7e1bdb96843fb70fde58301ab72845d7cf3e708887e5352c96e5d14c1d",
            "format": "table",
            "exit-code": "1",
            "ignore-unfixed": "true",
            "vuln-type": "os,library",
            "severity": "HIGH,CRITICAL",
            "scanners": "vuln",
        }
        assert "trivyignores" not in postgis_scan["with"]

        # Native runners only: an emulated build is never what gets published.
        qemu_steps = [step for step in job["steps"] if step.get("uses", "").startswith("docker/setup-qemu")]
        assert qemu_steps == []
        arch = platform.removeprefix("linux/")
        names = [step.get("name") for step in job["steps"]]
        runner_check = steps[f"Verify native {arch} runner"]["run"]
        assert f'test "$RUNNER_ARCH" = {runner_arch}' in runner_check
        assert f'test "$(uname -m)" = {uname}' in runner_check
        assert names.index(f"Verify native {arch} runner") < names.index(build_name)

        smoke = steps[f"Smoke-test pushed {arch} image"]
        assert smoke["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
        assert smoke["env"]["IMAGE"] == "${{ needs.prepare.outputs.image }}"
        assert smoke["env"]["REVISION"] == "${{ needs.prepare.outputs.revision }}"
        assert smoke["env"]["VERSION"] == "${{ needs.prepare.outputs.version }}"
        assert "scripts/release_preflight_smoke.sh" in smoke["run"]
        assert '"$IMAGE@$DIGEST" "$VERSION" "$REVISION" "$evidence"' in smoke["run"]
        # A failed smoke prints the container logs the script leaves behind.
        assert '"$evidence.app.log" "$evidence.db.log"' in smoke["run"]
        assert smoke["run"].index('cat "$log"') < smoke["run"].index("exit 1")
        assert f"linux/{arch}" in smoke["run"]
        assert "continue-on-error" not in smoke
        assert names.index(build_name) < names.index(f"Smoke-test pushed {arch} image")


def test_publish_happens_only_after_both_scan_gates_and_emits_all_digests():
    publish = load_workflow()["jobs"]["publish"]

    assert publish["needs"] == ["prepare", "build-amd64", "build-arm64"]
    assert publish["permissions"] == {
        "contents": "write",
        "packages": "write",
        "id-token": "write",
    }
    steps = steps_by_name(publish)
    assert "repos/$REPOSITORY/commits/$VERSION" in steps[
        "Verify tag still identifies the built revision"
    ]["run"]
    image_absent = steps["Refuse to replace an existing image tag"]["run"]
    assert "scripts/check_release_gate.py absent" in image_absent
    assert '--version "$VERSION" --image' in image_absent

    verify = steps["Verify architecture manifests"]["run"]
    assert 'architecture == "amd64"' in verify
    assert 'architecture == "arm64"' in verify
    manifest = steps["Publish multi-architecture manifest"]["run"]
    assert "docker buildx imagetools create" in manifest
    assert '"$IMAGE@$AMD64_DIGEST"' in manifest
    assert '"$IMAGE@$ARM64_DIGEST"' in manifest
    assert '["linux/amd64", "linux/arm64"]' in manifest
    assert "manifest_digest" in manifest
    assert "AMD64_DIGEST" in manifest
    assert "ARM64_DIGEST" in manifest

    release = steps["Create GitHub release from changelog"]["run"]
    assert "python scripts/release_notes.py" in release
    assert "--verify-tag" in release
    assert "--notes-file release-notes.md" in release
    assert "--prerelease" in release


def test_publish_generates_and_attests_a_per_architecture_sbom():
    publish = load_workflow()["jobs"]["publish"]
    steps = steps_by_name(publish)

    amd64_sbom = steps["Generate linux/amd64 SBOM"]
    assert is_pinned(amd64_sbom["uses"], "anchore/sbom-action")
    assert amd64_sbom["with"]["image"] == (
        "${{ needs.prepare.outputs.image }}@${{ needs.build-amd64.outputs.digest }}"
    )
    assert amd64_sbom["with"]["format"] == "spdx-json"
    assert amd64_sbom["with"]["output-file"] == "sbom-linux-amd64.spdx.json"
    assert amd64_sbom["with"]["upload-artifact"] == "false"
    assert amd64_sbom["with"]["upload-release-assets"] == "false"

    arm64_sbom = steps["Generate linux/arm64 SBOM"]
    assert is_pinned(arm64_sbom["uses"], "anchore/sbom-action")
    assert arm64_sbom["with"]["image"] == (
        "${{ needs.prepare.outputs.image }}@${{ needs.build-arm64.outputs.digest }}"
    )
    assert arm64_sbom["with"]["output-file"] == "sbom-linux-arm64.spdx.json"

    attest = steps["Attest each architecture's SBOM"]["run"]
    assert "cosign attest" in attest
    assert "--type spdxjson" in attest
    assert "--predicate sbom-linux-amd64.spdx.json" in attest
    assert '"$IMAGE@$AMD64_DIGEST"' in attest
    assert "--predicate sbom-linux-arm64.spdx.json" in attest
    assert '"$IMAGE@$ARM64_DIGEST"' in attest

    install_cosign_index = [step.get("name") for step in publish["steps"]].index(
        "Install cosign"
    )
    assert is_pinned(
        publish["steps"][install_cosign_index]["uses"], "sigstore/cosign-installer"
    )
    attest_index = [step.get("name") for step in publish["steps"]].index(
        "Attest each architecture's SBOM"
    )
    assert install_cosign_index < attest_index


def test_publish_signs_the_manifest_and_each_architecture_digest():
    publish = load_workflow()["jobs"]["publish"]
    steps = steps_by_name(publish)

    sign = steps["Sign the manifest and each architecture digest"]
    assert sign["env"]["MANIFEST_DIGEST"] == "${{ steps.manifest.outputs.digest }}"
    run = sign["run"]
    assert 'cosign sign --yes "$IMAGE@$MANIFEST_DIGEST"' in run
    assert 'cosign sign --yes "$IMAGE@$AMD64_DIGEST"' in run
    assert 'cosign sign --yes "$IMAGE@$ARM64_DIGEST"' in run

    step_names = [step.get("name") for step in publish["steps"]]
    assert step_names.index("Publish multi-architecture manifest") < step_names.index(
        "Sign the manifest and each architecture digest"
    )
    assert step_names.index(
        "Sign the manifest and each architecture digest"
    ) < step_names.index("Create GitHub release from changelog")


def test_external_actions_are_reputable_versioned_releases():
    expected = {
        "actions/checkout",
        "actions/setup-python",
        "docker/login-action",
        "docker/setup-buildx-action",
        "docker/build-push-action",
        "pypa/gh-action-pip-audit",
        "aquasecurity/trivy-action",
        "anchore/sbom-action",
        "sigstore/cosign-installer",
    }
    used = {
        step["uses"]
        for job in load_workflow()["jobs"].values()
        for step in job["steps"]
        if "uses" in step
    }
    assert pinned_names(used) == expected


@pytest.mark.parametrize(
    ("answer", "flag", "warned"),
    [("echo true", "--latest=true", False), ("echo false", "--latest=false", False),
     ("exit 1", "--latest=false", True)],
)
def test_latest_is_decided_as_the_release_is_created(tmp_path, answer, flag, warned):
    step = steps_by_name(load_workflow()["jobs"]["publish"])["Create GitHub release from changelog"]
    for name, body in (
        ("python", f'[ "$2" = latest ] || exit 0\n{answer}'),
        ("gh", 'printf "%s\\n" "$@" > "$GH_ARGS"'),
    ):
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        capture_output=True,
        text=True,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "GH_ARGS": str(tmp_path / "args"),
            "REPOSITORY": "Example/Odograph",
            "RUNNER_TEMP": str(tmp_path),
            "VERSION": "v1.10.1",
        },
    )

    assert result.returncode == 0, result.stderr
    assert flag in (tmp_path / "args").read_text().splitlines()
    assert ("::warning::" in result.stdout) is warned
    assert step["env"]["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    assert step["env"]["REPOSITORY"] == "${{ github.repository }}"


def test_release_attaches_the_rendered_trial_asset_after_signing():
    publish = load_workflow()["jobs"]["publish"]
    steps = steps_by_name(publish)
    names = [step.get("name") for step in publish["steps"]]
    render = steps["Render the trial compose asset"]

    assert render["env"]["MANIFEST_DIGEST"] == "${{ steps.manifest.outputs.digest }}"
    assert "--output" in render["run"] and "--verify" in render["run"]
    assert render["run"].count('--digest "$MANIFEST_DIGEST"') == 2
    assert render["run"].count("--source compose.try.yaml") == 2
    assert '"$RUNNER_TEMP/compose.try.yaml"' in steps["Create GitHub release from changelog"]["run"]
    assert names.index("Sign the manifest and each architecture digest") < names.index(
        "Render the trial compose asset"
    ) < names.index("Create GitHub release from changelog") < names.index(
        "Verify the attached trial compose asset"
    )
    verify = steps["Verify the attached trial compose asset"]
    assert "gh release download" in verify["run"]
    assert "--verify" in verify["run"]
    assert verify["env"]["MANIFEST_DIGEST"] == "${{ steps.manifest.outputs.digest }}"
    assert '--digest "$MANIFEST_DIGEST"' in verify["run"]
    assert "--source compose.try.yaml" in verify["run"]
    assert "continue-on-error" not in verify
    assert "continue-on-error" not in render
    checkout = next(step for step in publish["steps"] if "actions/checkout" in step.get("uses", ""))
    assert checkout["with"]["ref"] == "${{ needs.prepare.outputs.revision }}"


def test_release_attaches_the_rendered_install_asset_after_signing():
    publish = load_workflow()["jobs"]["publish"]
    steps = steps_by_name(publish)
    names = [step.get("name") for step in publish["steps"]]
    render = steps["Render the install compose asset"]
    create = steps["Create GitHub release from changelog"]["run"]

    assert render["env"]["MANIFEST_DIGEST"] == "${{ steps.manifest.outputs.digest }}"
    assert render["run"].count("--mode install") == 2
    assert render["run"].count('--digest "$MANIFEST_DIGEST"') == 2
    assert render["run"].count("--source compose.yaml") == 2
    assert '--output "$RUNNER_TEMP/install/compose.yaml"' in render["run"]
    assert '--verify "$RUNNER_TEMP/install/compose.yaml"' in render["run"]
    # One release create, so the release never exists with only one asset.
    assert create.count("release create") == 1
    assert '"$RUNNER_TEMP/compose.try.yaml"' in create
    assert '"$RUNNER_TEMP/install/compose.yaml"' in create
    assert names.index("Sign the manifest and each architecture digest") < names.index(
        "Render the install compose asset"
    ) < names.index("Create GitHub release from changelog") < names.index(
        "Verify the attached install compose asset"
    )
    verify = steps["Verify the attached install compose asset"]
    assert verify["run"].index("gh release download") < verify["run"].index("--verify")
    assert "--pattern compose.yaml " in verify["run"]
    assert "--mode install" in verify["run"]
    assert verify["env"]["MANIFEST_DIGEST"] == "${{ steps.manifest.outputs.digest }}"
    assert '--digest "$MANIFEST_DIGEST"' in verify["run"]
    assert "--source compose.yaml" in verify["run"]
    assert "continue-on-error" not in verify
    assert "continue-on-error" not in render


def test_release_attaches_verify_image_and_checks_the_attached_copy():
    publish = load_workflow()["jobs"]["publish"]
    steps = steps_by_name(publish)
    names = [step.get("name") for step in publish["steps"]]
    create = steps["Create GitHub release from changelog"]["run"]

    # In the one release create, beside the compose assets.
    assert create.count("release create") == 1
    assert '"$RUNNER_TEMP/install/compose.yaml" scripts/verify_image.sh' in create
    verify = steps["Verify the attached verify_image.sh asset"]
    assert names.index("Create GitHub release from changelog") < names.index(
        "Verify the attached verify_image.sh asset"
    )
    run = verify["run"]
    assert run.index("gh release download") < run.index("cmp scripts/verify_image.sh")
    assert "--pattern verify_image.sh " in run
    assert "continue-on-error" not in verify
