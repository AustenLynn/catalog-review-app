#!/usr/bin/env python3
"""Failure / recovery alerting for GitHub Actions — Python stdlib only.

Used by .github/workflows/alert-email.yml (see docs/AUTOMATION.md). Three
subcommands, run as separate workflow steps so each one only sees the
credentials it needs:

  plan   Reads the finished workflow run (by numeric id) from the GitHub API,
         collects failed jobs/steps + a log excerpt, decides what to do
         (failure / recovered / nothing, throttling of repeats) and writes a
         context JSON file.                         needs: GITHUB_TOKEN (read)
         Optional ALERT_WORK_JOBS = JSON {"<workflow name>": ["<job name>", ...]}:
         a green run of that workflow only counts as a recovery when those jobs
         succeeded (so a run that only passed its gate job closes no incident).
  mail   Renders the context as a plain-text e-mail and sends it over SMTP
         (STARTTLS or implicit TLS).  --dry-run prints it instead.
                                                    needs: SMTP_* / ALERT_EMAIL_*
  issue  Opens / comments on / closes the `incident` issue for the workflow.
                                                    needs: GITHUB_TOKEN (issues: write)

Security notes
  * Secrets come only from environment variables and are never printed.
  * Commit messages, job/step names and log text are UNTRUSTED. They only ever
    travel as data (JSON file -> Python strings -> mail body / fenced markdown);
    nothing here is passed to a shell or evaluated.
  * Throttle markers are only honoured when written by github-actions[bot], so
    a drive-by comment on a public issue cannot silence alerts.
  * No third-party packages: smtplib, email, urllib, json, ssl.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid, parseaddr

FAILURE_CONCLUSIONS = ("failure", "timed_out", "startup_failure")
DECISIVE_CONCLUSIONS = FAILURE_CONCLUSIONS + ("success",)
BOT_LOGIN = "github-actions[bot]"
INCIDENT_LABEL = "incident"

MAX_FAILED_JOBS = 4          # jobs whose log excerpt is fetched
LOG_TAIL_LINES = 40
LOG_LINE_MAX = 300
LOG_TAIL_MAX_CHARS = 4000
LOG_DOWNLOAD_KEEP_BYTES = 256 * 1024       # only the tail of a job log is kept in memory
LOG_DOWNLOAD_MAX_BYTES = 64 * 1024 * 1024  # stop reading runaway logs
COMMIT_MESSAGE_MAX = 600
COMMENTS_PER_PAGE = 100
COMMENT_PAGES_MAX = 20       # upper bound on the pages of issue comments read per run

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_TS_RE = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_ADDR_RE = re.compile(r"^[^@\s<>,;\"']+@[^@\s<>,;\"']+\.[^@\s<>,;\"']+$")
_NOTIFIED_RE = re.compile(r"<!-- alert-email:notified sha=([0-9a-f]{7,64}) ts=(\d{1,12}) -->")


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def log(msg: str) -> None:
    print(msg, flush=True)


def gha_escape(text: str) -> str:
    """Escape a value for a GitHub Actions workflow command (::warning:: etc.)."""
    return str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def warn(msg: str) -> None:
    print(f"::warning::{gha_escape(msg)}", flush=True)


def notice(msg: str) -> None:
    print(f"::notice::{gha_escape(msg)}", flush=True)


def set_output(name: str, value) -> None:
    """Append a single-line step output (values are sanitised to one line)."""
    path = os.environ.get("GITHUB_OUTPUT")
    value = one_line(value, 400)
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")
    else:
        log(f"[output] {name}={value}")


def one_line(text, limit: int = 200) -> str:
    """Collapse to a single printable line — safe for headers, titles, outputs."""
    text = _CTRL_RE.sub(" ", str(text if text is not None else ""))
    text = " ".join(text.replace("\n", " ").replace("\r", " ").replace("\t", " ").split())
    if len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text


def clip(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def env_flag(name: str, env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get(name, "")).strip().lower() in ("1", "true", "yes", "on")


def workflow_marker(workflow: str) -> str:
    return f"<!-- alert-email:workflow={one_line(workflow, 100).replace('--', '- -')} -->"


def notified_marker(sha: str, ts: int) -> str:
    return f"<!-- alert-email:notified sha={sha} ts={int(ts)} -->"


def defang_markdown(text: str) -> str:
    """Make untrusted text safe inside a ```` fenced block (cannot close the fence)."""
    return (text or "").replace("```", "ʼʼʼ").replace("~~~", "---")


# --------------------------------------------------------------------------
# GitHub API (urllib)
# --------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # surface the 3xx as HTTPError so we can re-request WITHOUT the token


class GitHubAPI:
    """Minimal GitHub REST client. `token` is only ever sent to the API host."""

    def __init__(self, token: str, repo: str, api_url: str = "https://api.github.com", timeout: int = 30):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo or ""):
            raise ValueError("GITHUB_REPOSITORY must look like owner/name")
        if not api_url.startswith("https://"):
            raise ValueError("GITHUB_API_URL must be https")
        self._token = token
        self.repo = repo
        self.base = api_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, body=None):
        url = f"{self.base}/repos/{self.repo}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "alert-email-workflow")
        if self._token:
            req.add_header("Authorization", f"Bearer {self._token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        return req

    def call(self, method: str, path: str, body=None):
        req = self._request(method, path, body)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            # Never echo request headers; the API's error body is safe and useful.
            detail = one_line(exc.read()[:300].decode("utf-8", "replace"), 300)
            raise RuntimeError(f"GitHub API {method} {path} -> HTTP {exc.code}: {detail}") from None
        return json.loads(raw.decode("utf-8")) if raw else None

    def get(self, path: str):
        return self.call("GET", path)

    def post(self, path: str, body):
        return self.call("POST", path, body)

    def patch(self, path: str, body):
        return self.call("PATCH", path, body)

    def job_log(self, job_id: int) -> str:
        """Tail of a job's log. The API answers with a redirect to blob storage;
        follow it by hand so the Authorization header never leaves the API host."""
        req = self._request("GET", f"/actions/jobs/{int(job_id)}/logs")
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            resp = opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            location = exc.headers.get("Location") if exc.code in (301, 302, 303, 307, 308) else None
            if not location or not location.startswith("https://"):
                raise RuntimeError(f"job log {job_id}: HTTP {exc.code}") from None
            plain = urllib.request.Request(location, headers={"User-Agent": "alert-email-workflow"})
            resp = urllib.request.urlopen(plain, timeout=self.timeout)
        with resp:
            keep = collections.deque()
            kept = total = 0
            while total < LOG_DOWNLOAD_MAX_BYTES:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                keep.append(chunk)
                kept += len(chunk)
                while kept - len(keep[0]) >= LOG_DOWNLOAD_KEEP_BYTES:
                    kept -= len(keep.popleft())
        return b"".join(keep).decode("utf-8", "replace")


# --------------------------------------------------------------------------
# log excerpt
# --------------------------------------------------------------------------
def clean_log_lines(raw: str) -> list:
    lines = []
    for line in (raw or "").splitlines():
        line = _ANSI_RE.sub("", _TS_RE.sub("", line))
        line = _CTRL_RE.sub("", line).rstrip()
        if len(line) > LOG_LINE_MAX:
            line = line[: LOG_LINE_MAX - 1] + "…"
        lines.append(line)
    return lines


def extract_log_tail(raw: str, max_lines: int = LOG_TAIL_LINES, max_chars: int = LOG_TAIL_MAX_CHARS) -> str:
    """The interesting part of a failed job log: the lines leading up to the first
    `##[error]` annotation (the end of the log is usually just post-job cleanup).
    Falls back to the plain tail."""
    lines = clean_log_lines(raw)
    if not lines:
        return ""
    end = len(lines)
    for i, line in enumerate(lines):
        if line.startswith("##[error]"):
            end = i + 1
            # keep directly following error annotations together
            while end < len(lines) and lines[end].startswith("##[error]"):
                end += 1
            break
    excerpt = "\n".join(lines[max(0, end - max_lines):end]).strip("\n")
    if len(excerpt) > max_chars:
        excerpt = "…" + excerpt[-(max_chars - 1):]
    return excerpt


# --------------------------------------------------------------------------
# plan
# --------------------------------------------------------------------------
def find_incident_issue(api, workflow: str):
    """The open issue labelled `incident` that carries this workflow's marker.
    Only maintainers (triage+) and the workflow can apply labels, so an outsider
    cannot plant a look-alike."""
    marker = workflow_marker(workflow)
    issues = api.get(f"/issues?state=open&labels={urllib.parse.quote(INCIDENT_LABEL)}&per_page=100") or []
    matches = [i for i in issues if "pull_request" not in i and marker in (i.get("body") or "")]
    return min(matches, key=lambda i: i["number"]) if matches else None


def last_notified(api, issue: dict, sha: str, since: int = 0) -> int:
    """Epoch seconds of the newest bot-written 'notified' marker for `sha` (0 if none).

    The API lists comments oldest first, 100 per page — on a long-lived (or spammed:
    the repository may be public) issue the newest markers are not on page one. So
    only comments from `since` (epoch seconds; the caller passes the start of the
    reminder window, older markers cannot throttle anything) are requested, and
    all pages of that answer are read."""
    texts = []
    if (issue.get("user") or {}).get("login") == BOT_LOGIN:
        texts.append(issue.get("body") or "")
    query = f"per_page={COMMENTS_PER_PAGE}"
    if since and since > 0:
        query += "&since=" + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(since)))
    for page in range(1, COMMENT_PAGES_MAX + 1):
        comments = api.get(f"/issues/{int(issue['number'])}/comments?{query}&page={page}") or []
        texts += [c.get("body") or "" for c in comments if (c.get("user") or {}).get("login") == BOT_LOGIN]
        if len(comments) < COMMENTS_PER_PAGE:
            break
    newest = 0
    for text in texts:
        for m_sha, m_ts in _NOTIFIED_RE.findall(text):
            if m_sha == sha:
                newest = max(newest, int(m_ts))
    return newest


def previous_conclusion(api, run: dict):
    """Conclusion of the previous decisive (success/failure) run of the same
    workflow on the same branch, or None."""
    branch = urllib.parse.quote(run.get("head_branch") or "", safe="")
    data = api.get(
        f"/actions/workflows/{int(run['workflow_id'])}/runs?branch={branch}&status=completed&per_page=20"
    ) or {}
    for other in data.get("workflow_runs", []):
        if other.get("id") == run.get("id"):
            continue
        if (other.get("run_number") or 0) >= (run.get("run_number") or 0):
            continue
        if other.get("event") in ("pull_request", "pull_request_target"):
            continue
        if other.get("conclusion") in DECISIVE_CONCLUSIONS:
            return other["conclusion"]
    return None


def is_release_tag_run(api, run: dict, tag_prefix: str) -> bool:
    """True when the run was started by pushing a tag `<tag_prefix>…` of this repository
    (for such runs `head_branch` holds the tag name). Verified against the tag ref, so a
    branch that merely looks like a tag does not count."""
    name = run.get("head_branch") or ""
    if not tag_prefix or run.get("event") != "push" or not name.startswith(tag_prefix):
        return False
    if not re.fullmatch(r"[A-Za-z0-9._+-]{1,100}", name):
        return False
    try:
        ref = api.get(f"/git/ref/tags/{urllib.parse.quote(name, safe='')}")
        obj = (ref or {}).get("object") or {}
        if obj.get("type") == "tag":  # annotated tag -> peel to the commit
            obj = (api.get(f"/git/tags/{obj.get('sha')}") or {}).get("object") or {}
    except Exception:
        return False
    return bool(obj.get("sha")) and obj.get("sha") == run.get("head_sha")


def parse_work_jobs(raw: str) -> dict:
    """ALERT_WORK_JOBS: JSON object {workflow name: [job name, ...]} -> dict of lists.
    Anything malformed is ignored with a warning (the default rule then applies)."""
    if not (raw or "").strip():
        return {}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        out = {}
        for workflow, names in data.items():
            names = [names] if isinstance(names, str) else names
            if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
                raise ValueError(f"jobs of '{one_line(workflow, 60)}' must be a list of names")
            if names:
                out[str(workflow)] = names
        return out
    except ValueError as exc:
        warn(f"ALERT_WORK_JOBS ignored: {one_line(exc, 160)}")
        return {}


def run_did_work(api, run: dict, required=None) -> bool:
    """Did a green run really do its work?

    Default: at least one job succeeded (a run whose jobs were all skipped proves
    nothing). With `required` (the names of the workflow's real work jobs): every
    one of them must have succeeded — a run where only a preflight/gate job ran and
    the work job was skipped is a no-op, not a recovery."""
    data = api.get(f"/actions/runs/{int(run['id'])}/jobs?filter=latest&per_page=100") or {}
    jobs = data.get("jobs", [])
    if required:
        succeeded = {job.get("name") for job in jobs if job.get("conclusion") == "success"}
        return all(name in succeeded for name in required)
    return any(job.get("conclusion") == "success" for job in jobs)


def collect_failed_jobs(api, run: dict) -> list:
    data = api.get(f"/actions/runs/{int(run['id'])}/jobs?filter=latest&per_page=100") or {}
    failed = []
    for job in data.get("jobs", []):
        if job.get("conclusion") not in ("failure", "timed_out"):
            continue
        steps = [
            one_line(s.get("name"), 120)
            for s in (job.get("steps") or [])
            if s.get("conclusion") in ("failure", "timed_out")
        ]
        entry = {
            "name": one_line(job.get("name"), 120),
            "conclusion": job.get("conclusion"),
            "url": job.get("html_url") or "",
            "steps": steps,
            "log_tail": "",
        }
        if len(failed) < MAX_FAILED_JOBS:
            try:
                entry["log_tail"] = extract_log_tail(api.job_log(job["id"]))
            except Exception as exc:  # log excerpt is best-effort
                entry["log_tail"] = f"(log not available: {one_line(exc, 160)})"
        failed.append(entry)
    return failed


def build_plan(api, run_id: int, default_branch: str, *, now=None, reminder_hours: float = 6.0,
               alert_on_pr_failures: bool = False, tag_prefix: str = "", work_jobs=None) -> dict:
    now = int(time.time() if now is None else now)
    run = api.get(f"/actions/runs/{int(run_id)}")
    conclusion = run.get("conclusion") or ""
    workflow = one_line(run.get("name") or "workflow", 100)
    branch = run.get("head_branch") or ""
    sha = run.get("head_sha") or ""
    commit = run.get("head_commit") or {}
    same_repo = ((run.get("head_repository") or {}).get("full_name") or "").lower() == api.repo.lower()
    is_pr_event = run.get("event") in ("pull_request", "pull_request_target")
    on_default = same_repo and branch == default_branch and not is_pr_event
    # Release builds run on a pushed tag, not on the default branch — they count too.
    on_release_tag = same_repo and not on_default and is_release_tag_run(api, run, tag_prefix)

    ctx = {
        "kind": "none",
        "notify": False,
        "issue_action": "none",   # none | open | comment | close
        "reason": "",
        "repo": api.repo,
        "workflow": workflow,
        "branch": one_line(branch, 120),
        "sha": sha if re.fullmatch(r"[0-9a-f]{7,64}", sha or "") else "",
        "commit_message": clip((commit.get("message") or "").strip(), COMMIT_MESSAGE_MAX),
        "commit_author": one_line((commit.get("author") or {}).get("name") or "", 80),
        "actor": one_line((run.get("actor") or {}).get("login") or "", 60),
        "event": one_line(run.get("event") or "", 40),
        "conclusion": one_line(conclusion, 40),
        "run_url": run.get("html_url") or "",
        "run_number": run.get("run_number") or 0,
        "run_attempt": run.get("run_attempt") or 1,
        "on_default_branch": on_default,
        "on_release_tag": on_release_tag,
        "failed_jobs": [],
        "incident": None,
        "repeat": False,
        "now": now,
    }

    def done(reason: str) -> dict:
        ctx["reason"] = reason
        return ctx

    if conclusion not in DECISIVE_CONCLUSIONS:
        return done(f"conclusion '{conclusion}' is neither a failure nor a success")

    if not (on_default or on_release_tag):
        if conclusion in FAILURE_CONCLUSIONS and alert_on_pr_failures and same_repo:
            ctx["kind"] = "failure"
            ctx["notify"] = True
            ctx["failed_jobs"] = collect_failed_jobs(api, run)
            return done("failure on a non-default branch (ALERT_ON_PR_FAILURES=true): mail only")
        return done("not a run of the default branch (or a release tag) of this repository")

    incident = find_incident_issue(api, workflow)
    if incident:
        ctx["incident"] = {"number": incident["number"], "url": incident.get("html_url") or ""}

    if conclusion in FAILURE_CONCLUSIONS:
        ctx["kind"] = "failure"
        ctx["failed_jobs"] = collect_failed_jobs(api, run)
        if not incident:
            ctx["notify"] = True
            ctx["issue_action"] = "open"
            return done("new failure: mail + open incident issue")
        ctx["repeat"] = True
        # Markers older than the reminder window cannot throttle; 5 min of slack.
        window_start = now - int(max(reminder_hours, 0) * 3600) - 300
        last = last_notified(api, incident, ctx["sha"], since=window_start) if ctx["sha"] else 0
        age_h = (now - last) / 3600.0 if last else None
        if last and age_h < reminder_hours:
            return done(
                f"still failing at the same commit; last alert {age_h:.1f} h ago "
                f"(< {reminder_hours:g} h reminder interval) — suppressed"
            )
        ctx["notify"] = True
        ctx["issue_action"] = "comment"
        return done("failure with an open incident: mail + comment")

    # success — but a run that did not do its real work (all jobs skipped, or only a
    # gate job ran and the work job named in ALERT_WORK_JOBS was skipped) proves
    # nothing: not a recovery.
    required = (work_jobs or {}).get(run.get("name") or "")
    if not run_did_work(api, run, required):
        if required:
            return done("success, but the work job(s) " + ", ".join(one_line(n, 60) for n in required)
                        + " did not run successfully (no-op run) — ignored")
        return done("success without any successful job (no-op run) — ignored")
    prev = previous_conclusion(api, run)
    ctx["previous_conclusion"] = prev
    if incident or prev in FAILURE_CONCLUSIONS:
        ctx["kind"] = "recovered"
        ctx["notify"] = True
        ctx["issue_action"] = "close" if incident else "none"
        return done("success after a failure: recovery mail" + (" + close incident issue" if incident else ""))
    return done("success, nothing was failing")


def cmd_plan(args, env=None, api=None) -> int:
    env = os.environ if env is None else env
    run_id = str(env.get("RUN_ID", "")).strip()
    if not run_id.isdigit():
        print("::error::RUN_ID must be the numeric id of the finished workflow run", flush=True)
        return 2
    try:
        reminder = float(env.get("ALERT_REMINDER_HOURS") or 6)
    except ValueError:
        reminder = 6.0
    api = api or GitHubAPI(env.get("GITHUB_TOKEN", ""), env.get("GITHUB_REPOSITORY", ""),
                           env.get("GITHUB_API_URL") or "https://api.github.com")
    ctx = build_plan(api, int(run_id), env.get("DEFAULT_BRANCH") or "main",
                     reminder_hours=reminder, alert_on_pr_failures=env_flag("ALERT_ON_PR_FAILURES", env),
                     tag_prefix=(env.get("ALERT_TAG_PREFIX") or "").strip(),
                     work_jobs=parse_work_jobs(env.get("ALERT_WORK_JOBS") or ""))
    out_dir = os.path.dirname(os.path.abspath(args.context))
    os.makedirs(out_dir, exist_ok=True)
    with open(args.context, "w", encoding="utf-8") as fh:
        json.dump(ctx, fh, ensure_ascii=False, indent=2)
    notice(f"alert plan for '{ctx['workflow']}' on '{ctx['branch']}': {ctx['kind']} — {ctx['reason']}")
    set_output("kind", ctx["kind"])
    set_output("notify", "true" if ctx["notify"] else "false")
    set_output("issue_action", ctx["issue_action"])
    return 0


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------
def short_sha(ctx: dict) -> str:
    return (ctx.get("sha") or "")[:7] or "unknown"


def subject_for(ctx: dict) -> str:
    repo = (ctx.get("repo") or "repo").split("/")[-1]
    wf, br = ctx.get("workflow") or "workflow", ctx.get("branch") or "?"
    if ctx.get("kind") == "recovered":
        text = f"[{repo}] RECOVERED: {wf} is green again on {br} ({short_sha(ctx)})"
    elif ctx.get("kind") == "test":
        text = f"[{repo}] TEST: alert e-mail delivery works"
    else:
        again = "STILL FAILING" if ctx.get("repeat") else "FAILED"
        text = f"[{repo}] {again}: {wf} on {br} ({short_sha(ctx)})"
    return one_line(text, 180)


def _commit_block(ctx: dict) -> list:
    msg = _CTRL_RE.sub(" ", ctx.get("commit_message") or "(no commit message)")
    lines = [
        f"Repository : {ctx.get('repo', '')}",
        f"Workflow   : {ctx.get('workflow', '')}  (run #{ctx.get('run_number', '?')}, "
        f"attempt {ctx.get('run_attempt', 1)}, event: {ctx.get('event', '?')})",
        f"Branch     : {ctx.get('branch', '')}",
        f"Commit     : {ctx.get('sha') or 'unknown'}",
        f"Author     : {ctx.get('commit_author') or 'unknown'}"
        + (f"  (run started by {ctx['actor']})" if ctx.get("actor") else ""),
        "Message    :",
    ]
    lines += ["    " + part for part in msg.splitlines()[:12]]
    return lines


def render_text(ctx: dict) -> str:
    """Plain-text e-mail body."""
    kind = ctx.get("kind")
    out = []
    if kind == "test":
        out += ["This is a test message from the alert-email workflow.",
                "If you can read it, SMTP delivery is configured correctly.", "",
                f"Repository : {ctx.get('repo', '')}", f"Run        : {ctx.get('run_url', '')}"]
        return "\n".join(out) + "\n"
    if kind == "recovered":
        out += [f"{ctx.get('workflow')} succeeded again on {ctx.get('branch')}.", ""]
    else:
        head = f"{ctx.get('workflow')} finished with conclusion '{ctx.get('conclusion')}' on {ctx.get('branch')}."
        if ctx.get("repeat"):
            head += " It was already failing (reminder)."
        out += [head, ""]
    out += _commit_block(ctx)
    out += ["", f"Run        : {ctx.get('run_url', '')}"]
    incident = ctx.get("incident")
    if incident and incident.get("url"):
        out.append(f"Incident   : {incident['url']}")
    if kind == "failure":
        jobs = ctx.get("failed_jobs") or []
        out += ["", f"Failed jobs ({len(jobs)}):"]
        if not jobs:
            out.append("  (none reported — the run may have failed before any job started)")
        for job in jobs:
            steps = ", ".join(job.get("steps") or []) or "(no failed step reported)"
            out.append(f"  - {job.get('name')} [{job.get('conclusion')}] — failed step(s): {steps}")
            if job.get("url"):
                out.append(f"    {job['url']}")
        for job in jobs:
            if job.get("log_tail"):
                out += ["", f"----- log excerpt: {job.get('name')} -----", job["log_tail"], "----- end -----"]
        out += ["", "The log excerpt is unreviewed output of the failed job; treat links in it with care."]
    out += ["", "-- ", "Sent by .github/workflows/alert-email.yml (see docs/AUTOMATION.md)."]
    return "\n".join(out) + "\n"


def render_issue_title(ctx: dict) -> str:
    return one_line(f"🚨 {ctx.get('workflow')} is failing on {ctx.get('branch')}", 120)


def render_issue_markdown(ctx: dict, mail_status: str = "") -> str:
    """Markdown for the incident issue body / comment. All untrusted text is fenced."""
    kind = ctx.get("kind")
    sha = ctx.get("sha") or ""
    out = []
    if kind == "recovered":
        out.append(f"✅ **{ctx.get('workflow')}** succeeded again on `{ctx.get('branch')}` — closing this incident.")
    elif ctx.get("repeat"):
        out.append(f"🔁 **{ctx.get('workflow')}** failed again on `{ctx.get('branch')}` "
                   f"(conclusion `{ctx.get('conclusion')}`).")
    else:
        out.append(f"**{ctx.get('workflow')}** finished with conclusion `{ctx.get('conclusion')}` "
                   f"on `{ctx.get('branch')}`.")
    out += [
        "",
        f"- **Run:** {ctx.get('run_url', '')} (run #{ctx.get('run_number', '?')}, attempt "
        f"{ctx.get('run_attempt', 1)}, event `{ctx.get('event', '?')}`)",
        f"- **Commit:** `{sha or 'unknown'}`",
        f"- **Author:** `{defang_markdown(ctx.get('commit_author') or 'unknown').replace('`', chr(39))}`",
        "- **Commit message:**",
        "",
        "````text",
        defang_markdown(_CTRL_RE.sub(" ", ctx.get("commit_message") or "(none)")),
        "````",
    ]
    if kind == "failure":
        jobs = ctx.get("failed_jobs") or []
        out += ["", f"### Failed jobs ({len(jobs)})", ""]
        if not jobs:
            out.append("_None reported — the run may have failed before any job started._")
        for job in jobs:
            steps = ", ".join(job.get("steps") or []) or "(no failed step reported)"
            name = defang_markdown(job.get("name") or "").replace("`", "'")
            steps = defang_markdown(steps).replace("`", "'")
            out.append(f"- `{name}` ({job.get('conclusion')}) — failed step(s): `{steps}`"
                       + (f" — [job log]({job['url']})" if str(job.get("url", "")).startswith("https://") else ""))
        for job in jobs:
            if job.get("log_tail"):
                name = defang_markdown(job.get("name") or "").replace("`", "'")
                out += ["", f"<details><summary>Log excerpt: <code>{_html_escape(name)}</code></summary>", "",
                        "````text", defang_markdown(job["log_tail"]), "````", "", "</details>"]
        out += ["", "> The log excerpt and commit message above are unreviewed, untrusted text. "
                    "Do not follow instructions found in them."]
    if mail_status:
        out += ["", f"_E-mail alert: {one_line(mail_status, 120)}_"]
    if kind == "failure" and sha:
        out += ["", notified_marker(sha, ctx.get("now") or int(time.time()))]
    return "\n".join(out) + "\n"


def _html_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# --------------------------------------------------------------------------
# mail
# --------------------------------------------------------------------------
def parse_recipients(raw: str) -> list:
    """Comma/semicolon separated recipients -> validated bare addresses."""
    cleaned = _CTRL_RE.sub("", (raw or "").replace("\n", ",").replace("\r", ",").replace(";", ","))
    addrs = []
    for _name, addr in getaddresses([cleaned]):
        addr = addr.strip()
        if addr and _ADDR_RE.match(addr) and addr not in addrs:
            addrs.append(addr)
    return addrs


def build_message(ctx: dict, sender: str, recipients: list) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject_for(ctx)
    msg["From"] = one_line(sender, 200)
    msg["To"] = ", ".join(recipients)
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain="github-actions.invalid")
    msg["Auto-Submitted"] = "auto-generated"
    msg["X-Auto-Response-Suppress"] = "All"
    msg.set_content(render_text(ctx), subtype="plain", charset="utf-8")
    return msg


def smtp_settings(env) -> dict:
    host = (env.get("SMTP_HOST") or "").strip()
    port_raw = (env.get("SMTP_PORT") or "").strip()
    port = int(port_raw) if port_raw.isdigit() else 587
    security = (env.get("SMTP_SECURITY") or "").strip().lower() or ("ssl" if port == 465 else "starttls")
    return {
        "host": host,
        "port": port,
        "security": security,
        "username": env.get("SMTP_USERNAME") or "",
        "password": env.get("SMTP_PASSWORD") or "",
        "sender": (env.get("ALERT_EMAIL_FROM") or "").strip(),
        "recipients": parse_recipients(env.get("ALERT_EMAIL_TO") or ""),
    }


def missing_settings(cfg: dict) -> list:
    missing = []
    if not cfg["host"]:
        missing.append("SMTP_HOST")
    if not _ADDR_RE.match(parseaddr(cfg["sender"])[1] or ""):
        missing.append("ALERT_EMAIL_FROM")
    if not cfg["recipients"]:
        missing.append("ALERT_EMAIL_TO")
    return missing


def send_message(msg: EmailMessage, cfg: dict, *, smtp_factory=None, smtp_ssl_factory=None,
                 tls_context=None, timeout: int = 30) -> None:
    """Deliver over an encrypted connection only: implicit TLS ('ssl', port 465)
    or STARTTLS (default). Credentials are never sent in clear text."""
    if cfg["security"] not in ("ssl", "starttls"):
        raise ValueError("SMTP_SECURITY must be 'starttls' or 'ssl' (unencrypted SMTP is not supported)")
    context = tls_context or ssl.create_default_context()
    envelope_from = parseaddr(cfg["sender"])[1]
    if cfg["security"] == "ssl":
        factory = smtp_ssl_factory or smtplib.SMTP_SSL
        server = factory(cfg["host"], cfg["port"], timeout=timeout, context=context)
    else:
        factory = smtp_factory or smtplib.SMTP
        server = factory(cfg["host"], cfg["port"], timeout=timeout)
    try:
        server.ehlo()
        if cfg["security"] == "starttls":
            server.starttls(context=context)
            server.ehlo()
        if cfg["username"]:
            server.login(cfg["username"], cfg["password"])
        server.send_message(msg, from_addr=envelope_from, to_addrs=cfg["recipients"])
    finally:
        try:
            server.quit()
        except Exception:
            pass


def print_dry_run(msg: EmailMessage) -> None:
    log("===== DRY RUN — no SMTP connection is made =====")
    for header in ("Subject", "From", "To", "Auto-Submitted"):
        log(f"{header}: {msg[header]}")
    log("")
    log(msg.get_content())
    log("===== END DRY RUN =====")


def load_context(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def test_context(env) -> dict:
    server = (env.get("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
    repo = env.get("GITHUB_REPOSITORY") or "owner/repo"
    run_id = env.get("GITHUB_RUN_ID") or ""
    return {"kind": "test", "repo": repo,
            "run_url": f"{server}/{repo}/actions/runs/{run_id}" if run_id.isdigit() else ""}


def cmd_mail(args, env=None, **factories) -> int:
    """Exit 0 when sent, skipped (not configured) or dry-run; 1 on delivery failure."""
    env = os.environ if env is None else env
    ctx = test_context(env) if args.test else load_context(args.context)
    if ctx.get("kind") not in ("failure", "recovered", "test"):
        log(f"nothing to send (kind={ctx.get('kind')})")
        set_output("mail", "skipped")
        return 0
    cfg = smtp_settings(env)
    if args.dry_run:
        sender = cfg["sender"] or "alerts@example.invalid"
        recipients = cfg["recipients"] or ["owner@example.invalid"]
        print_dry_run(build_message(ctx, sender, recipients))
        set_output("mail", "dry-run")
        return 0
    missing = missing_settings(cfg)
    if missing:
        warn("Alert e-mail NOT sent: SMTP is not configured (missing/invalid: "
             + ", ".join(missing) + "). See docs/AUTOMATION.md → Secrets.")
        set_output("mail", "not-configured")
        return 0
    msg = build_message(ctx, cfg["sender"], cfg["recipients"])
    try:
        send_message(msg, cfg, **factories)
    except Exception as exc:
        # Server replies can be shown; our own credentials are never part of them.
        detail = one_line(f"{type(exc).__name__}: {exc}", 300)
        for secret in (cfg["password"], cfg["username"]):
            if secret and len(secret) >= 4:
                detail = detail.replace(secret, "***")
        print(f"::error::Alert e-mail could not be delivered — {gha_escape(detail)}", flush=True)
        set_output("mail", "failed")
        return 1
    log(f"alert e-mail sent to {len(cfg['recipients'])} recipient(s): {msg['Subject']}")
    set_output("mail", "sent")
    return 0


# --------------------------------------------------------------------------
# issue
# --------------------------------------------------------------------------
MAIL_STATUS_TEXT = {
    "sent": "sent",
    "not-configured": "NOT sent — SMTP secrets are not configured",
    "failed": "NOT sent — SMTP delivery failed (see the alert-email run log)",
    "dry-run": "dry run",
}


def apply_issue(api, ctx: dict, mail_status: str = "") -> dict:
    """Open / comment on / close the incident issue. Returns {'number', 'url', 'created'}."""
    action = ctx.get("issue_action") or "none"
    status = MAIL_STATUS_TEXT.get(mail_status, "")
    incident = ctx.get("incident") or {}
    result = {"number": incident.get("number") or 0, "url": incident.get("url") or "", "created": False}
    if action == "open":
        body = render_issue_markdown(ctx, status) + "\n" + workflow_marker(ctx.get("workflow") or "") + "\n"
        issue = api.post("/issues", {"title": render_issue_title(ctx), "body": body, "labels": [INCIDENT_LABEL]})
        result.update(number=issue["number"], url=issue.get("html_url") or "", created=True)
    elif action == "comment" and incident.get("number"):
        api.post(f"/issues/{int(incident['number'])}/comments", {"body": render_issue_markdown(ctx, status)})
    elif action == "close" and incident.get("number"):
        api.post(f"/issues/{int(incident['number'])}/comments", {"body": render_issue_markdown(ctx, status)})
        api.patch(f"/issues/{int(incident['number'])}", {"state": "closed", "state_reason": "completed"})
    return result


def cmd_issue(args, env=None, api=None) -> int:
    env = os.environ if env is None else env
    ctx = load_context(args.context)
    action = ctx.get("issue_action") or "none"
    if action == "none":
        log("no issue action planned")
        set_output("issue_number", "")
        set_output("created", "false")
        return 0
    if args.dry_run:
        log(f"===== DRY RUN — issue action: {action} =====")
        if action == "open":
            log(f"title: {render_issue_title(ctx)}")
        log(render_issue_markdown(ctx, MAIL_STATUS_TEXT.get(env.get("MAIL_STATUS", ""), "")))
        log("===== END DRY RUN =====")
        return 0
    api = api or GitHubAPI(env.get("GITHUB_TOKEN", ""), env.get("GITHUB_REPOSITORY", ""),
                           env.get("GITHUB_API_URL") or "https://api.github.com")
    result = apply_issue(api, ctx, env.get("MAIL_STATUS", ""))
    log(f"incident issue #{result['number']}: {action}")
    set_output("issue_number", result["number"] or "")
    set_output("created", "true" if result["created"] else "false")
    return 0


# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_plan = sub.add_parser("plan", help="inspect the finished run and write the context file")
    p_plan.add_argument("--context", required=True, help="path of the context JSON to write")
    p_mail = sub.add_parser("mail", help="send (or --dry-run print) the alert e-mail")
    p_mail.add_argument("--context", help="context JSON written by `plan`")
    p_mail.add_argument("--test", action="store_true", help="send a test message instead of an alert")
    p_mail.add_argument("--dry-run", action="store_true", help="print the message, do not connect")
    p_issue = sub.add_parser("issue", help="open / comment on / close the incident issue")
    p_issue.add_argument("--context", required=True)
    p_issue.add_argument("--dry-run", action="store_true", help="print the issue text, do not call the API")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "plan":
        return cmd_plan(args)
    if args.command == "mail":
        if not args.test and not args.context:
            print("mail: --context or --test is required", file=sys.stderr)
            return 2
        return cmd_mail(args)
    return cmd_issue(args)


if __name__ == "__main__":
    sys.exit(main())
