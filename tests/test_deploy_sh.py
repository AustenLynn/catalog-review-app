"""Behavioural tests for scripts/deploy.sh against a local git remote and a
stub `docker` — no Docker daemon, no network, nothing outside tmp_path.

The stub records every invocation and reports the container health written to
$FAKE_HEALTH_FILE, so the tests can drive "healthy" / "unhealthy" deploys.
"""
import os
import pathlib
import shutil
import subprocess
import textwrap

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "deploy.sh"
DEPLOY_WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"

# deploy.sh's documented exit codes (its header) — the Deploy workflow keys on them.
FAILED, UNTOUCHED, LOCKED = 1, 3, 4

pytestmark = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("git")), reason="needs bash + git")

DOCKER_STUB = textwrap.dedent("""\
    #!/usr/bin/env bash
    echo "docker $*" >> "$DOCKER_LOG"
    if [ "$1 $2 $3" = "compose ps -q" ]; then echo cid123; exit 0; fi
    if [ "$1" = inspect ]; then cat "$FAKE_HEALTH_FILE"; exit 0; fi
    if [ "$1 $2" = "compose run" ] && [ -n "${FAIL_CHOWN:-}" ]; then exit 1; fi
    if [ "$1 $2" = "compose build" ] && [ -n "${FAIL_BUILD:-}" ]; then exit 1; fi
    exit 0
    """)


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
                          ).stdout.strip()


class Box:
    """A fake server: upstream repo + app dir + deploy.env + stub docker."""

    def __init__(self, tmp: pathlib.Path):
        self.tmp = tmp
        self.upstream = tmp / "upstream"
        self.app = tmp / "opt" / "app"
        self.app.parent.mkdir(parents=True)
        self.upstream.mkdir()
        git(self.upstream, "init", "-q", "-b", "main")
        self.shas = [self.commit("one"), self.commit("two")]
        (tmp / "deploy.env").write_text("CONSOLE_DOMAIN=consola.example.org\n")
        bindir = tmp / "bin"
        bindir.mkdir()
        (bindir / "docker").write_text(DOCKER_STUB)
        (bindir / "docker").chmod(0o755)
        self.health = tmp / "health"
        self.health.write_text("healthy\n")
        self.log = tmp / "docker.log"
        self.env = {
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp),
            "REPO_URL": str(self.upstream), "APP_DIR": str(self.app),
            "DEPLOY_ENV": str(tmp / "deploy.env"), "LOCK_FILE": str(tmp / "lock"),
            "HEALTH_TRIES": "2", "HEALTH_SLEEP": "0",
            "DOCKER_LOG": str(self.log), "FAKE_HEALTH_FILE": str(self.health),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
        }

    def commit(self, text: str) -> str:
        (self.upstream / "file.txt").write_text(text)
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "-m", text)
        return git(self.upstream, "rev-parse", "HEAD")

    def run(self, *args, **extra):
        return subprocess.run(["bash", str(SCRIPT), *args], env={**self.env, **extra},
                              capture_output=True, text=True, timeout=60)

    def head(self) -> str:
        return git(self.app, "rev-parse", "HEAD")

    def state(self, name: str) -> str:
        f = self.app / ".git" / "console-deploy" / name
        return f.read_text().strip() if f.exists() else ""

    def docker_calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def first_deploy(self):
        r = self.run()                       # clones, then stops: no .env yet
        assert r.returncode == UNTOUCHED and ".env" in r.stderr, r.stderr
        (self.app / ".env").write_text("DATABASE_URL=x\n")
        r = self.run()
        assert r.returncode == 0, r.stderr
        return r


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def test_first_run_clones_requires_env_then_deploys(box):
    r = box.first_deploy()
    assert box.head() == box.shas[-1]
    assert "OK" in r.stdout and "consola.example.org" in r.stdout
    assert box.state("last-good") == box.shas[-1]
    assert box.state("previous") == ""                    # nothing to roll back to yet
    calls = box.docker_calls()
    assert "docker compose build console" in calls
    assert "docker compose up -d console caddy" in calls
    assert any(c.startswith("docker compose run --rm --no-deps --user 0:0 --cap-add CHOWN "
                            "--entrypoint chown console -R 10001:10001 /app/decisions")
               for c in calls)


def test_no_args_updates_to_branch_head_and_is_idempotent(box):
    box.first_deploy()
    new = box.commit("three")
    assert box.run().returncode == 0
    assert box.head() == new
    assert box.state("previous") == box.shas[-1]
    assert box.run().returncode == 0                      # same target again
    assert box.head() == new
    assert box.state("previous") == box.shas[-1], "a no-op re-run must not move the rollback point"


