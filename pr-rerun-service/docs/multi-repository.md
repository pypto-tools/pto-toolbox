# Repository policies and GitHub App deployment

[中文](multi-repository.zh-CN.md)

Version 0.3.0 adds a separate App mode. Existing `gh`/token deployments remain
single-repository and retain their existing configuration, database and logins.
App mode requires Linux and OpenSSL (RSA signing); it does not require public
inbound access, OAuth callbacks or webhooks. Client connections still use NetBird.

## Design and authority

The platform operator controls the App key and initial repository enrollment.
An organization owner installs the App using **Only select repositories**; this
service deliberately rejects installations with **All repositories** selected.
The platform operator checks the repository owner's approval and designates
initial repository maintainers. An installation alone does not enroll a repository
or grant every service user access. Local platform operators are trusted across
all repositories; remote maintainers can manage only their own repository policies.

Each enrollment pins the full repository name, immutable repository ID and App
installation ID. Each policy controls enabled state, numeric GitHub user IDs,
maintainers, draft allowance, base-branch glob patterns, workflow paths, rerun
modes, cooldown and quotas. Repository maintainers can delegate management and
usage to already provisioned service identities. Maintainers are also ordinary
rerun users: they can rerun only their own open PRs, never another author's PR.

User grants are controlled per repository. The default `access: "explicit_users"`
requires a grant in `users` or `maintainers`. The opt-in `access: "authenticated_users"`
allows any authenticated service identity to rerun its own PRs in this repository. Organization membership is not queried;
no organization Members permission is required. A service token alone does not
grant access to every enrolled repository.

Set `allow_drafts: true` and `base_branches: ["*"]` to allow drafts targeting any
branch. Set `cooldown_seconds: 0` and both `max_requests_per_user_per_day` and
`max_active_requests_per_pr` to JSON `null` to disable usage quotas and cooldowns.
Author checks, explicit confirmation and duplicate run-attempt protection still apply.
Pending workflow approvals are not approved by this service.

Policies are strict JSON data, not scripts, shell commands, API URLs or credentials.
PR branch files cannot change policy. Active workflow paths are checked against
GitHub at enrollment and policy updates. Ordinary workflows use the
`pull_request` identity strategy and `failed` mode. The `all` exceptions are
`codex_manifest` and `neon_manifest`, which require compatible trusted review
workflows that produce the routing artifacts described below and in the operator guide.
A matching job name alone is not an identity proof. Workflows without a supported
attribution strategy remain unsupported even if their names resemble CI or Codex.

Requests bind repository, PR, head, run attempts, workflow modes and policy revision.
Confirmation selects its repository from the stored ticket, not user input.
Policy changes invalidate outstanding previews, even if a later revision restores
identical settings. Authorization is checked again before every rerun. App
installation authorization is rechecked before each write; cached installation
tokens never substitute for that check. Tokens expire and are refreshed automatically,
and each token request is scoped to one repository and the requested permissions.
A revoked or suspended installation, removed repository, changed installation ID,
or replaced/transferred repository fails closed. As with any external API, a change
concurrent with the final GitHub POST cannot retract an already accepted request.

Policy updates use an expected revision (compare-and-swap), and retain full policy
snapshots, actor ID and time in SQLite. Initial enrollment uses actor `0` for the
local platform operator. HTTP clients cannot replace enrollment IDs or the App key.
Reinstallations and repository renames/transfers require platform migration; there
is no automatic rebinding to a new installation or a same-named replacement.

Cooldown is per repository/user and repository/PR. The daily quota counts reserved
submission batches per repository/user per UTC day, including attempts later
rejected upstream. A deduplicated retry does not consume a second slot. The active
limit bounds submissions that are validating/submitting or have uncertain outcomes;
it does not count all running CI jobs. Reconcile uncertain outcomes with `status`
before retrying. The existing one-attempt claim still prevents duplicate reruns.

### Native PyPTO Full CI and Neon Review (server 0.10.0)

