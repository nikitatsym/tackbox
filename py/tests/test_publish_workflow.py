"""Publish workflow spec: OIDC, smoke before publish, non-cancelling
concurrency; the fresh-runner canary lives in verify-release.yml.

Structural fixtures for `.github/workflows/publish.yml`. The workflow can
only be end-to-end exercised on a tag push into origin main (PyPI needs
Trusted Publishers configured on the account); until then, this file is
the executor-visible acceptance layer. Removing any contract below
should turn the suite red before publish.yml ships.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "publish.yml"
VERIFY_WORKFLOW = REPO / ".github" / "workflows" / "verify-release.yml"

HOST_PLATFORMS = {
    "linux-x86_64",
    "linux-aarch64",
    "macos-aarch64",
    "windows-x86_64",
}
ANDROID = "android-aarch64"
# Android cross-builds with the others but is smoked and canaried in Termux.
REQUIRED_PLATFORMS = HOST_PLATFORMS | {ANDROID}


@pytest.fixture(scope="module")
def workflow() -> dict:
    assert WORKFLOW.is_file(), f"missing {WORKFLOW.relative_to(REPO)}"
    return yaml.safe_load(WORKFLOW.read_text())


@pytest.fixture(scope="module")
def verify_workflow() -> dict:
    assert VERIFY_WORKFLOW.is_file(), f"missing {VERIFY_WORKFLOW.relative_to(REPO)}"
    return yaml.safe_load(VERIFY_WORKFLOW.read_text())


def _steps_text(steps: list) -> str:
    parts = []
    for s in steps:
        if not isinstance(s, dict):
            continue
        parts.append(str(s.get("name", "")))
        parts.append(str(s.get("run", "")))
        parts.append(str(s.get("uses", "")))
        parts.append(str(s.get("with", "")))
    return " ".join(parts)


# yaml.safe_load parses the bare `on:` key as Python True (YAML 1.1 bool);
# handle both forms so a future PyYAML fix does not falsely turn the suite red.
def _on(workflow: dict) -> dict:
    if "on" in workflow:
        return workflow["on"]
    if True in workflow:
        return workflow[True]
    raise AssertionError("workflow has no `on:` trigger")


def test_trigger_is_tag_push_only(workflow):
    """Publish must not fire on branch push or pull_request - only on release
    tags. Firing on branch push would race with ci.yml's tag creation and
    publish before the tag exists, or publish a non-tagged snapshot."""
    on = _on(workflow)
    assert "push" in on, "publish.yml must trigger on push"
    push = on["push"]
    assert "tags" in push and push["tags"], "publish must trigger on tag push"
    tags = push["tags"]
    assert any("v" in t for t in tags), (
        f"publish tag filter must accept semver v* tags, got {tags}"
    )
    assert "branches" not in push or not push["branches"], (
        "publish must not fire on branch push - only on tag"
    )
    assert "pull_request" not in on, "publish must not fire on pull_request"


def test_concurrency_group_publish_non_cancelling(workflow):
    """Two rapid tag pushes must serialize on Trusted Publisher, not race."""
    concurrency = workflow.get("concurrency")
    assert concurrency, "publish.yml must declare a concurrency group"
    assert concurrency.get("group") == "publish", (
        f"concurrency.group must be 'publish', got {concurrency.get('group')!r}"
    )
    assert concurrency.get("cancel-in-progress") is False, (
        "concurrency.cancel-in-progress must be false (never abort a mid-publish run)"
    )


def test_build_matrix_covers_all_five_platforms(workflow):
    jobs = workflow["jobs"]
    build_job = _find_matrix_job(jobs, REQUIRED_PLATFORMS)
    assert build_job is not None, (
        "publish.yml must include a matrix job covering all 5 target platforms"
    )
    include = build_job["strategy"]["matrix"]["include"]
    platforms = {e["platform"] for e in include}
    missing = REQUIRED_PLATFORMS - platforms
    assert not missing, f"build matrix missing platforms: {sorted(missing)}"


def test_build_step_passes_tag_version(workflow):
    """Thin wheel version must be the pushed tag (with leading v stripped)."""
    jobs = workflow["jobs"]
    build_job = _find_matrix_job(jobs, REQUIRED_PLATFORMS)
    text = _steps_text(build_job["steps"])
    assert "github.ref_name" in text or "GITHUB_REF_NAME" in text, (
        "build steps must derive --version from the pushed tag"
    )
    assert "--version" in text


def test_smoke_installs_built_wheels_into_fresh_venv(workflow):
    """Pre-publish smoke: install wheels off the artifact and run doctor+lint.
    Runs on all host platforms so a Windows-only wheel bug fails the release,
    not the consumer."""
    jobs = workflow["jobs"]
    smoke_job = _find_smoke_job(jobs)
    assert smoke_job is not None, "publish.yml must include a smoke job"
    include = smoke_job["strategy"]["matrix"]["include"]
    platforms = {e["platform"] for e in include}
    assert platforms == HOST_PLATFORMS, (
        f"smoke matrix must cover the host platforms, got {sorted(platforms)}"
    )
    text = _steps_text(smoke_job["steps"])
    assert "tackbox doctor" in text, "smoke must run tackbox doctor"
    assert "tackbox lint" in text, "smoke must run tackbox lint"
    assert "materialize_fixture.py" in text, (
        "smoke must materialize the shared fixture, not roll its own"
    )


def test_smoke_runs_hook_protocol_against_the_built_artifact(workflow):
    smoke = _find_smoke_job(workflow["jobs"])
    assert smoke is not None
    steps = [
        step
        for step in smoke["steps"]
        if isinstance(step, dict) and step.get("name") == "hook-protocol artifact canary"
    ]
    assert len(steps) == 1, "the built wheel must exercise hook-protocol"
    assert "scripts/verify_fixture.py hook fixture-repo" in _steps_text(steps)


@pytest.mark.parametrize("which", ["smoke", "canary"])
def test_release_checks_hook_and_lint_with_the_shared_verifier(workflow, verify_workflow, which):
    """A lint exit of 1 can hide a failed engine behind the other planted
    findings; the shared verifier also requires each planted finding and no
    engine error, and the shell canaries."""
    job = _find_smoke_job(workflow["jobs"]) if which == "smoke" else _canary_job(verify_workflow["jobs"])
    text = _steps_text(job["steps"])
    assert "scripts/verify_fixture.py hook fixture-repo" in text
    assert "scripts/verify_fixture.py lint fixture-repo" in text


def test_publish_thin_job_uses_oidc_no_tokens(workflow):
    thin = _publish_thin_job(workflow["jobs"])
    perms = thin.get("permissions", {})
    assert perms.get("id-token") == "write", (
        "publish-thin must request id-token: write (OIDC Trusted Publisher)"
    )
    text = _steps_text(thin["steps"])
    assert "pypa/gh-action-pypi-publish" in text, (
        "publish-thin must use pypa/gh-action-pypi-publish"
    )
    lowered = text.lower()
    assert "twine" not in lowered
    assert "password" not in lowered


def test_publish_depends_on_smoke(workflow):
    """Broken wheels must not reach PyPI - `@latest` propagates instantly to
    consumers, and PyPI never truly deletes releases (yank only)."""
    smoke_names = {_smoke_job_name(workflow["jobs"]), "smoke-android"}
    job_name = _publish_job(workflow["jobs"], "thin")[0]
    transitive = _collect_transitive_needs(workflow["jobs"], job_name)
    assert smoke_names <= transitive, (
        f"{job_name} must transitively depend on {sorted(smoke_names)} - "
        f"unsmoked wheels must never reach PyPI"
    )


def test_publish_thin_does_not_set_skip_existing(workflow):
    """Thin version comes from the pushed tag; a duplicate publish means the
    engineer rebased or re-tagged. That is a workflow bug, not a silent-skip
    case - 409 loud fail is the correct signal."""
    with_args = _pypi_publish_with(_publish_thin_job(workflow["jobs"]))
    assert with_args is not None, "no pypa/gh-action-pypi-publish step in publish-thin"
    assert with_args.get("skip-existing") is not True, (
        "publish-thin must not skip-existing: a duplicate thin version "
        "signals a tag rebase or force-push and must fail loudly"
    )


def test_canary_matrix_covers_required_platforms(verify_workflow):
    canary = _canary_job(verify_workflow["jobs"])
    assert canary is not None, (
        "verify-release.yml must run a fresh-runner canary on all platforms"
    )
    include = canary["strategy"]["matrix"]["include"]
    platforms = {e["platform"] for e in include}
    assert platforms == HOST_PLATFORMS, (
        f"canary must cover {sorted(HOST_PLATFORMS)}, got {sorted(platforms)}"
    )


def test_canary_uses_uvx_from_pypi(verify_workflow):
    """Step-6c acceptance, relocated: a fresh runner with an empty uv cache
    can `uvx tackbox@<VERSION> lint .` and match the local dev build."""
    canary = _canary_job(verify_workflow["jobs"])
    text = _steps_text(canary["steps"])
    assert "uvx --refresh" in text, "canary must uvx-install from PyPI"
    assert "materialize_fixture.py" in text, (
        "canary must materialize the shared fixture on the fresh runner"
    )
    target_text = _steps_text(verify_workflow["jobs"]["target"]["steps"])
    assert "tackbox@" in target_text, (
        "target job must build the uvx tackbox@<ver|latest> spec"
    )


def test_canary_convergence_gate_is_the_real_command(verify_workflow):
    """A separate resolve probe proves nothing about the next request (CDN
    edges flip-flop while the index converges): the doctor loop itself is the
    gate, retrying only when the exact version or its matching platform wheel
    is not yet visible. Lint reuses the resolved tool env, so there is no second
    resolution to race."""
    canary = _canary_job(verify_workflow["jobs"])
    text = _steps_text(canary["steps"])
    assert "uv pip compile" not in text, (
        "no separate resolve probe: the doctor loop is the convergence gate"
    )
    assert "No solution found" in text and "no version of" in text, (
        "doctor must retry when the exact release is not yet visible"
    )
    assert "has no wheels with a matching platform tag" in text, (
        "doctor must retry when a partially converged release omits this platform wheel"
    )
    lint_runs = [
        str(s.get("run", ""))
        for s in canary["steps"]
        if isinstance(s, dict) and "lint" in str(s.get("name", ""))
    ]
    assert lint_runs and "--refresh" not in lint_runs[0], (
        "lint must reuse the tool env doctor resolved (no second resolution)"
    )


def test_canary_runs_after_publish_and_on_schedule(verify_workflow):
    """Ordering vs publish comes from the workflow_run trigger; the cron leg
    keeps @latest verified between releases."""
    on = _on(verify_workflow)
    wr = on.get("workflow_run") or {}
    assert "publish" in (wr.get("workflows") or []), (
        "verify-release must trigger on completion of the publish workflow"
    )
    assert "completed" in (wr.get("types") or []), (
        "verify-release workflow_run trigger must fire on completed runs"
    )
    assert "schedule" in on, "verify-release must also run on a cron schedule"
    assert "workflow_dispatch" in on, (
        "verify-release must be manually dispatchable for reruns"
    )


def test_publish_verifies_the_exact_thin_wheel_before_release(workflow):
    """The fresh resolver canary is a release dependency, not an async report."""
    jobs = workflow["jobs"]
    canary = jobs.get("verify-thin")
    assert canary is not None, "publish must contain an exact-wheel canary"
    assert canary.get("needs") == "publish-thin"
    text = _steps_text(canary.get("steps", []))
    assert "uvx --refresh" in text and "tackbox@${VERSION#v}" in text
    assert "hook-protocol" in text
    assert "has no wheels with a matching platform tag" in text, (
        "exact-wheel canary must retry a partially converged release"
    )
    assert "actions/checkout" not in text, "canary must use a fresh runner"
    release = jobs.get("github-release")
    assert release is not None and release.get("needs") == "verify-thin"


def _find_matrix_job(jobs: dict, required_platforms: set) -> dict | None:
    """Locate the matrix job whose matrix.include lists all required platforms
    and that actually invokes build_wheels.py (i.e., the wheels build).
    Distinct from the smoke matrix and the post-publish smoke matrix."""
    candidates = []
    for name, job in jobs.items():
        strategy = (job or {}).get("strategy") or {}
        matrix = strategy.get("matrix") or {}
        include = matrix.get("include") or []
        if not include or not isinstance(include, list):
            continue
        try:
            platforms = {e["platform"] for e in include}
        except (KeyError, TypeError):
            # no-report: malformed matrix entry in the scanned workflow yaml - skip it
            continue
        if platforms != required_platforms:
            continue
        text = _steps_text(job.get("steps", []))
        if "build_wheels.py" in text:
            candidates.append((name, job))
    assert len(candidates) == 1, (
        f"expected exactly one build matrix job, got {[n for n, _ in candidates]}"
    )
    return candidates[0][1]


def _find_smoke_job(jobs: dict) -> dict | None:
    for name, job in jobs.items():
        text = _steps_text((job or {}).get("steps", []))
        if "tackbox doctor" in text and "tackbox lint" in text and "uvx" not in text:
            return job
    return None


def _pypi_publish_with(job: dict) -> dict | None:
    """The `with:` args of this job's pypa/gh-action-pypi-publish step, or None
    when the job has no such step."""
    for step in (job or {}).get("steps", []):
        if not isinstance(step, dict):
            continue
        if "pypa/gh-action-pypi-publish" in str(step.get("uses", "")):
            with_args = step.get("with") or {}
            return with_args if isinstance(with_args, dict) else {}
    return None


def _pypi_publish_packages_dir(job: dict) -> str | None:
    """The packages-dir arg of the job's pypa publish step."""
    with_args = _pypi_publish_with(job)
    return with_args.get("packages-dir") if with_args is not None else None