def test_local_edits_are_discarded(box):
    box.first_deploy()
    (box.app / "file.txt").write_text("hand-edited on the box")
    assert box.run().returncode == 0
    assert (box.app / "file.txt").read_text() == "two"


def test_explicit_ref_then_rollback(box):
    box.first_deploy()
    good = box.shas[-1]
    bad = box.commit("three")
    box.commit("four")                                    # main moved on past the tested commit
    r = box.run("--ref", bad)
    assert r.returncode == 0, r.stderr
    assert box.head() == bad, "must deploy the commit that was tested, not the branch head"
    assert box.state("previous") == good

    r = box.run("--rollback")
    assert r.returncode == 0, r.stderr
    assert box.head() == good
    assert box.state("last-good") == good
    assert "[rollback]" in r.stdout


def test_out_of_order_older_ref_does_not_downgrade(box):
    box.first_deploy()
    older = box.commit("three")
    newer = box.commit("four")
    assert box.run("--ref", newer).returncode == 0
    calls = len(box.docker_calls())
    r = box.run("--ref", older)                           # its CI finished late
    assert r.returncode == 0 and "older than the running" in r.stdout
    assert box.head() == newer and len(box.docker_calls()) == calls
    assert box.state("previous") == box.shas[-1]          # rollback point untouched

    r = box.run("--ref", older, "--allow-downgrade")      # a deliberate manual step back
    assert r.returncode == 0, r.stderr
    assert box.head() == older and box.state("previous") == newer


def test_positional_sha_and_short_sha(box):
    box.first_deploy()
    new = box.commit("three")
    assert box.run(new[:10]).returncode == 0
    assert box.head() == new


def test_unhealthy_deploy_fails_and_keeps_the_healthy_rollback_point(box):
    box.first_deploy()
    good = box.shas[-1]
    bad = box.commit("three")
    box.health.write_text("unhealthy\n")
    r = box.run("--ref", bad)
    assert r.returncode == FAILED
    assert "did NOT turn healthy" in r.stderr and "--rollback" in r.stderr
    assert box.state("last-good") == good                 # bad commit never recorded as good

    worse = box.commit("four")                            # a second bad deploy on top …
    assert box.run("--ref", worse).returncode == FAILED
    assert box.state("previous") == good                  # … still rolls back to the healthy one

    box.health.write_text("healthy\n")
    assert box.run("--rollback").returncode == 0
    assert box.head() == good


def test_rollback_works_when_the_remote_is_unreachable(box):
    box.first_deploy()
    good = box.shas[-1]
    assert box.run("--ref", box.commit("three")).returncode == 0
    shutil.rmtree(box.upstream)                           # "GitHub is down"
    r = box.run("--rollback")
    assert r.returncode == 0, r.stderr
    assert box.head() == good


def test_rollback_without_history_is_refused(box):
    box.first_deploy()
    r = box.run("--rollback")
    assert r.returncode == UNTOUCHED and "nothing to roll back" in r.stderr
    assert box.head() == box.shas[-1]


@pytest.mark.parametrize("ref", ["main", "--upload-pack=evil", "abc", "zzzzzzzz", "HEAD~1",
                                 "deadbeef; rm -rf /"])
def test_non_sha_refs_are_refused(box, ref):
    box.first_deploy()
    before = len(box.docker_calls())
    r = box.run("--ref", ref)
    assert r.returncode == UNTOUCHED
    assert len(box.docker_calls()) == before, "nothing may be built for a refused ref"


def test_commit_outside_the_branch_is_refused(box):
    box.first_deploy()
    git(box.upstream, "checkout", "-q", "-b", "feature")
    off = box.commit("not reviewed")
    git(box.upstream, "checkout", "-q", "main")
    git(box.app, "fetch", "-q", "origin", "feature")      # the object is even present locally
    r = box.run("--ref", off)
    assert r.returncode == UNTOUCHED and "not part of origin/main" in r.stderr
    assert box.head() == box.shas[-1]
    assert box.run("--ref", "0" * 40).returncode == UNTOUCHED   # unknown commit


def test_missing_console_domain_is_fatal(box):
    (box.tmp / "deploy.env").write_text("")
    r = box.run()
    assert r.returncode == UNTOUCHED and "CONSOLE_DOMAIN" in r.stderr


