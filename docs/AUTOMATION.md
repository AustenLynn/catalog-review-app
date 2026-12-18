# Automation: Claude review / auto-fix / QA, e-mail alerts, uptime

What runs automatically in this repository, what the owner has to configure, what it
costs and what it is allowed to do. Workflow files: `.github/workflows/claude*.yml`,
`alert-email.yml`, `uptime.yml`; alert script: `.github/scripts/send_alert.py`;
project guidance Claude reads on every run: `CLAUDE.md`.

> **Nothing here is active until these files are on `main`.** GitHub only fires
> `workflow_run` and `schedule` triggers for workflow files on the default branch, and
> the Claude GitHub App refuses to run a Claude workflow whose file differs from the
> default branch's copy (so a PR that edits a `claude*.yml` skips that workflow for
> that PR). Merging the PR that adds these files is the activation step.

## 1. Trigger → action

| When | Workflow | What happens |
|---|---|---|
| PR opened / pushed to / marked ready / reopened (not draft, not from a fork, not from a bot) | `Claude Review` | Claude reads the diff and posts **inline comments** (bugs, security, data-loss risks, missing tests) plus one short summary comment. Read-only. |
| Someone with write access writes `@claude …` in an issue, PR comment or review | `Claude` | Claude answers; if asked to change code it commits to the PR's branch or to a new `claude/…` branch and gives a link. It does not open or merge PRs. |
| `CI` fails on a **PR branch** of this repo | `Claude Auto-fix CI` | Claude reads the failed job logs, fixes the code on a new branch `claude-auto-fix-ci-<branch>-<run id>`, opens a **fix PR against the PR's branch**, and a comment with the link is posted on the original PR. If it cannot fix it, it comments why. |
| `CI` fails on **`main`** | `Claude Auto-fix CI` **and** `Alert e-mail` | Fix PR against `main` (never a direct push) **plus** everything in the next row. |
| `CI`, `Deploy`, `Uptime` or `Claude QA` ends in failure / timeout on `main` | `Alert e-mail` | **E-mail** (workflow, branch, commit SHA + message + author, failed jobs and steps, log excerpt, run URL) → **`incident` issue** opened (or commented if one is already open for that workflow) → **Claude triage** posts a root-cause analysis on the issue and, when the cause is in this repo's code (and it is not a `CI` failure — those belong to auto-fix), opens a fix PR. |
| The same workflow succeeds on `main` after a failure | `Alert e-mail` | **"Recovered" e-mail**, the incident issue is commented and closed. |
| Every night (08:23 UTC) or *Run workflow* | `Claude QA` | Baseline (ruff, unit tests, integration tests on a throwaway Postgres) → Claude hunts for bugs and untested edge cases, writes tests → findings go to **one open `claude-qa` issue** (a comment is added to the existing one), test additions go to a **PR from `claude/qa-<date>`**. |
| Every 15 minutes or *Run workflow* | `Uptime` | Probes `https://<CONSOLE_DOMAIN>/_stcore/health` (must answer `ok`), `/privacidad`, and the TLS certificate (warning < 14 days, failure < 7 days). A failure fails the run → `Alert e-mail` → mail + incident. |
| *Run workflow* on `Alert e-mail` | `Alert e-mail` → `test-mail` | Runs the alert script's unit tests and sends (or with `dry_run` prints) a **test e-mail** — use it to verify the SMTP secrets. |

Nothing in this table ever merges a PR, pushes to `main`, deploys, or edits
`.github/workflows/**`.

### Details worth knowing

- **Alert throttling.** While a workflow keeps failing at the *same commit* (typical for
  `Uptime`: one outage, a failed run every 15 minutes) only the first failure sends a
  mail and writes to the issue; a reminder follows every `ALERT_REMINDER_HOURS`
  (default 6). A failure at a *new* commit always notifies. Recovery always notifies.
- **One incident issue per workflow.** It is found by the `incident` label plus a hidden
  marker in the issue body. Closing it by hand is fine; the next failure opens a new one.
- **Claude triage runs once per incident** (when the issue is created), not on every
  repeat; never for `Claude QA` failures (Claude itself is the broken part) and never
  for `Uptime` failures (an outage cannot be fixed from this repository, and a flapping
  probe would start a session per flap — the mail and the incident issue still happen);
  at most `CLAUDE_TRIAGE_MAX_PER_DAY` (default 3) sessions per 24 h.