Current PyPTO creates `ci-full-pr.yml` runs on `pull_request`. Attempt 1 only
records the available revision; `/ci full` admits a later attempt. Upgrade the
API, admin and both collectors before applying these rules to the existing policy:

```json
[
  {"path": ".github/workflows/ci.yml", "mode": "failed", "identity": "pypto_ci"},
  {"path": ".github/workflows/ci-full.yml", "mode": "failed", "identity": "pypto_ci"},
  {"path": ".github/workflows/ci-full-pr.yml", "mode": "failed", "identity": "pypto_ci"},
  {"path": ".github/workflows/neon-review.yml", "mode": "all", "identity": "neon_manifest"},
  {"path": ".github/workflows/neon-review-retarget.yml", "mode": "all", "identity": "neon_manifest"}
]
```

Keep all other policy fields and use its current `expected_revision`. This does
not enable PR comment commands; that remains a separate repository opt-in.
Do not remove legacy Codex rules in repositories that still use Codex Review.

Native Full CI titles use `CI full PR #NUMBER @HEAD merge:MERGE`. The service
requires the PR's current author/head/source, confirmed mergeability, an active matching workflow ID,
GitHub's reusable-workflow reference at the titled merge, and exactly two merge
parents with the current head second. It also requires attempt 2 or later and
the current `ci/full` status written by GitHub Actions to bind that same run to
an admitted attempt. It reads this binding with a fixed GraphQL query supported
by existing App permissions; it never writes statuses or dispatches workflows.

A native rerun retains its original merge snapshot. The current merge ref may
advance without invalidating it: the tested base must remain in main's history,
and neither the tested base nor the PR head may be more than ten main commits
behind, matching the current controller contract. The newest native or legacy
Full CI request wins, regardless of failure/success state. All admission,
snapshot and latest-request checks repeat before submission. A failed or
cancelled attempt 1, missing binding, stale snapshot or pending GitHub approval
cannot be used to start Full CI through this service; use the repository's
`/ci full` flow after resolving its prerequisites.

Neon Review uses `gemini-review-target-RUN-ATTEMPT` / `review-target.json`, with
the matching context archive as a fallback. Its explicit `neon_manifest` rule
supports trusted `pull_request_target` runs and main-branch `issue_comment`
runs of `neon-review.yml`, plus the retarget entry point. The manifest must match
repository, PR number, current head and base branch. Drafts are excluded. Only
verified reviews use rerun all; the newest verified Neon review across entry
points and trigger types supersedes older failures.

The allowlist does not include scheduled CI, image maintenance, status/progress
publishers or the independent `/ci a5-distributed` command workflow. These are
not ordinary PR runs and need their own explicit attribution protocol.
Statistics collect native jobs under `.github/workflows/ci-full-pr.yml` with
event `pull_request` and job names such as `full / unit-tests`.
Clients and saved sessions remain compatible. Before rolling back to 0.9.3,
restore compatible rules first: that version cannot read `neon_manifest` or
`pypto_ci` on `ci-full-pr.yml`.

### PyPTO comment-triggered Full CI (server 0.8.1)

The following describes the historical main-dispatch protocol, retained for
existing runs. Use the section above for current PyPTO installations.

For repositories running PyPTO's trusted `ci_control.py` contract, explicitly enable
`pypto_ci` on both workflow paths. Use this `workflows` array in the existing policy,
retaining its other fields and current `expected_revision`:

```json
[
  {"path": ".github/workflows/ci.yml", "mode": "failed", "identity": "pypto_ci"},
  {"path": ".github/workflows/ci-full.yml", "mode": "failed", "identity": "pypto_ci"},
  {"path": ".github/workflows/codex-review.yml", "mode": "all", "identity": "codex_manifest"}
]
```

