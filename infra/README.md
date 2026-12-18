# Console infrastructure (Terraform — Lightsail + Route 53 + S3 backups)

One Lightsail box runs the Docker stack from the repo root (console + Caddy);
Route 53 serves DNS; an S3 bucket receives nightly `pg_dump`s of the Supabase
prod DB; alarms + a budget watch the whole thing. The DB itself stays on
Supabase — nothing here touches it except the backup cron.

**Nothing has been applied.** `terraform apply` starts billing — it is an
owner decision, as are the items under *Decisions pending* below.

## Costs (live API prices, 2026-12 — approximate, verify before applying)

| Resource | Monthly (USD) |
|---|---|
| Lightsail `small_3_0` (2 GB / 2 vCPU / 60 GB) — default | $12.00 |
| … or `micro_3_0` (1 GB, tight for pandas/pyarrow) | $7.00 |
| Lightsail static IP (attached) | $0.00 |
| Route 53 hosted zone + typical query volume | ~$0.60 |
| S3 backups (~33 MB/night, 180-day retention ≈ 6 GB) | ~$0.10 |
| Route 53 health check (HTTPS) + CloudWatch alarm | ~$1.10 |
| Lightsail alarms, SNS e-mail, CloudFormation, AWS Budgets | $0.00 |
| **Total (recommended config)** | **≈ $14/mo** |
| Domain registration, if a new one is needed | ~$13–15/yr |

## Decisions pending (owner)

1. **AWS account.** Current local credentials are IAM user `amdchallenge-dev`
   in account `339712712127`, whose only hosted zones are personal domains —
   confirm this is where Pronatura infra should live (or switch credentials).
2. **Instance size** — `small_3_0` $12/mo (recommended) vs `micro_3_0` $7/mo.
3. **Domain** — which `console_domain`/`zone_name`; register vs delegate.
4. **Apply** — the `terraform apply` itself.

## Bootstrap (once the decisions are made)

1. **Vars**: `cp terraform.tfvars.example terraform.tfvars` and fill (gitignored).
2. **Lightsail contact method** (prereq of the free Lightsail alarms — or set
   `enable_lightsail_alarms = false`):
   ```bash
   aws lightsail create-contact-method --region us-west-2 \
     --protocol Email --contact-endpoint <alert_email>
   # click the verification link AWS mails you
   ```
3. **Apply**: `terraform init && terraform plan` → review → `terraform apply`.
   Confirm the SNS subscription mail. If `create_zone = true`, set the
   registrar's NS records to `terraform output zone_name_servers` and wait for
   DNS before expecting a TLS cert.
4. **Server secrets** (SSH in as `deploy@$(terraform output -raw static_ip)`):
   - `/opt/console/backup.env` → fill `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`
     from `terraform output backup_access_key_id` / `backup_secret_access_key`.
   - `/opt/console/app/.env` → the 4 prod values per `../.env.example`
     (deploy.sh clones the repo on first run; create the file right after, or
     pre-create `/opt/console/app` and let the clone fail-retry).
5. **First deploy**: `ssh deploy@<ip> 'REPO_URL=https://github.com/PronaturaNoroeste/catalog-review-app.git bash -s' < ../scripts/deploy.sh`
   — or clone manually and run `/opt/console/app/scripts/deploy.sh`. Caddy
   provisions the Let's Encrypt cert on first boot (needs DNS already live).
6. **First backup**: `sudo -u deploy /opt/console/app/scripts/backup_db.sh`,
   then check the object exists in the bucket.
7. **GitHub CD** — secrets `DEPLOY_HOST` = static IP, `DEPLOY_USER` = `deploy`,
   `DEPLOY_SSH_KEY` = the private half of a key pair minted only for CI (append
   its public key to `/home/deploy/.ssh/authorized_keys`), `DEPLOY_KNOWN_HOSTS`;
   variables `CONSOLE_DOMAIN` and, last, `DEPLOY_ENABLED=true`. Exact steps,
   the `production` environment and branch protection:
   [`../docs/PRODUCTION_CHECKLIST.md`](../docs/PRODUCTION_CHECKLIST.md).

## Day-2

- Ops procedures (logs, restore, cert issues, alarm meanings): `../docs/RUNBOOK.md`.
- State is local (`terraform.tfstate`, gitignored — it contains the backup IAM
  secret). Keep it somewhere safe or move to the commented S3 backend.
- Changing `bundle_id` **replaces the instance**: take a manual backup first,
  re-do step 4 after, re-run deploy. The static IP + DNS follow automatically.