- **Alerts are serialised per monitored workflow, triage separately.** The mail/issue
  job and the triage job each have their own job-level concurrency group, so a
  30-minute triage never delays (or, through GitHub's one-pending-run rule, drops) the
  next failure or recovery mail. Residual limit of GitHub concurrency: if *three* alert
  jobs for the same workflow pile up within the few seconds one takes, the middle one
  is cancelled.
- **A rejected/expired deployment approval** makes `Deploy` end as a failure and
  therefore sends an alert. That is intended: an unapproved deploy is worth a mail.
- **`Deploy` no-op runs** (it is triggered by every finished CI run and skips itself for
  PRs) are ignored: a run without a single successful job is neither failure nor
  recovery. In addition a green `Deploy` run only counts as a recovery when its job
  `deploy (production)` succeeded — a run where only `preflight` ran (`DEPLOY_ENABLED`
  off, or the commit was superseded by a newer one) deployed nothing and closes no
  incident. The rule is the `ALERT_WORK_JOBS` map in `alert-email.yml`
  (`{"<workflow name>": ["<job display name>", …]}`); **if you rename that job, update
  the map**, otherwise Deploy incidents are never closed automatically.
- **Long incident issues.** The throttle looks only at comments from the reminder
  window (`since=`) and reads all pages, so an issue with hundreds of comments (the
  repository is public) cannot hide the "already notified" markers and cause a mail per
  failing run.
- **`Claude QA` and a failing Claude step.** Running out of turns or an API error in
  the Claude step is reported as a warning in the run, not as a failed run (no incident
  mail). The run fails only when Claude did no work at all and left no report (e.g. a
  revoked key), when setup fails, or when the QA branch had to be removed.
- **Auto-fix attempt limits.** One open auto-fix PR per branch; at most
  `CLAUDE_AUTOFIX_MAX_PER_DAY` (default 3) per branch per 24 h; only the first attempt
  of a CI run (a manual "Re-run failed jobs" does not trigger another fix); only while
  the failing commit is still the tip of its branch. CI runs of Claude's own branches
  (`claude-auto-fix-ci-*`, `claude/*`), of Dependabot and of any bot are never auto-fixed.
- **CI on fix PRs.** A fix PR *against `main`* opened by the Claude GitHub App gets a
  normal CI run. A fix PR *against a feature branch* does not (this repo's CI only runs
  for PRs targeting `main`); its effect shows in the original PR's CI after you merge it.
- **The `Security` workflow is not monitored** by `Alert e-mail`. To add it, append
  `"Security"` to the `workflows:` list in `alert-email.yml`.

## 2. What the owner must configure

Everything is optional in the sense that a missing piece makes the affected job skip
with a notice (never a red X) — except the Claude GitHub App, see below.

### 2.1 Secrets (Settings → Secrets and variables → Actions → *Repository secrets*)

| Secret | Needed for | Value |
|---|---|---|
| `ANTHROPIC_API_KEY` | all Claude workflows | API key from console.anthropic.com. Recommended for a shared/organisation repo: usage is billed to the API account and can be capped there. |
| `CLAUDE_CODE_OAUTH_TOKEN` | alternative to the API key | Output of `claude setup-token` (bills a Claude subscription instead). Set **one** of the two; if both are set the action receives both. |
| `SMTP_HOST` | e-mail alerts | SMTP server, e.g. `email-smtp.us-east-1.amazonaws.com` or `smtp.gmail.com` |
| `SMTP_PORT` | e-mail alerts | `587` (STARTTLS, default when empty) or `465` (implicit TLS). Unencrypted SMTP is not supported. |
| `SMTP_USERNAME` | e-mail alerts | SMTP login (leave unset only for a relay that needs no login) |
| `SMTP_PASSWORD` | e-mail alerts | SMTP password / app password. Use a credential that can only send mail. |
| `ALERT_EMAIL_FROM` | e-mail alerts | Sender, e.g. `Consola Pronatura <alertas@example.org>` (must be allowed by the SMTP server) |
| `ALERT_EMAIL_TO` | e-mail alerts | One or more recipients, comma-separated |

Without the SMTP secrets the alert job logs a `::warning::` and still opens the
incident issue (which then says that no mail was sent). If the secrets are set but
delivery fails (wrong password, blocked port), the `Alert e-mail` run turns red and
the incident issue is still written.

These must be **repository** secrets, not environment secrets: the jobs that use them
do not run in an environment. Keep the deploy secrets (`DEPLOY_*`) where
`docs/PRODUCTION_CHECKLIST.md` puts them — in the `production` environment — so that no
Claude job and no branch workflow can read them.

### 2.2 Variables (same page → *Variables* → Repository variables)

| Variable | Default | Effect |
|---|---|---|
| `CONSOLE_DOMAIN` | *(unset)* | Hostname probed by `Uptime` (bare hostname, no `https://`). Unset → `Uptime` ends green with a notice. Shared with `Deploy`. |
| `CLAUDE_MODEL` | `claude-sonnet-5-5` | Model for all Claude jobs. Cheaper: `claude-haiku-5-5`. Stronger: `claude-opus-5-5`, `claude-fable-5-2`. |
| `CLAUDE_REVIEW_MODEL` | = `CLAUDE_MODEL` | Model for PR review only (the most frequent job). |
| `CLAUDE_QA_MODEL` | = `CLAUDE_MODEL` | Model for the nightly QA only (the longest job). |
| `CLAUDE_AUTOMATION_DISABLED` | *(unset)* | `true` = kill switch: every Claude job is skipped. Alerts and uptime keep working. |
| `CLAUDE_QA_DISABLED` | *(unset)* | `true` = no nightly QA. |
| `CLAUDE_AUTOFIX_MAX_PER_DAY` | `3` | Ceiling of auto-fix PRs per branch per 24 h. `0` disables auto-fix. |
| `CLAUDE_TRIAGE_MAX_PER_DAY` | `3` | Ceiling of Claude incident-triage sessions per 24 h (counted as incident issues opened in that time, without `Uptime` / `Claude QA`). `0` disables triage. Mail and incident issue are not affected. |
| `CLAUDE_GITHUB_AUTH` | *(unset)* | Unset = Claude acts as the **Claude GitHub App** (recommended). `workflow-token` = use the workflow's `GITHUB_TOKEN` instead (no App needed, but see 2.3). |
| `ALERT_REMINDER_HOURS` | `6` | Reminder interval while a workflow keeps failing at the same commit. |
| `ALERT_ON_PR_FAILURES` | *(unset)* | `true` = also e-mail failures of monitored workflows on non-default branches of this repo (mail only, no issue). GitHub already notifies the PR author, so this is off by default. |

### 2.3 Claude GitHub App

Install **https://github.com/apps/claude** on this repository (organisation owner →
*Only select repositories* → this repo). Why the App and not the workflow token:

- GitHub does **not** start workflows for events caused by the built-in `GITHUB_TOKEN`.
  A fix PR opened with it would never get a CI run. PRs opened by the App do.
- The App token is short-lived, scoped to this repository (contents, pull requests,
  issues) and **cannot change workflow files**.

The workflows that use it (`Claude`, `Claude Auto-fix CI`, `Claude QA`, the triage job)
need `id-token: write` to obtain that token; it is already declared. **If the App is not
installed and `CLAUDE_GITHUB_AUTH` is unset, those jobs fail** at "Could not fetch an OIDC
token / app token". Either install the App, or set `CLAUDE_GITHUB_AUTH=workflow-token`
and accept that (a) fix/QA PRs get no CI run until you close and reopen them, and
(b) Settings → Actions → General → *Allow GitHub Actions to create and approve pull
requests* must be enabled, otherwise the PR is replaced by a compare link.

`Claude Review` always uses the workflow token (read-only reviewer, least privilege);
its comments appear as `github-actions[bot]` and it needs no App.

### 2.4 Labels

| Label | Created by | Meaning |
|---|---|---|
| `incident` | `Alert e-mail` (automatically, idempotent) | A monitored workflow is failing on `main`. |
| `claude-qa` | `Claude QA` (automatically, idempotent) | The QA findings issue. |
| `skip-claude-review` | you, optional | Put it on a PR to stop automatic reviews of that PR. |

### 2.5 Environments, branch protection, other settings

- No GitHub environment is needed for any workflow in this document.
- **Protect `main`** (pull request required, `ci-ok` required, **no bypass for the
  Claude GitHub App or any other app/bot** — see `docs/PRODUCTION_CHECKLIST.md` §7).
  The automation never pushes to `main`; branch protection makes that a guarantee
  instead of a promise. It is *the* control that keeps a Claude-authored change from
  reaching production without a human review; the required reviewers of the
  `production` environment are the second one.
- GitHub **disables scheduled workflows after 60 days without repository activity**
  (it e-mails a warning first). `Uptime` and `Claude QA` then stop silently — re-enable
  them in the Actions tab.
- Watch the repository (or at least *Issues*) to also get GitHub's own notifications
  for `incident` and `claude-qa` issues.

### 2.6 First-time check list

