"""Fixed GitHub operations with no generic public write or URL proxy."""

import io
import json
import re
import zipfile
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from pr_rerun.full_ci import (
    FULL_PATHS,
    NATIVE_FULL_PATH,
    full_target,
    native_full_target,
    run_order,
)
from pr_rerun.models import Mode, ServiceError, UpstreamError, positive_id

API = "https://api.github.com"
MAX_BYTES = 8 * 1024 * 1024
MAX_PAGES = 100
# Fixed read-only queries are the only permitted POSTs besides the rerun operations.
CHECK_QUERY = """
query Checks($owner: String!, $repo: String!, $pr: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr) {
      headRefOid
      commits(last: 1) {
        nodes {
          commit {
            oid
            statusCheckRollup {
              contexts(first: 100, after: $cursor) {
                nodes {
                  __typename
                  ... on CheckRun { checkSuite { workflowRun { resourcePath } } }
                }
                pageInfo { hasNextPage endCursor }
              }
            }
          }
        }
      }
    }
  }
}
"""

# Fork workflow runs can omit their PR links. Query the full branch history,
# including closed/merged PRs, rather than guessing from a shared commit SHA.
HEAD_PULLS_QUERY = """
query HeadPulls($owner: String!, $repo: String!, $head: String!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    nameWithOwner
    pullRequests(headRefName: $head, states: [OPEN, CLOSED, MERGED], first: 100, after: $cursor) {
      nodes {
        number
        state
        headRefName
        headRefOid
        baseRefName
        createdAt
        headRepository { databaseId }
        baseRepository { databaseId }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

# Status.contexts returns the current value per context, not an older matching
# history entry. GraphQL uses Bot.login == "github-actions" (REST adds [bot]).
FULL_BINDING_QUERY = """
query FullBinding($owner: String!, $repo: String!, $head: String!) {
  repository(owner: $owner, name: $repo) {
    object(expression: $head) {
      ... on Commit {
        oid
        status { contexts { context targetUrl creator { __typename login } } }
      }
    }
  }
}
"""


class GitHub:
    def __init__(
        self, repository: str, token: str, transport: httpx.BaseTransport | None = None
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repository):
            raise ValueError("Invalid repository")
        if not token:
            raise ValueError("A GitHub token is required")
        self.repository = repository
        self.prefix = f"/repos/{repository}"
        self._token = token
        self.before_write: Callable[[], None] | None = None
        # No implicit retries, redirect following, ambient netrc credentials, or
        # credentialed client defaults that could reach artifact storage.
        self._client = httpx.Client(
            timeout=30, follow_redirects=False, trust_env=False, transport=transport
        )

    def close(self) -> None:
        self._client.close()

    def _request(
        self, method: str, path: str, *, payload: dict | None = None, write: bool = False
    ) -> httpx.Response:
        allowed_get = (
            rf"{re.escape(self.prefix)}/(pulls/[1-9][0-9]*|actions/runs/[1-9][0-9]*"
            r"(/artifacts\?per_page=100&page=[1-9][0-9]*"
            r"|/attempts/[1-9][0-9]*/jobs\?per_page=100&page=[1-9][0-9]*)?"
            r"|actions/artifacts/[1-9][0-9]*/zip)"
            rf"|{re.escape(self.prefix)}/git/commits/[0-9a-f]{{40}}"
            rf"|{re.escape(self.prefix)}/git/ref/pull/[1-9][0-9]*/merge"
            rf"|{re.escape(self.prefix)}/git/ref/heads/main"
            rf"|{re.escape(self.prefix)}/compare/[0-9a-f]{{40}}\.\.\.[0-9a-f]{{40}}\?per_page=1"
            rf"|{re.escape(self.prefix)}/issues/comments/[1-9][0-9]*"
            rf"|{re.escape(self.prefix)}/actions/workflows/ci(?:-full(?:-pr)?)?\.yml"
            r"(?:/runs\?(?:event=workflow_dispatch&branch=main|event=pull_request&head_sha=[0-9a-f]{40})&created="
            r"[0-9TZ.%A-F-]+&per_page=100&page=[1-9][0-9]*)?"
            r"|/users/[A-Za-z0-9][A-Za-z0-9-]{0,38}"
        )
        allowed_write = rf"{re.escape(self.prefix)}/actions/runs/[1-9][0-9]*/rerun(-failed-jobs)?"
        authorized = (
            (method == "GET" and payload is None and re.fullmatch(allowed_get, path))
            or (
                method == "POST" and write and payload is None and re.fullmatch(allowed_write, path)
            )
            or (
                method == "POST"
                and not write
                and path == "/graphql"
                and payload is not None
                and payload.get("query") in (CHECK_QUERY, HEAD_PULLS_QUERY, FULL_BINDING_QUERY)
            )
        )
        if not authorized:
            raise ServiceError(400, "Unsupported GitHub operation.")
        if write and self.before_write is not None:
            self.before_write()
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2026-03-10",
        }
        try:
            with self._client.stream(
                method, f"{API}{path}", headers=headers, json=payload
            ) as response:
                content = self._read_bounded(response)
                # iter_bytes() has already decoded compression and transfer framing.
                # Retaining those headers makes Response decode the same body again.
                decoded_headers = response.headers.copy()
                for name in ("content-encoding", "content-length", "transfer-encoding"):
                    decoded_headers.pop(name, None)
                result = httpx.Response(
                    response.status_code, headers=decoded_headers, content=content
                )
        except httpx.DecodingError as error:
            raise UpstreamError(
                "GitHub returned an invalid compressed response.", uncertain=write
            ) from error
        except (httpx.HTTPError, OSError) as error:
            raise UpstreamError(
                "GitHub connection failed. The request may need inspection.", uncertain=write
            ) from error
        expected = {201} if write else {200, 302}
        if method == "GET" and re.fullmatch(
            rf"{re.escape(self.prefix)}/git/ref/pull/[1-9][0-9]*/merge", path
        ):
            expected.add(404)  # Conflicting PRs may not have a current merge ref.
        if result.status_code not in expected:
            # Do not relay upstream bodies, URLs containing signed tokens, or credentials.
            raise UpstreamError(
                f"GitHub returned HTTP {result.status_code}.",
                uncertain=write and result.status_code >= 500,
            )
        return result

    @staticmethod
    def _read_bounded(response: httpx.Response) -> bytes:
        chunks, size = [], 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > MAX_BYTES:
                raise UpstreamError("GitHub response exceeded the size limit.", uncertain=True)
            chunks.append(chunk)
        return b"".join(chunks)

    def _json(self, path: str, payload: dict | None = None) -> Any:
        response = self._request("GET" if payload is None else "POST", path, payload=payload)
        if response.status_code != 200:
            raise UpstreamError("Unexpected GitHub metadata redirect.")
        try:
            return response.json()
        except ValueError as error:
            raise UpstreamError("GitHub returned invalid JSON.") from error

    def user(self, login: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", login):
            raise ServiceError(400, "Invalid GitHub login.")
        return self._json(f"/users/{login}")

    def pull(self, number: int) -> dict:
        return self._json(f"{self.prefix}/pulls/{positive_id(number)}")

    def run(self, run_id: int) -> dict:
        return self._json(f"{self.prefix}/actions/runs/{positive_id(run_id)}")

    def comment(self, comment_id: int) -> dict:
        return self._json(f"{self.prefix}/issues/comments/{positive_id(comment_id)}")

    def full_workflow(self, path: str) -> dict:
        if path not in FULL_PATHS:
            raise ServiceError(400, "Unsupported Full CI workflow.")
        return self._json(f"{self.prefix}/actions/workflows/{path.rsplit('/', 1)[1]}")

    def merge_commit(self, sha: str) -> dict:
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ServiceError(409, "PR merge revision is unavailable; request another preview.")
        return self._json(f"{self.prefix}/git/commits/{sha}")

    def main_sha(self) -> str:
        ref = self._json(f"{self.prefix}/git/ref/heads/main")
        value = ref.get("object") or {}
        sha = value.get("sha")
        if (
            ref.get("ref") != "refs/heads/main"
            or value.get("type") != "commit"
            or not isinstance(sha, str)
            or not re.fullmatch(r"[0-9a-f]{40}", sha)
        ):
            raise UpstreamError("Unable to verify the current main revision.")
        return sha

    def compare(self, base: str, head: str) -> dict:
        if not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base, head)):
            raise ServiceError(409, "Invalid comparison revision.")
        return self._json(f"{self.prefix}/compare/{base}...{head}?per_page=1")

    def full_binding(self, head: str, run_id: int, attempt: int) -> bool:
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            raise ServiceError(409, "Invalid PR revision.")
        owner, repo = self.repository.split("/")
        result = self._json(
            "/graphql",
            {
                "query": FULL_BINDING_QUERY,
                "variables": {"owner": owner, "repo": repo, "head": head},
            },
        )
        if result.get("errors"):
            raise UpstreamError("Unable to verify the current /ci full request.")
        try:
            commit = result["data"]["repository"]["object"]
            if commit["oid"] != head:
                raise ValueError
            contexts = (commit.get("status") or {}).get("contexts", [])
            if not isinstance(contexts, list):
                raise ValueError
            bindings = [value for value in contexts if value["context"] == "ci/full"]
            if len(bindings) != 1:
                return False
            binding = bindings[0]
            if binding.get("creator") != {"__typename": "Bot", "login": "github-actions"}:
                return False
            match = re.fullmatch(
                rf"https://github\.com/{re.escape(self.repository)}/actions/runs/"
                rf"{positive_id(run_id)}/attempts/([1-9][0-9]*)",
                binding.get("targetUrl") or "",
            )
            return match is not None and 2 <= int(match[1]) <= positive_id(attempt)
        except (KeyError, TypeError, ValueError) as error:
            raise UpstreamError("Invalid /ci full request binding.") from error

    def merge_ref(self, number: int) -> str | None:
        number = positive_id(number)
        response = self._request("GET", f"{self.prefix}/git/ref/pull/{number}/merge")
        if response.status_code == 404:
            return None
        try:
            ref = response.json()
            sha = ref["object"]["sha"]
            if (
                response.status_code != 200
                or ref["ref"] != f"refs/pull/{number}/merge"
                or ref["object"]["type"] != "commit"
                or not isinstance(sha, str)
                or not re.fullmatch(r"[0-9a-f]{40}", sha)
            ):
                raise ValueError("Invalid merge ref")
            return sha
        except (KeyError, TypeError, ValueError) as error:
            raise UpstreamError("Unable to verify the PR merge ref.") from error

    def latest_full_run(self, paths: list[str], number: int, head: str) -> dict | None:
        """Find the latest request independently of mirrored checks/statuses.

        GitHub caps filtered listings at 1,000 runs. Split dense time windows
        instead of silently choosing from a truncated history. A bounded failure
        aborts the preview, never falling back to an older failed run.
        """
        if any(path not in FULL_PATHS for path in paths):
            raise ServiceError(400, "Unsupported Full CI workflow.")
        number = positive_id(number)
        end = datetime.now(timezone.utc).replace(microsecond=0)
        start = end - timedelta(days=30)
        remaining = MAX_PAGES
        candidates: dict[int, dict] = {}

        def collect(path: str, lower: datetime, upper: datetime) -> None:
            nonlocal remaining
            seen: set[int] = set()
            expected = None
            for page in range(1, 11):
                remaining -= 1
                if remaining < 0:
                    raise UpstreamError("Full CI history exceeded the lookup limit.")
                window = f"{lower:%Y-%m-%dT%H:%M:%SZ}..{upper:%Y-%m-%dT%H:%M:%SZ}"
                filters = (
                    {"event": "pull_request", "head_sha": head}
                    if path == NATIVE_FULL_PATH
                    else {"event": "workflow_dispatch", "branch": "main"}
                )
                query = urlencode({**filters, "created": window, "per_page": 100, "page": page})
                response = self._json(
                    f"{self.prefix}/actions/workflows/{path.rsplit('/', 1)[1]}/runs?{query}"
                )
                count, batch = response.get("total_count"), response.get("workflow_runs")
                if (
                    type(count) is not int
                    or count < 0
                    or not isinstance(batch, list)
                    or len(batch) > 100
                ):
                    raise UpstreamError("Invalid Full CI history page.")
                if expected is not None and count != expected:
                    raise UpstreamError("Full CI history changed; request another preview.")
                expected = count
                if count >= 1000:
                    if upper <= lower:
                        raise UpstreamError("Full CI history is too dense to verify.")
                    middle = lower + timedelta(seconds=int((upper - lower).total_seconds()) // 2)
                    collect(path, lower, middle)
                    collect(path, middle + timedelta(seconds=1), upper)
                    return
                for run in batch:
                    run_id = positive_id(run["id"])
                    created, _ = run_order(run)
                    if run_id in seen or not lower <= created <= upper:
                        raise UpstreamError("Full CI history changed; request another preview.")
                    seen.add(run_id)
                    target = (
                        native_full_target(run) if path == NATIVE_FULL_PATH else full_target(run)
                    )
                    if target is not None and target[:2] == (number, head):
                        candidates[run_id] = run
                if len(batch) < 100:
                    if len(seen) != count:
                        raise UpstreamError("Incomplete Full CI history; nothing was selected.")
                    return
            raise UpstreamError("Incomplete Full CI history; nothing was selected.")

        # A native PR run is cheap to locate by head. Once one is known, older
        # legacy dispatches cannot win; avoid scanning a month of main's runs.
        native_since = start
        for path in sorted(paths, key=lambda path: path != NATIVE_FULL_PATH):
            collect(path, native_since, end)
            if path == NATIVE_FULL_PATH and candidates:
                native_since = max(run_order(run)[0] for run in candidates.values()).replace(
                    microsecond=0
                )
        return max(candidates.values(), key=run_order, default=None)

    def head_pull_requests(self, head: str) -> list[dict]:
        """Read every PR for this ref, in every state, before deciding uniqueness."""
        owner, repo = self.repository.split("/")
        cursor = None
        cursors, numbers, result = set(), set(), []
        for _ in range(MAX_PAGES):
            response = self._json(
                "/graphql",
                {
                    "query": HEAD_PULLS_QUERY,
                    "variables": {"owner": owner, "repo": repo, "head": head, "cursor": cursor},
                },
            )
            try:
                if response.get("errors"):
                    raise UpstreamError("Unable to read complete PR branch history.")
                repository = response["data"]["repository"]
                if repository["nameWithOwner"].lower() != self.repository.lower():
                    raise UpstreamError("PR branch history belongs to a different repository.")
                connection = repository["pullRequests"]
                nodes, page = connection["nodes"], connection["pageInfo"]
                if not isinstance(nodes, list) or len(nodes) > 100:
                    raise UpstreamError("Invalid PR branch history page.")
                for node in nodes:
                    number = positive_id(node["number"])
                    if number in numbers or node["headRefName"] != head:
                        raise UpstreamError("PR branch history changed during pagination.")
                    numbers.add(number)
                    positive_id(node["baseRepository"]["databaseId"])
                    if node["headRepository"] is not None:
                        positive_id(node["headRepository"]["databaseId"])
                    if (
                        node["state"] not in {"OPEN", "CLOSED", "MERGED"}
                        or not isinstance(node["baseRefName"], str)
                        or not isinstance(node["createdAt"], str)
                        or not isinstance(node["headRefOid"], (str, type(None)))
                    ):
                        raise UpstreamError("Invalid PR branch identity.")
                    result.append(node)
                if type(page["hasNextPage"]) is not bool:
                    raise UpstreamError("Invalid PR branch pagination state.")
                if not page["hasNextPage"]:
                    return result
                cursor = page["endCursor"]
                if not isinstance(cursor, str) or not cursor or cursor in cursors:
                    raise UpstreamError("Invalid or repeated PR branch pagination cursor.")
                cursors.add(cursor)
            except (KeyError, TypeError, AttributeError) as error:
                raise UpstreamError("Unable to read complete PR branch history.") from error
        raise UpstreamError("Too many PRs for this branch; ownership is ambiguous.")

    def _pages(self, path: str, key: str) -> Iterator[dict]:
        for page in range(1, MAX_PAGES + 1):
            response = self._json(f"{path}?per_page=100&page={page}")
            batch = response[key]
            if not isinstance(batch, list) or len(batch) > 100:
                raise UpstreamError("Invalid GitHub pagination response.")
            yield from batch
            if len(batch) < 100:
                return
        raise UpstreamError("GitHub result exceeded the pagination limit; nothing was selected.")

    def jobs(self, run_id: int, attempt: int) -> list[dict]:
        return list(
            self._pages(
                f"{self.prefix}/actions/runs/{positive_id(run_id)}"
                f"/attempts/{positive_id(attempt)}/jobs",
                "jobs",
            )
        )

    def checked_runs(self, number: int, head: str) -> list[int]:
        owner, repo = self.repository.split("/")
        cursor = None
        seen, result = set(), set()
        for _ in range(MAX_PAGES):
            response = self._json(
                "/graphql",
                {
                    "query": CHECK_QUERY,
                    "variables": {
                        "owner": owner,
                        "repo": repo,
                        "pr": positive_id(number),
                        "cursor": cursor,
                    },
                },
            )
            if response.get("errors"):
                raise UpstreamError("Unable to read complete PR checks.")
            pr = response["data"]["repository"]["pullRequest"]
            commits = pr["commits"]["nodes"]
            if len(commits) != 1 or pr["headRefOid"] != head or commits[0]["commit"]["oid"] != head:
                raise ServiceError(409, "PR head changed; request another preview.")
            rollup = commits[0]["commit"]["statusCheckRollup"]
            if rollup is None:
                if cursor is not None:
                    raise ServiceError(409, "PR checks changed during pagination.")
                return []
            contexts = rollup["contexts"]
            for check in contexts["nodes"]:
                if check["__typename"] != "CheckRun":
                    continue
                suite = check["checkSuite"]
                run = suite.get("workflowRun") if suite else None
                if run is None:
                    continue  # External checks are never rerunnable through this service.
                match = re.fullmatch(
                    rf"/{re.escape(self.repository)}/actions/runs/([1-9][0-9]*)",
                    run["resourcePath"],
                    flags=re.IGNORECASE,
                )
                if match is None:
                    raise UpstreamError("A PR check has an unexpected workflow run origin.")
                result.add(positive_id(int(match[1])))
            page = contexts["pageInfo"]
            if type(page["hasNextPage"]) is not bool:
                raise UpstreamError("Invalid check pagination state.")
            if not page["hasNextPage"]:
                return sorted(result, reverse=True)
            cursor = page["endCursor"]
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise UpstreamError("Invalid or repeated check pagination cursor.")
            seen.add(cursor)
        raise UpstreamError("Too many PR checks; nothing was selected.")

    def _artifact_bytes(self, artifact_id: int) -> bytes:
        response = self._request(
            "GET", f"{self.prefix}/actions/artifacts/{positive_id(artifact_id)}/zip"
        )
        if response.status_code == 200:
            return response.content
        location = response.headers.get("location", "")
        parsed = urlsplit(location)
        host = parsed.hostname or ""
        # GitHub's signed blob redirect is the only allowed non-API destination.
        # Never send Authorization to it, and never follow a second redirect.
        allowed = host.endswith((".blob.core.windows.net", ".actions.githubusercontent.com"))
        allowed = allowed or host == "objects.githubusercontent.com"
        if (
            parsed.scheme != "https"
            or not allowed
            or parsed.port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise UpstreamError("Untrusted artifact download origin.")
        try:
            with self._client.stream("GET", location) as artifact:
                if artifact.status_code != 200:
                    raise UpstreamError("Artifact download failed.")
                return self._read_bounded(artifact)
        except httpx.HTTPError as error:
            raise UpstreamError("Artifact download failed.") from error

    def codex_identity(self, run_id: int, attempt: int, *, prefix: str = "codex") -> dict | None:
        if prefix not in {"codex", "gemini-review"}:
            raise ServiceError(400, "Unsupported review artifact family.")
        candidates = []
        for artifact in self._pages(
            f"{self.prefix}/actions/runs/{positive_id(run_id)}/artifacts", "artifacts"
        ):
            match = re.fullmatch(
                rf"{prefix}-(target|context)-{run_id}-([1-9][0-9]*)", artifact["name"]
            )
            if match and not artifact["expired"] and int(match[2]) <= attempt:
                candidates.append((int(match[2]), match[1] == "target", artifact))
        if not candidates:
            return None
        # Retain the newest available identity, preferring the small trusted
        # manifest over a discussion archive from the same attempt.
        _, target, artifact = max(candidates, key=lambda item: item[:2])
        if not 0 < artifact["size_in_bytes"] <= MAX_BYTES:
            raise UpstreamError("Invalid artifact size.")
        filename = "review-target.json" if target else "discussion.json"
        try:
            with zipfile.ZipFile(io.BytesIO(self._artifact_bytes(artifact["id"]))) as archive:
                if archive.namelist() != [filename]:
                    raise UpstreamError("Unexpected routing artifact members.")
                member = archive.getinfo(filename)
                if member.file_size > MAX_BYTES or member.flag_bits & 1:
                    raise UpstreamError("Invalid routing artifact member.")
                value = json.loads(archive.read(member))
                if not isinstance(value, dict):
                    raise UpstreamError("Invalid routing artifact object.")
                return value
        except (ValueError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as error:
            raise UpstreamError("Invalid routing artifact.") from error

    def rerun(self, run_id: int, mode: Mode) -> None:
        if mode not in ("failed", "all"):
            raise ServiceError(400, "Invalid rerun mode.")
        suffix = "rerun" if mode == "all" else "rerun-failed-jobs"
        self._request(
            "POST", f"{self.prefix}/actions/runs/{positive_id(run_id)}/{suffix}", write=True
        )