def _publish_job(jobs: dict, packages_dir: str) -> tuple[str, dict]:
    """(name, job) of the publish job whose pypa step uploads packages_dir."""
    for name, job in jobs.items():
        if _pypi_publish_packages_dir(job) == packages_dir:
            return name, job
    raise AssertionError(f"no publish job found for {packages_dir} wheels")


def _publish_thin_job(jobs: dict) -> dict:
    return _publish_job(jobs, "thin")[1]


def _smoke_job_name(jobs: dict) -> str:
    for name, job in jobs.items():
        text = _steps_text((job or {}).get("steps", []))
        if "tackbox doctor" in text and "tackbox lint" in text and "uvx" not in text:
            return name
    raise AssertionError("no pre-publish smoke job found")


def _canary_job(jobs: dict) -> dict | None:
    for name, job in jobs.items():
        text = _steps_text((job or {}).get("steps", []))
        if "uvx --refresh" in text:
            return job
    return None


def _collect_transitive_needs(jobs: dict, root: str) -> set:
    """Follow needs: chains transitively, so a publish job depends on smoke even
    when the yaml spells the edge through another job."""
    visited = set()
    stack = [root]
    while stack:
        name = stack.pop()
        if name in visited:
            continue
        visited.add(name)
        job = jobs.get(name) or {}
        needs = job.get("needs") or []
        if isinstance(needs, str):
            needs = [needs]
        stack.extend(needs)
    visited.discard(root)
    return visited