1. Merge these files to `main`. Add the secrets/variables, install the App.
2. Actions → **Alert e-mail** → *Run workflow* with `dry_run` ticked (prints the test
   mail), then again unticked (sends it). Check the inbox and the spam folder.
3. Set `CONSOLE_DOMAIN`, then Actions → **Uptime** → *Run workflow*.
4. Open a small PR → a `Claude Review` comment should appear within a few minutes.
5. Comment `@claude what does this PR change?` on it.
6. Actions → **Claude QA** → *Run workflow* (optionally with a focus).

## 3. Uptime: second layer, not the primary alarm

GitHub's cron is **best-effort**: a run can start 5–30 minutes late or be dropped when
GitHub is busy, and the alert mail is sent by another GitHub job. So an outage is
typically reported 15–40 minutes after it starts, and not at all if GitHub Actions
itself is down.

The **primary** uptime alarm is the Route 53 HTTPS health check + CloudWatch alarm +
SNS e-mail in `infra/monitoring.tf` (probes every 30 s from several AWS regions) —
once that Terraform is applied. `Uptime` exists because it needs no infrastructure at
all and also checks things Route 53 does not: `/privacidad` and the certificate's
remaining lifetime. A failed probe is retried 4 times, 25 s apart, before the run
fails, so a single dropped request or a container restart during a deploy does not
raise an alert.

## 4. Cost controls

Claude usage is billed per token to the configured key; every run is bounded:

| Job | Model variable | `--max-turns` | Job timeout | Frequency |
|---|---|---|---|---|
| Review | `CLAUDE_REVIEW_MODEL` | 30 | 20 min | every push to an open, non-draft PR |
| `@claude` | `CLAUDE_MODEL` | 40 | 30 min | on demand |
| Auto-fix | `CLAUDE_MODEL` | 40 | 30 min | per failed CI run, capped (see above) |
| Incident triage | `CLAUDE_MODEL` | 40 | 30 min | once per new `CI` / `Deploy` incident, at most `CLAUDE_TRIAGE_MAX_PER_DAY` per 24 h |
| QA | `CLAUDE_QA_MODEL` | 80 | 60 min | nightly |

- Biggest levers: the model variables; `CLAUDE_QA_DISABLED=true` or a rarer cron in
  `claude-qa.yml`; draft PRs (not reviewed) and the `skip-claude-review` label;
  `CLAUDE_AUTOFIX_MAX_PER_DAY`, `CLAUDE_TRIAGE_MAX_PER_DAY`.
- A new push to a PR cancels the review still running for the previous push.
- **Set a spend limit / usage alert** for the API key's workspace in the Anthropic
  Console. That is the only hard ceiling.
- **Turn everything off:** `CLAUDE_AUTOMATION_DISABLED=true`, or remove the
  `ANTHROPIC_API_KEY` secret (jobs then skip with a notice), or disable individual
  workflows in the Actions tab.
- GitHub Actions minutes are free for public repositories. `Uptime` and `Alert e-mail`
  use no paid service.

## 5. Security model

This is a **public** repository; the design assumes hostile PRs, issues and comments.

- **Who can trigger Claude:** only accounts with write access. The action checks the
  actor (and, for `workflow_run`, the actor of the upstream run) and stops otherwise;
  `allowed_non_write_users` and `allowed_bots` are deliberately not set. A stranger
  writing `@claude` produces a failed `Claude` run and nothing else.
- **Forks:** fork PRs receive no secrets from GitHub, `Claude Review` skips them, the
  action skips them (`allow_fork_prs` stays `false`), and the `workflow_run` workflows
  check `head_repository == this repository` before doing anything. No workflow uses
  `pull_request_target`. Fork code is never checked out in a job that has secrets.
- **`workflow_run` jobs** (`Alert e-mail`, auto-fix, triage) run with this repo's
  secrets. `Alert e-mail` only ever checks out the default branch. Auto-fix checks out
  the failing commit of a **same-repo** branch and runs its tests — exactly like the
  official example, this means *everyone with write access to this repository can run
  code in that job*. Keep write access limited to trusted people.
