"""Contract tests for the two KWS delivery health workflows.

Staging is reachable only on the LAN, so its probe runs on the homelab
self-hosted runner. Production's probe stays on a GitHub-hosted runner, in a
separate workflow file, so that its alert never waits on a homelab machine: an
``alert`` job that ``needs:`` a job still queued for an offline runner does not
run, and the homelab being down is exactly when production must still be able
to file its issue.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

WORKFLOWS_DIR = Path(__file__).resolve().parents[2] / ".github" / "workflows"
PRODUCTION = WORKFLOWS_DIR / "kws-delivery-health.yml"
STAGING = WORKFLOWS_DIR / "kws-delivery-health-staging.yml"
BASH = shutil.which("bash") or "/bin/bash"


def _load(path: Path) -> dict[str, Any]:
    """Parse a workflow file.

    Args:
        path: Workflow YAML file.

    Returns:
        The parsed mapping.
    """
    loaded: Any = YAML(typ="safe").load(path.read_text(encoding="utf-8"))
    return loaded


def test_the_production_workflow_never_waits_on_the_homelab_runner() -> None:
    """Every production job is GitHub-hosted and only production is probed."""
    jobs = _load(PRODUCTION)["jobs"]

    assert {job["runs-on"] for job in jobs.values()} == {"ubuntu-latest"}
    matrix = jobs["probe"]["strategy"]["matrix"]["include"]
    assert [entry["tier"] for entry in matrix] == ["production"]


def test_only_the_unprivileged_probe_runs_on_the_homelab_runner() -> None:
    """The self-hosted job holds no token permission and no PR trigger."""
    workflow = _load(STAGING)
    jobs = workflow["jobs"]

    assert set(workflow["on"]) == {"schedule", "workflow_dispatch"}
    assert jobs["probe"]["runs-on"] == ["self-hosted", "linux", "cyo-staging"]
    assert jobs["probe"]["permissions"] == {}
    assert jobs["alert"]["runs-on"] == "ubuntu-latest"
    assert jobs["resolve"]["runs-on"] == "ubuntu-latest"


def test_a_probe_no_runner_picks_up_still_alerts() -> None:
    """GitHub ends a job queued for 24h; neither outcome may be silent.

    ``cancel-in-progress`` must stay false, or the next scheduled run (6h
    later) cancels the queued one long before the 24h limit and nothing alerts.
    """
    workflow = _load(STAGING)

    assert workflow["concurrency"]["cancel-in-progress"] is False
    condition = workflow["jobs"]["alert"]["if"]
    assert "always()" in condition
    assert "needs.probe.result == 'failure'" in condition
    assert "needs.probe.result == 'cancelled'" in condition


@pytest.mark.parametrize(
    ("body", "curl_exit", "expected_exit", "expected_state"),
    [
        ('{"checks":{"kws_verification":{"state":"ok"}}}', 0, 0, "ok"),
        (
            '{"checks":{"kws_verification":{"state":"unconfigured"}}}',
            0,
            0,
            "unconfigured",
        ),
        ('{"checks":{"kws_verification":{"state":"degraded"}}}', 0, 1, "degraded"),
        ('{"checks":{"kws_verification":{"state":"unknown"}}}', 0, 1, "unknown"),
        ('{"checks":{}}', 0, 1, "missing"),
        ('{"checks":{"kws_verification":{"state":"surprise"}}}', 0, 1, "surprise"),
        ("", 22, 1, "unreachable"),
        # A 200 that is not a readiness answer must still name its outcome.
        ("<html>sign in</html>", 0, 1, "unparseable"),
        ("", 0, 1, "unparseable"),
        ("[]", 0, 1, "unparseable"),
    ],
)
def test_the_staging_probe_classifies_each_readiness_answer(
    tmp_path: Path,
    body: str,
    curl_exit: int,
    expected_exit: int,
    expected_state: str,
) -> None:
    """The probe script records the state and fails on anything not healthy.

    Args:
        tmp_path: Scratch directory for the fake ``curl`` and the output file.
        body: Readiness response the fake ``curl`` prints.
        curl_exit: Exit status of the fake ``curl``.
        expected_exit: Exit status the probe script must end with.
        expected_state: State the script must publish as a job output.
    """
    script = _load(STAGING)["jobs"]["probe"]["steps"][0]["run"]
    fake_curl = tmp_path / "curl"
    fake_curl.write_text(f"#!/bin/sh\nprintf '%s' '{body}'\nexit {curl_exit}\n")
    fake_curl.chmod(fake_curl.stat().st_mode | stat.S_IXUSR)
    output = tmp_path / "github_output"

    result = subprocess.run(
        [BASH, "-c", script],
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "BASE_URL": "https://staging.example.test",
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == expected_exit, result.stdout + result.stderr
    assert f"state={expected_state}\n" in output.read_text(encoding="utf-8")


def test_an_absent_staging_url_is_not_a_measurement(tmp_path: Path) -> None:
    """With no URL the probe passes, but the issue must stay open.

    Args:
        tmp_path: Scratch directory for the output file.
    """
    workflow = _load(STAGING)
    script = workflow["jobs"]["probe"]["steps"][0]["run"]
    output = tmp_path / "github_output"

    result = subprocess.run(
        [BASH, "-c", script],
        env={
            "PATH": os.environ["PATH"],
            "BASE_URL": "",
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "state=no-base-url\n" in output.read_text(encoding="utf-8")
    condition = workflow["jobs"]["resolve"]["if"]
    assert "no-base-url" not in condition
    assert "needs.probe.outputs.state == 'ok'" in condition
    assert "needs.probe.outputs.state == 'unconfigured'" in condition
