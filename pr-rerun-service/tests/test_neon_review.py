"""Neon uses trusted Gemini-named routing artifacts, including comment triggers."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from conftest import REPO, Remote, archive, confirm, preview
from fastapi.testclient import TestClient
from pydantic import ValidationError

from pr_rerun.api import create_app
from pr_rerun.github import GitHub
from pr_rerun.models import WorkflowRule

NEON = ".github/workflows/neon-review.yml"
RETARGET = ".github/workflows/neon-review-retarget.yml"


class NeonRemote(Remote):
    def __init__(self):
        super().__init__()
        self.runs[202].update(path=NEON, name="Neon Review")
        self.prefix = "gemini-review"
        self.expired = False
        self.artifact_attempt = 1

    def __call__(self, request):
        if request.url.path.endswith("/zip"):
            return httpx.Response(200, content=archive(self.manifest))
        response = super().__call__(request)
        if request.url.path.endswith("/artifacts"):
            data = response.json()
            run_id = request.url.path.split("/")[-2]
            for artifact in data["artifacts"]:
                artifact.update(
                    name=f"{self.prefix}-target-{run_id}-{self.artifact_attempt}",
                    expired=self.expired,
                )
            return httpx.Response(200, json=data)
        return response


@pytest.fixture
def neon_remote():
    return NeonRemote()


@pytest.fixture
def neon_client(settings, neon_remote):
    settings = settings.model_copy(
        update={
            "workflows": tuple(
                WorkflowRule(path=p, identity="neon_manifest", mode="all") for p in (NEON, RETARGET)
            )
        }
    )
    github = GitHub(REPO, "github-test-token", httpx.MockTransport(neon_remote))
    app = create_app(settings, github)
    token = app.state.service.store.issue_token(7, "alice")
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {token}"
        yield client
    github.close()


@pytest.mark.parametrize("trigger", ["pull_request_target", "issue_comment", "retarget"])
def test_neon_uses_verified_manifest_and_reruns_all(neon_client, neon_remote, trigger):
    run = neon_remote.runs[202]
    if trigger == "issue_comment":
        run.update(event="issue_comment", head_branch="main", head_repository={"id": 44})
    elif trigger == "retarget":
        run.update(path=RETARGET)
    plan = preview(neon_client)
    assert [r["run_id"] for r in plan["runs"]] == [202]
    assert plan["runs"][0]["mode"] == "all"
    assert confirm(neon_client, plan).json()["state"] == "accepted"
    assert neon_remote.writes == [f"/repos/{REPO}/actions/runs/202/rerun"]


@pytest.mark.parametrize(
    "fault",
    [
        "pr",
        "head",
        "repo",
        "base",
        "old_prefix",
        "expired",
        "future",
        "draft",
        "wrong_event",
        "comment_source",
        "comment_branch",
        "retarget_comment",
    ],
)
def test_neon_cannot_route_unverified_or_foreign_work(neon_client, neon_remote, fault):
    run = neon_remote.runs[202]
    if fault == "pr":
        neon_remote.manifest["number"] = 999
    elif fault == "head":
        neon_remote.manifest["head"] = "b" * 40
    elif fault == "repo":
        neon_remote.manifest["repository"] = "foreign/repo"
    elif fault == "base":
        neon_remote.manifest["base_ref"] = "release"
    elif fault == "old_prefix":
        neon_remote.prefix = "codex"
    elif fault == "expired":
        neon_remote.expired = True
    elif fault == "future":
        neon_remote.artifact_attempt = 2
    elif fault == "draft":
        neon_remote.pr["draft"] = True
    elif fault == "wrong_event":
        run["event"] = "workflow_dispatch"
    else:
        run.update(event="issue_comment", head_branch="main", head_repository={"id": 44})
        if fault == "comment_source":
            run["head_repository"]["id"] = 88
        elif fault == "comment_branch":
            run["head_branch"] = "feature"
        else:
            run["path"] = RETARGET
    result = neon_client.post("/api/reruns/preview", json={"pr": 123})
    assert result.status_code == 200
    assert not result.json()["eligible"]
    assert not neon_remote.writes


@pytest.mark.parametrize("path", [NEON, RETARGET])
def test_newer_review_success_suppresses_failed_other_trigger(neon_client, neon_remote, path):
    old = neon_remote.runs[202]
    old["created_at"] = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    newest = neon_remote.run(203, "neon-review")
    newest.update(path=path, conclusion="success", run_number=1)
    if path == NEON:
        newest.update(event="issue_comment", head_branch="main", head_repository={"id": 44})
    neon_remote.runs[203] = newest
    neon_remote.linked.append(203)
    result = neon_client.post("/api/reruns/preview", json={"pr": 123})
    assert not result.json()["eligible"]
    assert not neon_remote.writes


def test_neon_requires_explicit_path_and_all_mode():
    with pytest.raises(ValidationError):
        WorkflowRule(path=NEON, identity="neon_manifest", mode="failed")
    with pytest.raises(ValidationError):
        WorkflowRule(path=".github/workflows/maintenance.yml", identity="neon_manifest", mode="all")


def test_neon_confirmation_rechecks_manifest(neon_client, neon_remote):
    plan = preview(neon_client)
    neon_remote.manifest["head"] = "b" * 40
    assert confirm(neon_client, plan).json()["state"] == "rejected"
    assert not neon_remote.writes