`ci.yml` retains ordinary PR lint attribution. Full CI uses `workflow_dispatch`
on trusted `main` with the title `CI full PR #NUMBER @HEAD base:BASE` and a
controller that validates immutable PR head/base/merge inputs before tests.
Server 0.9.2 also recognizes the optional ` request:RUN_ID-ATTEMPT` suffix added
by the CI command controller. Both parts must be positive decimal integers.
The suffix identifies the originating command; it does not replace the PR,
workflow or merge-parent checks. Older servers miss these runs during discovery
and may incorrectly report that no eligible failures exist. Upgrade and restart
the API; existing `pypto_ci` rules and clients remain compatible.
Server 0.9.3 derives the base SHA from GitHub's PR merge ref rather than the PR
endpoint's potentially lagging `base.sha`. The merge commit must have exactly two
parents, with the current PR head as the second; its first parent is then the
verified base. The Full CI title must match that base. A missing or inconsistent
merge still excludes Full CI, and the ref/parents are checked again before writes.
The service reads the allowed workflows' recent dispatch history, independently
of mirrored job checks and `ci/full` statuses. It verifies repository and workflow
IDs, event, source repository, `main` branch, current PR author/head/base and the
current merge commit's ordered base/head parents. A title alone is insufficient.
Do not enable this adapter on unrelated workflows that merely copy the title.

The newest Full CI request wins across both paths, ordered by creation time and
run ID, even if an older attempt was rerun later. A successful, active, awaiting
approval or stale latest request never revives an older failure. Completed failed,
timed-out and cancelled jobs use `rerun failed`. Confirmation repeats identity and
latest-request checks. If the target is stale, post `/ci full` on the PR to create
a new test request. This service cannot create that request or approve a workflow.

Discovery covers GitHub's 30-day rerun window. Dense windows are split to avoid
GitHub's 1,000-result search cap, with a 100-read budget per lookup. Incomplete,
changing or over-budget results abort verification. Source and target changes
require a fresh preview; there remains a race between the final check and GitHub's
rerun POST, as with other supported workflows.

Upgrade every server-side process that reads repository policies, including the
API server, admin commands, statistics and error collectors, before saving this
policy. Earlier versions reject `pypto_ci`. Existing clients and saved logins work
with 0.8.1. Existing App permissions cover the added read operations.

Statistics already collect Full CI jobs. Filter by `.github/workflows/ci-full.yml`
and, if selecting an event, `workflow_dispatch`. A `pull_request` event filter only
includes the automatic PR workflow, and historical `ci.yml` runs remain a separate
workflow group.

## Register and install the App

Register under your account or the organization that will operate the service:
Settings → Developer settings → GitHub Apps → New GitHub App.

- Choose a unique name and use the toolbox repository as Homepage URL.
- Choose **Any account** so other organizations can install it.
- Disable Webhook **Active** and leave callback/setup URLs blank. Enable **Device
  Flow** for CLI login; keep request-user-authorization-during-installation disabled.
- Repository permissions: **Actions: Read & write**, **Checks: Read-only**,
  **Contents: Read-only**, **Pull requests: Read-only**, and default Metadata read.
- No organization permissions or webhook subscriptions are needed.
- Create an RSA private key. Store it outside this checkout, owned by the service
  OS user with mode `0600` or `0400`; symbolic and hard links are rejected.
- Ask the repository's organization owner to install the App and explicitly select
  the repositories to authorize. Ordinary repository write access alone does not
  necessarily allow installation or approval.

GitHub Actions write permission includes operations beyond reruns. The service's
GitHub execution client permits only the two rerun POSTs plus fixed read-only
GraphQL queries. The separate App authentication client mints installation tokens;
policy administration only updates local service policy. Neither user interface
exposes arbitrary GitHub API calls. Protect the App private key: a compromised
platform operator can exercise the App's broader granted permissions.

