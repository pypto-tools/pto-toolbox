"""Build plans from current PR checks and independently verifiable run identities."""

import logging
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase

from pr_rerun.full_ci import NATIVE_FULL_PATH, full_target, native_full_target, run_order
from pr_rerun.github import GitHub
from pr_rerun.models import (
    Plan,
    Principal,
    PullRequest,
    RunPlan,
    ServiceError,
    Settings,
    UpstreamError,
    WorkflowRule,
    positive_id,
)

FAILURES = {"failure", "timed_out"}
# Require retryable jobs in the latest completed run, including cancellation.
RERUN_CONCLUSIONS = FAILURES | {"cancelled"}
LOOKUP_WORKERS = 4
LOG = logging.getLogger("pr_rerun.performance")


class Planner:
    def __init__(
        self,
        github: GitHub,
        settings: Settings,
        authorize: Callable[[Principal], None] | None = None,
        authorize_pr: Callable[[Principal, int], None] | None = None,
    ) -> None:
        self.authorize = authorize
        self.authorize_pr = authorize_pr
        self.github = github
        self.settings = settings
        self.rules = {rule.path: rule for rule in settings.workflows}
        self.full_paths = sorted(
            rule.path for rule in settings.workflows if rule.identity == "pypto_ci"
        )

    def pull(self, principal: Principal, number: int) -> PullRequest:
        if self.authorize is not None:
            self.authorize(principal)
        pr = self.github.pull(number)
        author_id = positive_id(pr["user"]["id"])
        if self.authorize_pr is not None:
            self.authorize_pr(principal, author_id)
        elif author_id != principal.github_id:
            raise ServiceError(403, "You may rerun only PRs that you authored.")
        if (
            pr["number"] != number
            or pr["state"] != "open"
            or pr["base"]["repo"]["full_name"].lower() != self.settings.repository.lower()
        ):
            raise ServiceError(409, "An open PR in the configured repository is required.")
        if (
            self.settings.repository_id is not None
            and pr["base"]["repo"]["id"] != self.settings.repository_id
        ):
            raise ServiceError(403, "Repository identity does not match enrollment.")
        if pr["draft"] and not self.settings.allow_drafts:
            raise ServiceError(403, "Draft PRs are disabled by repository policy.")
        if self.settings.base_branches and not any(
            fnmatchcase(pr["base"]["ref"], pattern) for pattern in self.settings.base_branches
        ):
            raise ServiceError(403, "Target branch is not allowed by repository policy.")
        if pr["head"]["repo"] is None:
            raise ServiceError(409, "The PR source repository no longer exists.")
        base_sha = pr["base"].get("sha") if self.full_paths else None
        merge_sha = None
        if self.full_paths and pr["base"]["ref"] == "main":
            # REST base.sha can lag behind the GitHub-generated PR merge ref.
            # Derive the tested base from that ref only after proving its second
            # parent is this PR's current head. Never guess from a run's title.
            base_sha = None
            merge_sha = self.github.merge_ref(number)
            if merge_sha is not None:
                merge = self.github.merge_commit(merge_sha)
                parents = merge.get("parents")
                if (
                    merge.get("sha") == merge_sha
                    and isinstance(parents, list)
                    and len(parents) == 2
                    and all(isinstance(parent, dict) for parent in parents)
                    and parents[1].get("sha") == pr["head"]["sha"]
                    and isinstance(parents[0].get("sha"), str)
                    and re.fullmatch(r"[0-9a-f]{40}", parents[0]["sha"])
                ):
                    base_sha = parents[0]["sha"]
        return PullRequest(
            repository_id=positive_id(pr["base"]["repo"]["id"]),
            number=number,
            node_id=pr["node_id"],
            title=pr["title"],
            author_id=author_id,
            author=pr["user"]["login"],
            head_sha=pr["head"]["sha"],
            head_repository_id=positive_id(pr["head"]["repo"]["id"]),
            head_ref=pr["head"]["ref"],
            base_ref=pr["base"]["ref"],
            base_sha=base_sha,
            merge_sha=merge_sha,
            mergeable=pr.get("mergeable") if NATIVE_FULL_PATH in self.full_paths else None,
            draft=pr["draft"],
            url=f"https://github.com/{self.settings.repository}/pull/{number}",
        )

    def matches(
        self,
        run: dict,
        pr: PullRequest,
        rule: WorkflowRule,
        *,
        branch_lookup: Callable[[str], list[dict]] | None = None,
    ) -> bool:
        if (
            run["repository"]["id"] != pr.repository_id
            or run["repository"]["full_name"].lower() != self.settings.repository.lower()
            or run["path"].split("@", 1)[0] != rule.path
        ):
            return False
        if rule.identity in {"codex_manifest", "neon_manifest"}:
            # This trusted base-workflow artifact is needed because fork
            # pull_request_target runs can omit their PR association entirely.
            neon = rule.identity == "neon_manifest"
            if run["event"] != "pull_request_target" and not (
                neon
                and rule.path == ".github/workflows/neon-review.yml"
                and run["event"] == "issue_comment"
                and run.get("head_branch") == "main"
                and (run.get("head_repository") or {}).get("id") == pr.repository_id
            ):
                return False
            manifest = self.github.codex_identity(
                run["id"], run["run_attempt"], prefix="gemini-review" if neon else "codex"
            )
            return manifest is not None and all(
                manifest.get(key) == value
                for key, value in {
                    "repository": self.settings.repository,
                    "number": pr.number,
                    "head": pr.head_sha,
                    "base_ref": pr.base_ref,
                }.items()
            )
        if rule.identity == "pypto_ci":
            if run["event"] == "workflow_dispatch":
                if (
                    full_target(run) != (pr.number, pr.head_sha, pr.base_sha)
                    or pr.base_ref != "main"
                    or not pr.base_sha
                    or not pr.merge_sha
                    or run.get("head_branch") != "main"
                    or (run.get("head_repository") or {}).get("id") != pr.repository_id
                ):
                    return False
                workflow = self.github.full_workflow(rule.path)
                if (
                    workflow.get("id") != run.get("workflow_id")
                    or workflow.get("path") != rule.path
                    or workflow.get("state") != "active"
                ):
                    return False
                # The trusted controller validates the immutable dispatch merge
                # before any tests. Revalidate today's merge too: failed-job
                # reruns can reuse a successful `changes` job from attempt 1.
                merge = self.github.merge_commit(pr.merge_sha)
                return merge.get("sha") == pr.merge_sha and [
                    parent.get("sha") for parent in merge.get("parents", [])
                ] == [pr.base_sha, pr.head_sha]
            if rule.path == NATIVE_FULL_PATH:
                if not self.native_full_matches(run, pr):
                    return False
            elif rule.path != ".github/workflows/ci.yml":
                return False
        if run["event"] != "pull_request":
            return False
        links = run.get("pull_requests")
        if not isinstance(links, list):
            return False
        if links:
            # An explicit link to another PR must never be overridden by fallback.
            return any(
                link["number"] == pr.number
                and link["head"]["sha"] == pr.head_sha
                and link["head"]["repo"]["id"] == pr.head_repository_id
                and link["base"]["repo"]["id"] == pr.repository_id
                and link["base"]["ref"] == pr.base_ref
                for link in links
            )
        head_repository = run.get("head_repository")
        if (
            not isinstance(head_repository, dict)
            or head_repository.get("id") != pr.head_repository_id
            or run.get("head_branch") != pr.head_ref
            or run.get("head_sha") != pr.head_sha
        ):
            return False
        # SHA/ref alone is insufficient. The same source repository and branch
        # must have exactly one PR in this target, including all closed/merged
        # history. Reused branches and multiple target branches remain ambiguous.
        candidates = [
            candidate
            for candidate in (branch_lookup or self.github.head_pull_requests)(pr.head_ref)
            if candidate["headRepository"] is not None
            and candidate["headRepository"]["databaseId"] == pr.head_repository_id
        ]
        if len(candidates) != 1:
            return False
        candidate = candidates[0]
        if (
            candidate["number"] != pr.number
            or candidate["state"] != "OPEN"
            or candidate["headRefOid"] != pr.head_sha
            or candidate["baseRefName"] != pr.base_ref
            or candidate["baseRepository"]["databaseId"] != pr.repository_id
        ):
            return False
        try:
            pr_created = datetime.fromisoformat(candidate["createdAt"].replace("Z", "+00:00"))
            run_created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
            if pr_created.tzinfo is None or run_created.tzinfo is None:
                raise ValueError("Missing timezone")
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise UpstreamError("Invalid PR/run identity timestamp.") from error
        return pr_created <= run_created

    def native_full_matches(self, run: dict, pr: PullRequest) -> bool:
        """Verify an already admitted native Full CI snapshot, never start one."""
        target = native_full_target(run)
        if (
            target is None
            or target[:2] != (pr.number, pr.head_sha)
            or pr.base_ref != "main"
            or pr.mergeable is not True
            or run.get("event") != "pull_request"
            or run.get("head_sha") != pr.head_sha
            or run.get("head_branch") != pr.head_ref
            or (run.get("head_repository") or {}).get("id") != pr.head_repository_id
            or positive_id(run["run_attempt"]) < 2
        ):
            return False
        workflow = self.github.full_workflow(NATIVE_FULL_PATH)
        if (
            workflow.get("id") != run.get("workflow_id")
            or workflow.get("path") != NATIVE_FULL_PATH
            or workflow.get("state") != "active"
        ):
            return False
        # GitHub independently records which reusable workflow revision ran.
        merge_sha = target[2]
        references = run.get("referenced_workflows")
        if not isinstance(references, list) or not any(
            isinstance(value, dict)
            and value.get("path", "").split("@", 1)[0]
            == f"{self.settings.repository}/.github/workflows/ci-full.yml"
            and value.get("sha") == merge_sha
            and value.get("ref") == f"refs/pull/{pr.number}/merge"
            for value in references
        ):
            return False
        merge = self.github.merge_commit(merge_sha)
        parents = merge.get("parents")
        if (
            merge.get("sha") != merge_sha
            or not isinstance(parents, list)
            or len(parents) != 2
            or not all(isinstance(parent, dict) for parent in parents)
            or parents[1].get("sha") != pr.head_sha
            or not isinstance(parents[0].get("sha"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", parents[0]["sha"])
        ):
            return False
        # Native reruns retain the original merge, even when the live merge ref
        # advances. Match the controller's ten-commit freshness policy instead
        # of requiring the current merge ref to equal that immutable snapshot.
        base, main = parents[0]["sha"], self.github.main_sha()
        behind = self.github.compare(main, pr.head_sha).get("behind_by")
        if type(behind) is not int or not 0 <= behind <= 10:
            return False
        if base != main:
            comparison = self.github.compare(base, main)
            ahead = comparison.get("ahead_by")
            if (
                (comparison.get("merge_base_commit") or {}).get("sha") != base
                or type(ahead) is not int
                or not 0 <= ahead <= 10
            ):
                return False
        return self.github.full_binding(pr.head_sha, run["id"], run["run_attempt"])

    def build(self, principal: Principal, number: int) -> Plan:
        started = time.monotonic()
        pr = self.pull(principal, number)
        latest: dict[tuple[str, str], dict] = {}
        skipped = []
        # Only this build shares branch history. Confirmation and the final
        # per-run check must obtain new evidence rather than reuse preview data.
        branch_cache: dict[str, list[dict]] = {}
        branch_lock = threading.Lock()
        full = (
            self.github.latest_full_run(self.full_paths, number, pr.head_sha)
            if self.full_paths
            else None
        )

        def branch_history(head: str) -> list[dict]:
            with branch_lock:
                if head not in branch_cache:
                    branch_cache[head] = self.github.head_pull_requests(head)
                return branch_cache[head]

        def inspect(run_id: int) -> tuple[dict, str | None]:
            run = self.github.run(run_id)
            if positive_id(run["id"]) != run_id:
                raise UpstreamError("GitHub returned a different workflow run.")
            path = run["path"].split("@", 1)[0]
            rule = self.rules.get(path)
            if rule is None:
                return run, f"Run {run_id}: workflow is not allowed."
            if rule.identity == "pypto_ci" and (
                run["event"] == "workflow_dispatch" or path == NATIVE_FULL_PATH
            ):
                if full is None or run_id != full["id"]:
                    return run, f"Run {run_id}: superseded Full CI request."
            if not self.matches(run, pr, rule, branch_lookup=branch_history):
                if rule.identity == "pypto_ci" and path == NATIVE_FULL_PATH:
                    return (
                        run,
                        f"Run {run_id}: native Full CI has no verified current /ci full request "
                        "or eligible snapshot; use /ci full on the current PR.",
                    )
                if rule.identity == "pypto_ci" and run["event"] == "workflow_dispatch":
                    return (
                        run,
                        f"Run {run_id}: Full CI target is stale or unverified; "
                        "request /ci full on the current PR.",
                    )
                return run, f"Run {run_id}: PR ownership could not be verified."
            return run, None

        run_ids = self.github.checked_runs(number, pr.head_sha)
        if full is not None and full["id"] not in run_ids:
            run_ids.append(positive_id(full["id"]))
        executor = ThreadPoolExecutor(max_workers=LOOKUP_WORKERS)
        try:
            # map preserves input order, including deterministic exclusions and
            # selection when GitHub responses complete in a different order.
            for run, reason in executor.map(inspect, run_ids):
                if reason is not None:
                    skipped.append(reason)
                    continue
                path = run["path"].split("@", 1)[0]
                # Choose the newest run BEFORE filtering by failure. An older failed
                # run must not be resurrected after a new success or active run.
                # Neon comments and PR events share one review identity. A newer
                # successful review must suppress an older failed trigger.
                neon = self.rules[path].identity == "neon_manifest"
                key = ("neon", "review") if neon else (path, run["event"])
                if key not in latest or (
                    run_order(run) > run_order(latest[key])
                    if neon
                    else run["run_number"] > latest[key]["run_number"]
                ):
                    latest[key] = run
        finally:
            executor.shutdown(wait=True, cancel_futures=True)
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        selected = []
        for _key, run in sorted(latest.items()):
            path = run["path"].split("@", 1)[0]
            run_id, attempt = positive_id(run["id"]), positive_id(run["run_attempt"])
            created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
            if created.tzinfo is None:
                raise UpstreamError("GitHub returned a timestamp without a timezone.")
            if created <= cutoff:
                skipped.append(f"Run {run_id}: outside GitHub's 30-day rerun window.")
                continue
            if run["status"] != "completed" or run["conclusion"] not in RERUN_CONCLUSIONS:
                skipped.append(f"Run {run_id}: {run['status']} / {run['conclusion'] or 'pending'}.")
                continue
            if self.rules[path].identity in {"codex_manifest", "neon_manifest"} and pr.draft:
                skipped.append(f"Run {run_id}: AI review does not run for draft PRs.")
                continue
            jobs = self.github.jobs(run_id, attempt)
            failed = tuple(sorted(job["name"] for job in jobs if job["conclusion"] in FAILURES))
            cancelled = tuple(
                sorted(job["name"] for job in jobs if job["conclusion"] == "cancelled")
            )
            if not failed and not cancelled:
                skipped.append(f"Run {run_id}: no failed or cancelled jobs were found.")
                continue
            selected.append(
                RunPlan(
                    run_id=run_id,
                    attempt=attempt,
                    workflow_id=positive_id(run["workflow_id"]),
                    workflow=path,
                    name=run["name"],
                    mode=self.rules[path].mode,
                    failed_jobs=failed,
                    cancelled_jobs=cancelled,
                    url=f"https://github.com/{self.settings.repository}/actions/runs/{run_id}",
                )
            )
        if self.pull(principal, number) != pr:
            raise ServiceError(409, "PR changed during lookup; request another preview.")
        LOG.info(
            "Plan verified repository=%s pr=%d checked_runs=%d "
            "eligible_runs=%d elapsed_seconds=%.2f",
            self.settings.repository,
            number,
            len(run_ids),
            len(selected),
            time.monotonic() - started,
        )
        return Plan(
            policy_revision=self.settings.policy_revision,
            repository=self.settings.repository,
            pr=pr,
            runs=tuple(selected),
            skipped=tuple(skipped),
        )

    def validate_run(self, principal: Principal, plan: Plan, run: RunPlan) -> None:
        """Check again immediately before each write, without choosing a replacement run."""
        if self.pull(principal, plan.pr.number) != plan.pr:
            raise ServiceError(409, "PR changed after confirmation.")
        current = self.github.run(run.run_id)
        rule = self.rules.get(run.workflow)
        if (
            rule is not None
            and rule.identity == "pypto_ci"
            and (current["event"] == "workflow_dispatch" or run.workflow == NATIVE_FULL_PATH)
        ):
            latest = self.github.latest_full_run(self.full_paths, plan.pr.number, plan.pr.head_sha)
            if latest is None or latest["id"] != run.run_id:
                raise ServiceError(409, "Full CI request was superseded after confirmation.")
        if (
            rule is None
            or rule.mode != run.mode
            or current["id"] != run.run_id
            or current["workflow_id"] != run.workflow_id
            or current["run_attempt"] != run.attempt
            or current["status"] != "completed"
            or current["conclusion"] not in RERUN_CONCLUSIONS
            or not self.matches(current, plan.pr, rule)
        ):
            raise ServiceError(409, "Workflow state changed after confirmation.")
        jobs = self.github.jobs(run.run_id, run.attempt)
        failed = tuple(sorted(job["name"] for job in jobs if job["conclusion"] in FAILURES))
        cancelled = tuple(sorted(job["name"] for job in jobs if job["conclusion"] == "cancelled"))
        if (
            not (failed or cancelled)
            or failed != run.failed_jobs
            or cancelled != run.cancelled_jobs
        ):
            raise ServiceError(409, "Failed or cancelled jobs changed after confirmation.")
        if rule.identity == "pypto_ci" and self.pull(principal, plan.pr.number) != plan.pr:
            raise ServiceError(409, "PR changed during final Full CI validation.")
        if run.workflow == NATIVE_FULL_PATH and not self.native_full_matches(current, plan.pr):
            raise ServiceError(409, "Full CI admission or snapshot changed before submission.")