def test_chown_failure_is_only_a_warning_but_build_failure_is_fatal(box):
    box.first_deploy()
    new = box.commit("three")
    r = box.run(FAIL_CHOWN="1")
    assert r.returncode == 0 and "WARNING" in r.stderr
    newer = box.commit("four")
    r = box.run(FAIL_BUILD="1")
    assert r.returncode == FAILED
    assert "docker compose up -d console caddy" not in box.docker_calls()[-2:]
    assert box.state("last-good") == new and box.state("previous") == new
    assert newer != new


def test_status_and_help(box):
    box.first_deploy()
    r = box.run("--status")
    assert r.returncode == 0 and f"current:   {box.shas[-1]}" in r.stdout
    r = box.run("--help")
    assert r.returncode == 0 and "--rollback" in r.stdout
    assert box.run("--bogus").returncode == UNTOUCHED


def test_concurrent_deploy_is_refused(box):
    if not shutil.which("flock"):
        pytest.skip("no flock on this machine")
    box.first_deploy()
    holder = subprocess.Popen(["flock", str(box.tmp / "lock"), "sleep", "5"])
    try:
        import time
        time.sleep(0.5)
        before = (box.head(), box.state("previous"), box.state("last-good"), len(box.docker_calls()))
        r = box.run()
        assert r.returncode == LOCKED and "already running" in r.stderr
        r = box.run("--rollback")                         # a rollback must not barge in either
        assert r.returncode == LOCKED
        assert before == (box.head(), box.state("previous"), box.state("last-good"), len(box.docker_calls()))
        assert box.run("--status").returncode == 0        # read-only: never blocked by the lock
    finally:
        holder.kill()
        holder.wait()


# --- exit codes: "failed before anything changed" must be distinguishable -------------
def _snapshot(box):
    return (box.head(), box.state("previous"), box.state("last-good"), len(box.docker_calls()))


def test_failures_before_the_release_is_touched_exit_3_and_change_nothing(box):
    box.first_deploy()
    good = box.shas[-1]
    assert box.run("--ref", box.commit("three")).returncode == 0     # prod now on N, previous = N-1
    n = box.head()
    assert box.state("previous") == good
    snap = _snapshot(box)

    # commit that is not on origin/main
    git(box.upstream, "checkout", "-q", "-b", "feature")
    off = box.commit("not reviewed")
    git(box.upstream, "checkout", "-q", "main")
    r = box.run("--ref", off)
    assert r.returncode == UNTOUCHED and "untouched" in r.stderr, r.stderr
    assert _snapshot(box) == snap

    # CONSOLE_DOMAIN missing
    r = box.run("--ref", n, DEPLOY_ENV=str(box.tmp / "nope.env"))
    assert r.returncode == UNTOUCHED and _snapshot(box) == snap

    # .env missing
    (box.app / ".env").rename(box.app / ".env.away")
    r = box.run("--ref", n)
    assert r.returncode == UNTOUCHED and _snapshot(box) == snap
    (box.app / ".env.away").rename(box.app / ".env")

    # `git fetch` fails (a plain `set -e` abort inside the script, not a `die`)
    newer = box.commit("four")
    shutil.move(str(box.upstream), str(box.tmp / "upstream.away"))
    for args in (("--ref", newer), ()):
        r = box.run(*args)
        assert r.returncode == UNTOUCHED, (args, r.returncode, r.stderr)
        assert _snapshot(box) == snap
    shutil.move(str(box.tmp / "upstream.away"), str(box.upstream))

    # … and once the release IS being changed, a failure is the "roll back" code
    r = box.run("--ref", newer, FAIL_BUILD="1")
    assert r.returncode == FAILED and "untouched" not in r.stderr
    assert box.head() == newer and box.state("previous") == n


# --- the workflow's rollback step, run for real against the fake box -----------------
def _workflow_step_script(step_name: str) -> str:
    """The `run: |` block of a step of deploy.yml (plain text parsing: PyYAML is not
    a dependency of this repo)."""
    lines = DEPLOY_WORKFLOW.read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == f"- name: {step_name}")
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    assert not any(line.strip().startswith("- name:") for line in lines[start + 1:run])
    indent = len(lines[run]) - len(lines[run].lstrip()) + 2
    body = []
    for line in lines[run + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line[indent:])
    script = "\n".join(body) + "\n"
    assert "${{" not in script, "the step must take its inputs from env, not from expressions"
    return script


SSH_STUB = textwrap.dedent("""\
    #!/usr/bin/env bash
    # ssh <host> <remote command line>  →  run it locally (the "server" is this machine)
    echo "ssh $*" >> "$SSH_LOG"
    shift
    exec bash -c "$*"
    """)


