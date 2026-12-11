"""Native PR Full CI must preserve the admitted run and immutable merge snapshot."""

import copy
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from conftest import HEAD, REPO, confirm, preview
from fastapi.testclient import TestClient
from test_full_ci import BASE, FULL, LEGACY, MAIN, MERGE, FullRemote, selected

from pr_rerun.api import create_app
from pr_rerun.full_ci import NATIVE_FULL_PATH, native_full_target
from pr_rerun.github import FULL_BINDING_QUERY, GitHub
from pr_rerun.models import UpstreamError, WorkflowRule

REFRESHED = "e" * 40


class NativeRemote(FullRemote):
    def __init__(self):
        super().__init__()
        del self.runs[303]
        self.pr["mergeable"] = True
        self.workflows[NATIVE_FULL_PATH] = {"id": 55, "path": NATIVE_FULL_PATH, "state": "active"}
        self.behind = 2
        self.base_ahead = 2
        self.ancestor = BASE
        self.binding = {
            "context": "ci/full",
            "creator": {"__typename": "Bot", "login": "github-actions"},
            "targetUrl": f"https://github.com/{REPO}/actions/runs/505/attempts/2",
        }
        self.binding_fault: str | None = None
        self.hook = None
        self.add_native(505)

    def add_native(self, run_id, age=30, **updates):
        run = self.run(run_id, "ci")
        run.update(
            path=NATIVE_FULL_PATH,
            workflow_id=55,
            name="CI Full PR",
            run_attempt=2,
            display_title=f"CI full PR #123 @{HEAD} merge:{MERGE}",
            created_at=(datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat(),
            referenced_workflows=[
                {"path": f"{REPO}/{FULL}@{MERGE}", "sha": MERGE, "ref": "refs/pull/123/merge"}
            ],
        )
        run.update(updates)
        self.runs[run_id] = run
        return run

    def __call__(self, request):
        if self.hook:
            self.hook(request)
        path = request.url.path
        if path == "/graphql" and json.loads(request.content)["query"] == FULL_BINDING_QUERY:
            if self.binding_fault == "errors":
                return httpx.Response(200, json={"errors": [{"message": "denied"}]})
            contexts = [] if self.binding is None else [self.binding]
            if self.binding_fault == "duplicate":
                contexts *= 2
            return httpx.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            "object": {
                                "oid": MAIN if self.binding_fault == "head" else HEAD,
                                "status": {"contexts": copy.deepcopy(contexts)},
                            }
                        }
                    }
                },
            )
        if path == f"/repos/{REPO}/git/ref/heads/main":
            return httpx.Response(
                200, json={"ref": "refs/heads/main", "object": {"sha": MAIN, "type": "commit"}}
            )
        if path == f"/repos/{REPO}/compare/{MAIN}...{HEAD}":
            return httpx.Response(200, json={"behind_by": self.behind})
        if path == f"/repos/{REPO}/compare/{BASE}...{MAIN}":
            return httpx.Response(
                200, json={"ahead_by": self.base_ahead, "merge_base_commit": {"sha": self.ancestor}}
            )
        if path == f"/repos/{REPO}/git/commits/{REFRESHED}":
            return httpx.Response(
                200, json={"sha": REFRESHED, "parents": [{"sha": MAIN}, {"sha": HEAD}]}
            )
        if path == f"/repos/{REPO}/actions/workflows/ci-full-pr.yml/runs":
            assert request.url.params["event"] == "pull_request"
            assert request.url.params["head_sha"] == HEAD
            assert "branch" not in request.url.params
            runs = [r for r in self.runs.values() if r["path"] == NATIVE_FULL_PATH]
            return httpx.Response(
                200, json={"total_count": len(runs), "workflow_runs": copy.deepcopy(runs)}
            )
        return super().__call__(request)


@pytest.fixture
def native_remote():
    return NativeRemote()


@pytest.fixture
def native_client(settings, native_remote):
    settings = settings.model_copy(
        update={
            "workflows": tuple(
                WorkflowRule(path=p, identity="pypto_ci") for p in (LEGACY, FULL, NATIVE_FULL_PATH)
            )
        }
    )
    github = GitHub(REPO, "github-test-token", httpx.MockTransport(native_remote))
    app = create_app(settings, github)
    token = app.state.service.store.issue_token(7, "alice")
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {token}"
        yield client
    github.close()


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
@pytest.mark.parametrize("fork", [False, True])
def test_native_failed_or_cancelled_run_is_discovered_and_rerun_failed(
    native_client, native_remote, conclusion, fork
):
    native_remote.runs[505]["conclusion"] = conclusion
    native_remote.job_overrides[505] = [{"name": "full / unit-tests", "conclusion": conclusion}]
    if fork:
        native_remote.runs[505]["pull_requests"] = []
    plan = preview(native_client)
    assert {r["run_id"] for r in plan["runs"]} == {101, 505}
    assert not native_remote.writes
    assert confirm(native_client, plan).json()["state"] == "accepted"
    assert native_remote.writes == [
        f"/repos/{REPO}/actions/runs/505/rerun-failed-jobs",
        f"/repos/{REPO}/actions/runs/101/rerun-failed-jobs",
    ]


def test_refreshed_current_merge_does_not_invalidate_admitted_snapshot(
    native_client, native_remote
):
    native_remote.ref_sha = REFRESHED
    plan = preview(native_client)
    assert plan["pr"]["merge_sha"] == REFRESHED
    assert 505 in {r["run_id"] for r in plan["runs"]}
    assert confirm(native_client, plan).json()["state"] == "accepted"