- **What Claude may run:** every job passes an explicit tool allow-list
  (`--permission-mode default` / `acceptEdits`, not the action's default auto mode):
  file reads/edits in the checkout, `pytest`, `ruff check`, the integration harness,
  a few read-only `git` commands, `git add`/`commit`, `git push origin
  <the one branch created for this run>` and `gh pr create --head <that branch> …`.
  No blanket `Bash`, no web access, no `gh pr merge`. Auto-fix, QA and triage have
  **no `gh … view` / `gh … list` command**: the failed run's log, the list of failed
  jobs and the previous QA report are downloaded by a workflow step into
  `.claude-run/` beforehand, so Claude cannot pull other issues, PR discussions or
  fork CI logs (text written by outsiders) into a session that has write tools. The
  review job has no edit tools and no test execution at all.
- **Dependency installation in Claude jobs** uses `pip install --only-binary :all:`
  (every pinned requirement has a cp312 manylinux wheel), so no package build script
  runs in a job that holds `id-token: write`. A new dependency without a wheel makes
  that install step fail visibly instead of silently building from source. The
  Anthropic key / OAuth token are passed to the Claude action step only (`with:`),
  never as job-level `env:`.
- **Fork PRs cannot block the automation.** The "an auto-fix PR is already open",
  the daily auto-fix cap and the "open QA PR" check count same-repo PRs only — a fork
  PR from a branch that merely is *named* `claude-auto-fix-ci-…` or `claude/qa-…` is
  ignored.
- **What Claude can reach:** the Anthropic key and a GitHub token — nothing else. No
  deploy key, no SMTP password, no database DSN, no AWS credentials are present in any
  Claude job. The QA / auto-fix database is an empty `postgres:17` container.
- **Prompt injection:** PR text, issue text, commit messages, code comments and CI
  logs are untrusted. Every prompt says so; only numeric ids and workflow-computed
  values are interpolated into prompts; nothing from `github.event.*` is interpolated
  into a shell script (everything goes through `env:`). Remaining risk: allowing
  `pytest` means Claude can execute Python it wrote; a successful injection could
  therefore misuse the two credentials above for the duration of the run. That is why
  those credentials are narrow (repo-scoped, short-lived App token; API key with a
  spend limit) and why no other secret is ever passed.
- **Never `main`, never workflows, never merge:** pushes are limited to the run's own
  new branch by the allow-list; the App token cannot modify workflow files; a
  post-step re-checks every pushed branch through the API and **deletes it and fails
  the run** if it touches `.github/workflows/**` (QA: anything under `.github/`).
  Claude has no merge tool and every PR text says "needs human review".
- **Loops:** bot-authored PRs are not reviewed; CI failures of Claude's branches and of
  bot-started runs are not auto-fixed; incident issues are created with the workflow
  token (which cannot trigger other workflows) and triaged once; `Alert e-mail` does
  not monitor itself.
- **E-mail path:** `send_alert.py` is about 800 lines of standard-library Python
  (`smtplib`, `email`, `urllib`) with unit tests (`.github/scripts/test_send_alert.py`,
  `python3 -m unittest discover -s .github/scripts -p "test_*.py"`). SMTP credentials
  are read from the environment of one step only, connections are TLS-only, the
  password is never printed, and the GitHub token is never sent to the log-storage
  host that job logs are downloaded from. Commit messages and log text are data: they
  are fenced in the issue and plain text in the mail. Throttle markers are only trusted
  when written by `github-actions[bot]`.
- **Logs are public.** `show_full_output` stays off; do not turn on Actions debug
  logging (`ACTIONS_STEP_DEBUG`) on this repository — it makes the Claude action print
  full tool output.
- **Supply chain:** only `actions/*` (major tag) and `anthropics/claude-code-action@v1`
  are used. `@v1` is a moving tag maintained by Anthropic; pin it to a commit SHA if
  you prefer reproducibility over automatic security fixes.

## 6. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Claude job is green but did nothing; log shows a `::notice::` | No `ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN`, or `CLAUDE_AUTOMATION_DISABLED=true`. |
| Claude step fails with an OIDC / app-token error | Claude GitHub App not installed on this repo (2.3). |
| "Action skipped due to workflow validation" | The PR changes that workflow file; it works again after merge. |
| Claude says a command was denied | It is not in the job's `--allowedTools` list (by design). Add a narrow rule in the workflow if it is really needed. |
| No alert mail, incident issue says "NOT sent — SMTP secrets are not configured" | Add the SMTP secrets (2.1), then run the `Alert e-mail` test. |
| `Alert e-mail` run is red at "Send e-mail" | SMTP rejected the login/sender or the port is blocked; the log shows the server's reply. |
| Fix PR has no CI run | It targets a feature branch, or it was opened by the workflow token (close + reopen it). |
| No `Uptime` / `Claude QA` runs any more | Scheduled workflows were disabled after 60 days of inactivity — re-enable in the Actions tab. |
| Alert mails stopped during a long outage | Throttling: next reminder after `ALERT_REMINDER_HOURS`. |