References: [registration](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app),
[installation tokens](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app),
[rerun permissions](https://docs.github.com/en/rest/actions/workflow-runs#re-run-failed-jobs-from-a-workflow-run).

## Bootstrap a repository

Install the current version (0.5.0) in an isolated server environment following
the main README. Set the following in the service's private environment; use an
absolute key path:

```bash
export PR_RERUN_GITHUB_AUTH=app
export PR_RERUN_APP_ID=123456
export PR_RERUN_APP_CLIENT_ID=YOUR_APP_CLIENT_ID
export PR_RERUN_APP_PRIVATE_KEY_FILE="$HOME/.config/pr-rerun/app.pem"
export PR_RERUN_DATABASE="$HOME/.local/share/pr-rerun/app.sqlite"
unset PR_RERUN_CONFIG
```

The values above are examples. Use a separate database and unused local test port
for initial validation; keep the old server running until App access is verified.
No real rerun is required to enroll or preview a repository.

Start the configured Device Flow service first. Repository maintainers log in through
GitHub, then the platform operator retrieves their verified numeric IDs. Login works
before any repository is enrolled:

```bash
# Server terminal (foreground; use the systemd template below for deployment)
pr-rerun-server --github-auth app --port 8081
```

```bash
# Maintainer's own terminal; omit --repo before initial enrollment/alias setup
pr-rerun login --netbird-server http://100.64.0.10:8081
```

```bash
# Another terminal on the service host, with the same App/database environment
pr-rerun-admin users
```

Replace the example IP with the actual NetBird address. The legacy-compatible
`pr-rerun-admin issue repo-admin --github-auth app --repo team/project` also
provisions an identity, but prints a token and revokes that user's existing tokens
and sessions. Adding a repository does not require reissuing identities.

Copy `policy.example.json` to a private configuration directory. Replace its fake
IDs with the numeric IDs printed above, set actual workflow paths and review all
rules. Then enroll (the platform operator performs this locally):

```bash
pr-rerun-admin repo-add team/project --policy-file /path/to/policy.json
pr-rerun-admin installations
```

`repo-add` validates the current selected-repository App installation, required
permissions, repository identity, active workflows and enrolled service users.
It never reruns CI. A disabled policy can be used for initial enrollment.
Use `deploy/pr-rerun-app.service` as the systemd template and adapt its paths,
App ID, user and port. Apply the [systemd deployment steps](README.md#boot-startup-with-systemd)
using the App template instead of the legacy template. Stop the foreground test
server before starting systemd on the same database. No personal `gh` session is
required by App mode.

## Add a repository to a running service

1. The repository owner adds it to the existing App installation using **Only select
   repositories**. Creating another App is unnecessary.
2. On the service host, load the same App/database environment and run
   `pr-rerun-admin installations`. Verify access and permissions; `not_enrolled`
   means the App can access it but it is not yet enrolled in this service.
3. The maintainer logs in through GitHub. The platform operator retrieves their
   verified numeric ID with `pr-rerun-admin users`.
4. Prepare a separate policy JSON with that maintainer ID and real workflow paths.
   Run `pr-rerun-admin repo-add team/project --policy-file /path/to/policy.json`.
5. The logged-in repository maintainer or service administrator can set an official
   alias: `pr-rerun alias set project team/project --official`.
6. Check enrollment with `pr-rerun repos` and live App access with
   `pr-rerun-admin installations`. Users can then run `pr-rerun 123 --repo project`.
   Enrollment and inventory commands do not trigger reruns.

Policies and their revision history live in the service's SQLite database selected
by `PR_RERUN_DATABASE`. JSON files are import/update inputs; editing a file alone
does not change active policy. PR branch files are not an authorization source.
Enrollment and policy updates require neither a restart nor new user logins.
`repo-add` is for initial enrollment, not overwriting an existing enrollment; use
`pr-rerun policy` below to update rules.

To allow every logged-in user to rerun their own PRs, set
`access: "authenticated_users"` and `users: []`. Maintainers must still be registered
numeric IDs. Workflow rules need real file paths; Codex Review additionally needs
the supported identity artifact, not merely a matching workflow name.

## GitHub login

Set `PR_RERUN_APP_CLIENT_ID` on the server and enable Device Flow in App settings.
The first `pr-rerun login --netbird-server URL --repo owner/repo` displays a GitHub
URL and one-time code. Complete authorization in any browser. The server exchanges
its own device code and reads `/user`; clients cannot submit a claimed GitHub ID.
The CLI saves an automatically issued service session, never a GitHub token.
Each device has an independent session, valid for 90 days. Re-login after expiry.
Sessions survive server restart; pending device authorizations do not. GitHub user
and refresh tokens are discarded after identity verification. They are not used
for reruns, which continue to use App installation credentials. GitHub authorization
revocation does not automatically revoke this independent service session; an
operator can disable all sessions with `pr-rerun-admin revoke USER_ID`. Disabled
users cannot regain access by logging in. Reissuing a legacy token revokes existing
sessions. `pr-rerun logout` clears the local login only.

Legacy servers and administrator-issued tokens use `pr-rerun login --token-login`.
Existing saved logins keep working. GitHub login does not grant repository-policy
management: only the configured maintainers can update policy.

## Contributor and maintainer commands

Use the current 0.5.0 client; existing login files still load. Repository listing
also requires an App-mode server at version 0.4.1.

```bash
pr-rerun login --netbird-server http://100.64.0.10:8081 --repo team/project
pr-rerun 123
pr-rerun --repo another/project 456
pr-rerun status rr_REQUEST_ID
```

Replace the example address. `--repo` overrides `PR_RERUN_REPOSITORY`, which overrides
the default saved at login. A saved default is used only for its saved server.
Each target applies its own access policy (`explicit_users` or `authenticated_users`);
changing `--repo` is not authorization.
The confirmation preview includes the full repository and PR identity.

A repository maintainer can inspect and update rules:

```bash
pr-rerun policy --repo team/project
pr-rerun policy --repo team/project --history
pr-rerun policy --repo team/project --policy-file /path/to/update.json
```

The update file must contain exactly `expected_revision` and the complete `policy`:

```json
{
  "expected_revision": 1,
  "policy": {
    "enabled": true,
    "access": "explicit_users",
    "aliases": ["project"],
    "maintainers": [10001],
    "users": [10002],
    "allow_drafts": false,
    "base_branches": ["main"],
    "workflows": [{"path": ".github/workflows/ci.yml", "mode": "failed", "identity": "pull_request"}],
    "cooldown_seconds": 60,
    "max_requests_per_user_per_day": 20,
    "max_active_requests_per_pr": 1
  }
}
```

Updates replace the complete policy rather than merging a patch; preserve the
existing `access`, `aliases` and any other settings that should remain in force.

Use real enrolled IDs and the latest revision. A conflict requires fetching and
reviewing the latest policy again; do not blindly overwrite it. To roll back,
copy a previous snapshot from history into `policy` and use the **current** revision
as `expected_revision`. This creates a new audited revision. History returns the
latest 100 revisions; older snapshots remain in the operator's SQLite database.
A policy update takes effect on subsequent checks without restarting the server.
No rerun is triggered by policy inspection, update or rollback.

## Upgrade and validation

Back up the stopped service database before changing server modes. Schema additions
are additive; the legacy identity/request tables are retained. When reusing a legacy
database, provision each repository's explicit grants before cutover and discard
outstanding previews (revision zero cannot authorize a revision-one App policy).
Do not run two servers on one database. Keep the App deployment isolated until
registration, permission checks and a read-only preview have passed, then update
the systemd environment and restart during a quiet period.

Run `python -m pytest tests`, `ruff check src tests`, `ruff format --check src tests`,
`pyright`, and `python -m build`. App tests generate temporary RSA keys and mock
GitHub; they never use production credentials or trigger reruns. Real installation
validation requires an operator-created App and selected repository authorization.

Disabling a policy does not require GitHub to be available; re-enabling validates
App authorization and active workflows again.

Follow the [client release guide](client-releases.md) for updates and migration
from the old shared wheel. Do not overwrite current installations with historical
wheels. See [operations](operations.md) for server upgrades, backups and version
checks; `pr-rerun-update` does not upgrade the server.

## Repository aliases (client 0.3.1)

Configure shorthand locally; no server changes or new login are required:

```bash
pr-rerun alias set pypto hw-native-sys/pypto
pr-rerun alias set toolbox pypto-tools/pto-toolbox
pr-rerun 123 --repo pypto
pr-rerun 456 --repo toolbox
pr-rerun alias list
pr-rerun alias remove toolbox
```

Aliases are case-sensitive and stored per OS user in `~/.config/pr-rerun/aliases.json`
(or under `XDG_CONFIG_HOME`). They contain only full repository names, never tokens,
and survive login/logout. `--repo`, `PR_RERUN_REPOSITORY`, login and policy commands
accept aliases. Login saves the expanded repository name, so remapping an alias
later does not silently change the saved default. Previews and confirmation still
show the full repository name. Server-side grants and author checks remain unchanged.

## Official repository aliases (server and client 0.3.2)

A repository maintainer can publish official aliases for that repository:

```bash
pr-rerun alias set pypto hw-native-sys/pypto --official
pr-rerun alias list --official
pr-rerun 123 --repo pypto
pr-rerun alias remove pypto --repo hw-native-sys/pypto --official
```

Official aliases are the `aliases` list in the repository policy. They are
case-sensitive, unique across the server, limited to 20 per repository and updated
with the same authorization, revision checks and audit history as other policy
fields. A conflicting assignment returns an error and leaves both policies intact.
Changes invalidate existing previews. Removal requires a full repository name;
maintainers cannot redirect another repository's alias. List/resolve endpoints
require login and expose only enabled repositories available to that account.
Disabled repositories retain their reserved aliases until a maintainer removes them.

Resolution order: a full `owner/repo` name, then a local alias, then an official
alias from the selected server. Local aliases override matching official names;
use `alias list --official` to inspect server definitions. The CLI prints the
expanded name, and previews and confirmation always show the full repository.
Official aliases are resolved after authentication, including during GitHub login,
and are never cached across servers. Saved defaults retain the expanded name.
Existing local-only alias commands continue to work without server access.

Upgrade the server as well as clients for official aliases. Back up the stopped
database before switching server versions; after policies acquire the new `aliases`
field, rollback to 0.3.0/0.3.1 requires restoring the corresponding backup.

## Service administrators (server 0.3.3)

Service administrators can manage policies and official aliases for every enrolled
repository, including its maintainer list. Repository maintainers still manage
only their assigned repositories. Roles use immutable GitHub user IDs and are
separate from repository policies; neither a policy update nor GitHub login can
grant a service administrator role.

The server's database owner grants the role locally after the account has logged
in through GitHub (or been verified with `issue`). Set `PR_RERUN_DATABASE` to the
server database, inspect `users`, and use the verified numeric ID:

```bash
pr-rerun-admin users
pr-rerun-admin service-admin grant 123456
pr-rerun-admin service-admin list
pr-rerun-admin service-admin revoke 123456
```

The commands require local access to the private server database and do not need
GitHub credentials. Grants and revocations record the target GitHub ID, local OS
UID and time. There is no HTTP endpoint for granting this role. After granting,
the administrator uses their existing GitHub login on a 0.3.2+ client:

```bash
pr-rerun alias set pypto hw-native-sys/pypto --official
pr-rerun alias list --official
```

Policy changes retain conflict checks, revision checks and the actual GitHub actor
in audit history. Role removal is checked again in the policy update transaction.
Service administrators can discover enabled repositories' aliases; rerun access,
PR authorship and explicit confirmation still follow each repository's rules.
Revoking service access also blocks administrators. Explicitly revoke the role to
remove it permanently; re-enabling the same identity otherwise retains the role.

## Query latency and progress (0.3.4)

The client immediately reports when it is checking the PR and workflows. Since
client 0.3.6, an interactive terminal shows a single-line spinner with elapsed time;
it clears before the preview or confirmation prompt. Confirmation uses the same
spinner while revalidating and submitting. Redirected output and dumb terminals
receive plain start/end messages without animation or repeated polling lines.
Progress goes to stderr and describes the request, not individual server substeps.

The server inspects independent runs with at most four concurrent readers per
plan. Complete branch history is fetched once per source branch within that plan.
No identity result is shared between preview, confirmation and the final per-run
check. Run selection and exclusions keep their original ordering; a failed lookup
rejects the entire plan. Rerun writes remain sequential and are never retried
implicitly. The service logs plan lookup duration and run counts without credentials.

Upgrade clients for progress output, and the server for concurrent lookups. Explicit
confirmation remains required whenever eligible runs are found; no eligible runs
means no confirmation and no rerun. GitHub/network latency still affects response
time, and an accepted submission does not wait for CI completion.

## Short confirmation (client 0.3.5)

After showing the full repository, PR, author and planned reruns, the client asks
`Confirm? [y/N]`. Type `y` to submit; Enter, `n` or any other input cancels.
Uppercase `Y` and surrounding whitespace are accepted. No need to copy the full
repository/PR identity. The client sends the original preview's confirmation and
ticket only after this explicit approval, so server validation is unchanged.
This is a client-only update and does not require a server restart.

## Compact preview (client 0.3.6)

Excluded runs are hidden by default. The preview shows the PR and proposed reruns;
if none qualify, it reports that nothing will be submitted. To inspect why runs
were skipped, use `pr-rerun 123 --verbose` (also works with `--repo`). This only
changes client output: ownership checks, workflow selection and confirmation
remain unchanged. Upgrade the client; no server restart is needed.

## GitHub login connectivity (server 0.3.7)

Device login requires the server to reach `github.com/login/device/code` and
`github.com/login/oauth/access_token`, as well as `api.github.com/user`. Working
repository API access alone does not prove that login is reachable. A failure
before the device code or during authorization polling can be a server-side
connection problem, even when the client can reach the service over NetBird.

If direct login connections fail, the operator can explicitly configure a trusted
HTTP(S) proxy using `PR_RERUN_LOGIN_PROXY`, for example
`http://127.0.0.1:7890`, in the server's environment and restart the service.
Use a protected systemd EnvironmentFile if the proxy URL contains credentials.
The proxy must be reachable from the server process. This setting applies only
to device authorization and identity lookup; rerun traffic and client-to-service
traffic keep their existing routes. Ambient HTTP_PROXY/HTTPS_PROXY/ALL_PROXY
variables remain ignored, redirects remain disabled, and TLS stays verified.
SOCKS proxies are not supported by this setting.

Login failure logs identify the operation and HTTP status or exception class,
without logging authorization codes, tokens, proxy credentials or response bodies.
Routine HTTP library request logs are suppressed to avoid signed artifact URLs
appearing in the service journal. Existing clients can use this server update
without reinstalling or clearing their saved login.

## CI analytics policy

Version 0.5.0 adds `analytics_enabled` (default `false`) and `analytics_access`
(default `maintainers`, optionally `repository_users`) per repository. Statistics
have separate storage and viewing authorization; author-only rerun permission does
not automatically grant access to repository-wide metadata. See [CI statistics](ci-statistics.md).

Back up the database before upgrading. Once policies contain these fields, older
strict validators cannot read them. Downgrading requires a compatible migration
or the matching database backup; do not simply switch code back to 0.4.1.

## PR comment commands (server 0.9.0)

`comment_reruns_enabled` defaults to `false`. Set it to `true` only after upgrading all policy-reading processes and configuring signed Webhook delivery. A new, unedited `/ci rerun` comment authenticates the PR author; existing repository access, workflow, branch and usage rules still apply. See the [deployment and audit guide](comment-commands.md).

Server 0.11.0 adds `comment_rerun_admins` (default `[]`): explicitly listed, active
repository or service administrators may rerun other authors' PRs through comments.
CLI access remains author-only. See [delegation and upgrade requirements](comment-commands.md#administrator-delegation-server-0110).