@pytest.mark.parametrize(
    "fault",
    [
        "first_attempt",
        "missing_binding",
        "wrong_run",
        "future_attempt",
        "first_binding",
        "human_writer",
        "foreign_bot",
        "duplicate_binding",
        "wrong_head",
        "wrong_branch",
        "wrong_source",
        "foreign_pr",
        "missing_reference",
        "wrong_reference_sha",
        "wrong_reference_ref",
        "wrong_workflow",
        "disabled_workflow",
        "wrong_merge_head",
        "head_stale",
        "base_stale",
        "rewritten_base",
        "negative_behind",
        "boolean_behind",
        "invalid_ahead",
        "malformed_title",
        "conflicts",
        "merge_pending",
    ],
)
def test_unadmitted_untrusted_or_stale_native_run_is_excluded(native_client, native_remote, fault):
    run = native_remote.runs[505]
    if fault == "first_attempt":
        run["run_attempt"] = 1
    elif fault == "missing_binding":
        native_remote.binding = None
    elif fault in {"wrong_run", "future_attempt", "first_binding"}:
        ending = {
            "wrong_run": "999/attempts/2",
            "future_attempt": "505/attempts/3",
            "first_binding": "505/attempts/1",
        }[fault]
        native_remote.binding["targetUrl"] = f"https://github.com/{REPO}/actions/runs/{ending}"
    elif fault == "human_writer":
        native_remote.binding["creator"]["__typename"] = "User"
    elif fault == "foreign_bot":
        native_remote.binding["creator"]["login"] = "another-bot"
    elif fault == "duplicate_binding":
        native_remote.binding_fault = "duplicate"
    elif fault == "wrong_head":
        run["head_sha"] = MAIN
    elif fault == "wrong_branch":
        run["head_branch"] = "other"
    elif fault == "wrong_source":
        run["head_repository"]["id"] = 999
    elif fault == "foreign_pr":
        run["pull_requests"][0]["number"] = 999
    elif fault == "missing_reference":
        run["referenced_workflows"] = []
    elif fault == "wrong_reference_sha":
        run["referenced_workflows"][0]["sha"] = MAIN
    elif fault == "wrong_reference_ref":
        run["referenced_workflows"][0]["ref"] = "refs/heads/main"
    elif fault == "wrong_workflow":
        run["workflow_id"] = 999
    elif fault == "disabled_workflow":
        native_remote.workflows[NATIVE_FULL_PATH]["state"] = "disabled_manually"
    elif fault == "wrong_merge_head":
        native_remote.commit["parents"][1]["sha"] = MAIN
    elif fault == "head_stale":
        native_remote.behind = 11
    elif fault == "base_stale":
        native_remote.base_ahead = 11
    elif fault == "rewritten_base":
        native_remote.ancestor = MAIN
    elif fault == "negative_behind":
        native_remote.behind = -1
    elif fault == "boolean_behind":
        native_remote.behind = True
    elif fault == "invalid_ahead":
        native_remote.base_ahead = "2"
    elif fault == "malformed_title":
        run["display_title"] += " request:1-1"
    elif fault == "conflicts":
        native_remote.pr["mergeable"] = False
    elif fault == "merge_pending":
        native_remote.pr["mergeable"] = None
    native_remote.linked.append(505)
    assert selected(native_client) == [101]
    assert not native_remote.writes


@pytest.mark.parametrize("fault", ["head", "errors"])
def test_binding_lookup_failure_aborts_preview(native_client, native_remote, fault):
    native_remote.binding_fault = fault
    assert native_client.post("/api/reruns/preview", json={"pr": 123}).status_code == 502
    assert not native_remote.writes


@pytest.mark.parametrize("state,conclusion", [("completed", "success"), ("in_progress", None)])
def test_newer_native_run_suppresses_old_native_and_dispatch_failures(
    native_client, native_remote, state, conclusion
):
    native_remote.add_full(303, age=120)
    native_remote.add_native(506, age=10, status=state, conclusion=conclusion)
    native_remote.binding["targetUrl"] = f"https://github.com/{REPO}/actions/runs/506/attempts/2"
    native_remote.linked += [303, 505]
    assert selected(native_client) == [101]


@pytest.mark.parametrize("stage", ["confirmation", "final"])
def test_changed_binding_prevents_submission(native_client, native_remote, stage):
    plan = preview(native_client)
    if stage == "confirmation":
        native_remote.binding = None
    else:
        calls = 0

        def mutate(request):
            nonlocal calls
            if request.url.path.endswith("/attempts/2/jobs"):
                calls += 1
                if calls == 2:  # rebuild, then final per-run validation
                    native_remote.binding = None

        native_remote.hook = mutate
    assert confirm(native_client, plan).json()["state"] == "rejected"
    assert not native_remote.writes


def test_foreign_author_cannot_query_native_ci(native_client, native_remote):
    native_remote.pr["user"]["id"] = 999
    assert native_client.post("/api/reruns/preview", json={"pr": 123}).status_code == 403
    assert not native_remote.full_calls


@pytest.mark.parametrize("suffix", ["\n", " request:1-1", " extra"])
def test_native_title_is_exact(suffix):
    title = f"CI full PR #123 @{HEAD} merge:{MERGE}"
    assert native_full_target({"display_title": title}) == (123, HEAD, MERGE)
    assert native_full_target({"display_title": title + suffix}) is None


def test_binding_query_remains_read_only():
    remote = NativeRemote()
    github = GitHub(REPO, "github-test-token", httpx.MockTransport(remote))
    try:
        assert github.full_binding(HEAD, 505, 2)
        remote.binding_fault = "errors"
        with pytest.raises(UpstreamError):
            github.full_binding(HEAD, 505, 2)
    finally:
        github.close()
