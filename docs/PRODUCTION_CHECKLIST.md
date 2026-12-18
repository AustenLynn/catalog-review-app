# Production checklist — owner actions to go live

Everything below needs a human with owner/admin rights (it costs money, grants
access, or handles a secret). The code side is done; nothing here has been
applied. Work top to bottom — later steps need the outputs of earlier ones.
Background: [`../infra/README.md`](../infra/README.md) (infra),
[`RUNBOOK.md`](RUNBOOK.md) (operations), [`../DEPLOY.md`](../DEPLOY.md) (the stack).

Status today: CI runs and is the deploy gate; the Deploy workflow is **disabled**
(`DEPLOY_ENABLED` unset → every run ends green with "Deploy skipped — not
configured"); Terraform is validated but **not applied**.

## 1. Decisions (block everything else)

- [ ] **AWS account** — confirm the account/profile the infra should live in
      (`infra/README.md` → *Decisions pending*).
- [ ] **Domain** — the console hostname (`console_domain`) and its zone
      (`zone_name`; `create_zone` true = new Route 53 zone, false = existing).
- [ ] **Instance size** — `small_3_0` (2 GB, recommended) vs `micro_3_0`.
- [ ] **Who approves deploys** — at least one GitHub user for the `production`
      environment (two if you want "author ≠ approver").

## 2. Infrastructure (AWS)

- [ ] `infra/terraform.tfvars` filled (`ssh_public_key`, `console_domain`,
      `zone_name`, `create_zone`, `alert_email`; optional `bundle_id`,
      `monthly_budget_usd`, `ssh_allowed_cidrs`).
- [ ] Lightsail contact method created **and its e-mail verified**
      (or `enable_lightsail_alarms = false`).
- [ ] `terraform init && terraform plan` reviewed → **`terraform apply`**.
- [ ] SNS subscription e-mail confirmed (alarms are silent until you click it).
- [ ] **DNS**: if `create_zone = true`, set the registrar's NS records to
      `terraform output zone_name_servers`; wait until
      `dig +short <console_domain>` returns `terraform output static_ip`.
      Caddy cannot get a certificate before this resolves.
- [ ] Keep `infra/terraform.tfstate` somewhere safe (it holds the backup IAM
      secret) or move to the S3 backend commented in `infra/versions.tf`.

## 3. The server (SSH as `deploy@<static_ip>`)

- [ ] `/opt/console/backup.env` — fill `AWS_ACCESS_KEY_ID` /
      `AWS_SECRET_ACCESS_KEY` from `terraform output -raw backup_access_key_id`
      / `backup_secret_access_key`.
- [ ] First deploy by hand: `infra/README.md` step 5 (clones the repo), then
      create `/opt/console/app/.env` from `.env.example` with the **prod**
      values (`DATABASE_URL`, `SUPABASE_URL`, `SUPABASE_ANON_KEY`,
      `SUPABASE_SERVICE_ROLE_KEY`), `chmod 600`, and run
      `/opt/console/app/scripts/deploy.sh` again → "OK — … healthy".
- [ ] **Do not set `CONSOLE_ALLOW_BOOTSTRAP`** — prod already has admins.
- [ ] `https://<console_domain>` loads with a valid certificate;
      `https://<console_domain>/_stcore/health` answers `ok`;
      `https://<console_domain>/privacidad` shows the privacy notice.
- [ ] **Real-browser check** (the pinned dependency set has passed the test
      suite but has not served a live session yet): log in as an admin, open
      *Inicio*, *Descargar datos* → generate a preview, *Formularios*; watch
      `docker compose ps` for a restart. See RUNBOOK → *Dependency bumps*.
- [ ] First backup: `sudo -u deploy /opt/console/app/scripts/backup_db.sh`, then
      confirm the object exists in the bucket. Do one **restore drill** into a
      non-prod database (RUNBOOK → *Restore*).

## 4. GitHub — deploy key

Mint a key pair used **only** by GitHub Actions (not your personal key):

```bash
ssh-keygen -t ed25519 -N '' -C github-actions-deploy -f ./console_deploy_key
ssh deploy@<static_ip> 'cat >> ~/.ssh/authorized_keys' < ./console_deploy_key.pub
ssh-keyscan -t ed25519 <static_ip>        # → value for DEPLOY_KNOWN_HOSTS
# after storing the private key as a secret (below): shred -u ./console_deploy_key
```

## 5. GitHub — environment `production`

Settings → Environments → **New environment** → `production` (exact name):

- [ ] **Required reviewers**: the approver(s) from step 1. This is the manual
      gate: every deploy waits for one of them. **Not optional**: without
      required reviewers every green CI run on `main` deploys by itself, and the
      only thing between a merged change and production is the branch
      protection of step 7.
- [ ] **Deployment branches and tags** → *Selected branches and tags* → add
      `main` (no other branch can use the environment's secrets).
- [ ] Optional: *Prevent self-review*.

## 6. GitHub — secrets and variables (exact names)

**Secrets** — put them on the **`production` environment** (Environment secrets),
so they are only released to an approved deploy job on `main`. Repository-level
secrets also work, but are then readable by any workflow in the repo.

| Secret | Value |
|---|---|
| `DEPLOY_HOST` | `terraform output -raw static_ip` (or the hostname) |
| `DEPLOY_USER` | `deploy` |
| `DEPLOY_SSH_KEY` | contents of `console_deploy_key` (the private key, whole file) |
| `DEPLOY_KNOWN_HOSTS` | the `ssh-keyscan` line(s) from step 4 — optional but strongly recommended; without it the host key is trusted on first use, with a warning on every run |

**Variables** — Settings → Secrets and variables → Actions → *Variables* →
**Repository variables** (they must be repository-level: the job that reads
them runs before the environment gate):

| Variable | Value |
|---|---|
| `CONSOLE_DOMAIN` | the console hostname, no scheme — e.g. `consola.example.org`. Used for the post-deploy smoke check; if unset the check is skipped with a warning |
| `DEPLOY_ENABLED` | `true` — **set this last**. It is the switch: unset/anything else = Deploy runs end green with "Deploy skipped" |

No secret is needed for CI or Security (no tokens, no paid licences).
The Claude-automation / e-mail alert workflows have their own settings — see
`docs/AUTOMATION.md`.

## 7. GitHub — repository settings

- [ ] **Branch protection / ruleset for `main`** (Settings → Branches).
      **This is the control that keeps Claude-authored changes from reaching
      production unreviewed.** The Claude workflows (`docs/AUTOMATION.md`) open
      pull requests with fixes and tests; they have no merge tool and are told
      never to push to `main`, but only branch protection *enforces* that: the
      Claude GitHub App holds `contents: write` on this repository. With the
      rules below, a Claude PR needs a human approval and a green `ci-ok` to be
      merged, and only a merge to `main` can start a deploy (which then waits for
      the `production` reviewers of step 5).
  - Require a pull request before merging (1 approval; dismiss stale approvals).
  - Require status checks to pass → add **`ci-ok`** (the aggregate of every CI
    job). Recommended as well: **`pip-audit (requirements.txt)`** and
    **`gitleaks (full history)`** from the Security workflow.
  - Require branches to be up to date before merging.
  - Require conversation resolution; block force pushes and deletions.
  - Apply to administrators too ("Do not allow bypassing").
  - **Bypass list: empty.** In particular do **not** add the Claude GitHub App
    (`claude`), `github-actions` or any other app/bot as a bypass actor, and do
    not allow them to push to `main` or to dismiss reviews. Check it after
    installing the App: Settings → Rules → Rulesets → the `main` ruleset →
    *Bypass list*.
  - Verify: a PR opened by `claude[bot]` shows "Review required" and its merge
    button stays blocked until a human has approved and `ci-ok` is green.
- [ ] **Actions → General**: *Workflow permissions* = **Read repository contents**
      (every workflow here declares its own least-privilege `permissions:`);
      *Fork pull request workflows* = **Require approval for all outside
      collaborators** (the repo is public).
- [ ] **Code security**: enable **Dependabot alerts** and **Dependabot security
      updates** (version updates are already configured in
      `.github/dependabot.yml`), **Secret scanning** and **Push protection**.
- [ ] Decide whether the repo should stay **public**: `handoff.md` and
      `docs/RUNBOOK.md` name the Supabase project refs, the AWS account id and
      test login names. None is a credential, but it is a map.

## 8. Turn it on and prove it

- [ ] Set `DEPLOY_ENABLED=true`. Actions → **Deploy** → *Run workflow* (branch
      `main`, `ref` empty) → approve → green, summary shows
      "public smoke check: success".
- [ ] Merge a trivial PR: CI on `main` → Deploy starts by itself → approve → green.
- [ ] **Rollback drill**: Actions → Deploy → *Run workflow* → tick `rollback` →
      `deploy.sh --status` on the box shows the previous commit → run a normal
      deploy again to return to `main`.
- [ ] **Refused-deploy drill** (after the *second* deploy — the box runs the
      `deploy.sh` of the previous one): on the box hold the lock with
      `flock /tmp/console-deploy.lock sleep 300 &`, start a manual Deploy run →
      it ends red with "Another deploy is in progress", **no rollback step
      runs**, and `deploy.sh --status` still shows the same `current` commit.
- [ ] Route 53 health-check alarm: stop the console for a few minutes
      (`docker compose stop console`) and confirm the alarm e-mail arrives.

## 9. Follow-ups (not blocking go-live)

- [ ] **Streamlit upgrade** to clear the accepted Pillow advisories
      (`scripts/pip_audit_accepted.json`, expires **2027-03-31** — the Security
      workflow turns red after that). Native-stack bump: by hand, browser-verified.
- [ ] Push the `supabase-backend` migrations repo to GitHub (integration schema
      is derived until then — `docs/INTEGRATION_TESTS.md`).
- [ ] Legal placeholders in `docs/legal/` (domicilio, correo, fechas).
- [ ] Narrow `ssh_allowed_cidrs` if the admins have stable IPs. Note that
      GitHub-hosted runners deploy from changing IPs: narrowing port 22 breaks
      the Deploy workflow unless you move to a self-hosted runner or keep 22 open
      (key-only + fail2ban).
- [ ] Rotate the deploy key and the Supabase service-role key on a schedule
      (RUNBOOK → *Secret rotation*).