class Runner:
    """Runs the workflow's rollback step the way the Actions runner would."""

    def __init__(self, box: Box):
        self.box = box
        (box.tmp / "bin" / "ssh").write_text(SSH_STUB)
        (box.tmp / "bin" / "ssh").chmod(0o755)
        self.ssh_log = box.tmp / "ssh.log"
        self.script = box.tmp / "rollback-step.sh"
        self.script.write_text(_workflow_step_script("Roll back (deploy or smoke check failed)"))

    def rollback_step(self, sha: str):
        out = self.box.tmp / "github_output"
        out.write_text("")
        self.ssh_log.write_text("")
        env = {**self.box.env, "SSH_LOG": str(self.ssh_log), "GITHUB_OUTPUT": str(out),
               "MODE": "auto", "SHA": sha, "CONSOLE_DOMAIN": "",      # empty → no public curl
               "REMOTE_DEPLOY": f"bash {SCRIPT}"}
        r = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(self.script)], env=env, capture_output=True, text=True, timeout=60)
        result = dict(line.split("=", 1) for line in out.read_text().splitlines()).get("result")
        return r, result, self.ssh_log.read_text()


def test_workflow_does_not_roll_back_a_healthy_release_it_never_changed(box):
    """H2: deploy of N+1 is refused before anything changes; prod (healthy, on N) must
    stay on N — `--rollback` would have reset it to N-1."""
    box.first_deploy()
    assert box.run("--ref", box.commit("three")).returncode == 0
    n, snap = box.head(), _snapshot(box)
    assert box.state("previous") == box.shas[-1], "there IS something a rollback would go back to"
    attempted = box.commit("four")
    r = box.run("--ref", attempted, DEPLOY_ENV=str(box.tmp / "nope.env"))
    assert r.returncode == UNTOUCHED                      # the workflow's `if:` already skips on this …

    # … and even if the step runs (old deploy.sh on the box, lost connection), it must not roll back
    r, result, ssh_log = Runner(box).rollback_step(attempted)
    assert r.returncode == 1 and result == "not-on-this-commit", r.stdout + r.stderr
    assert "--status" in ssh_log and "--rollback" not in ssh_log
    assert _snapshot(box) == snap and box.head() == n


def test_workflow_rolls_back_when_the_box_is_on_the_failed_commit(box):
    box.first_deploy()
    good = box.shas[-1]
    bad = box.commit("three")
    box.health.write_text("unhealthy\n")
    assert box.run("--ref", bad).returncode == FAILED
    assert box.head() == bad
    box.health.write_text("healthy\n")
    r, result, ssh_log = Runner(box).rollback_step(bad)
    assert result == "rolled-back", r.stdout + r.stderr
    assert "--rollback" in ssh_log and box.head() == good


def test_workflow_reports_a_held_lock_instead_of_a_failed_rollback(box):
    if not shutil.which("flock"):
        pytest.skip("no flock on this machine")
    box.first_deploy()
    bad = box.commit("three")
    assert box.run("--ref", bad, FAIL_BUILD="1").returncode == FAILED
    holder = subprocess.Popen(["flock", str(box.tmp / "lock"), "sleep", "5"])
    try:
        import time
        time.sleep(0.5)
        r, result, _ = Runner(box).rollback_step(bad)
        assert r.returncode == 1 and result == "locked", r.stdout + r.stderr
        assert "another deploy is running" in r.stdout and "AUTOMATIC ROLLBACK FAILED" not in r.stdout
        assert box.head() == bad
    finally:
        holder.kill()
        holder.wait()


def test_workflow_reports_unknown_state_when_the_box_cannot_be_asked(box):
    box.first_deploy()
    runner = Runner(box)
    (box.tmp / "bin" / "ssh").write_text("#!/usr/bin/env bash\necho \"ssh $*\" >> \"$SSH_LOG\"\nexit 255\n")
    r, result, ssh_log = runner.rollback_step(box.shas[-1])
    assert r.returncode == 1 and result == "unknown"
    assert "--rollback" not in ssh_log


def test_works_when_piped_over_stdin_like_the_infra_readme_does(box):
    r = subprocess.run(["bash", "-s"], stdin=open(SCRIPT), env=box.env, capture_output=True, text=True)
    assert r.returncode == UNTOUCHED and ".env" in r.stderr   # cloned, then asked for the .env
    (box.app / ".env").write_text("DATABASE_URL=x\n")
    r = subprocess.run(["bash", "-s"], stdin=open(SCRIPT), env=box.env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert box.head() == box.shas[-1]
