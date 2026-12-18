# Integration tests (marker `db`)

The 8 `db`-marked files in `tests/` are round-trip tests of the console's data layer
(importer, listas, propuestas, usuarios, editor de registros). Historically they only ran
against the **DEV** Supabase project; since 2026-12-07 they also run against a **local
ephemeral Postgres**, so they execute on any machine and in CI — no credentials, and no
way to touch Supabase.

## Run them

```bash
scripts/integration_db.sh              # whole suite: unit + db
scripts/integration_db.sh -k lista     # extra args go to pytest
```

The script creates `.venv-integration/` (Python 3.12, app requirements + pytest +
[`pgserver`](https://pypi.org/project/pgserver/)), boots a throwaway PostgreSQL 16 in a
temp dir (unix socket — no root, no Docker, no ports), applies
`tests/integration/00_shim.sql + 10_schema.sql + 20_seed.sql`, exports
`DATABASE_URL` + `INTEGRATION_DB_OK=1`, runs `pytest tests/`, and deletes the server.

In CI (`.github/workflows/ci.yml`, job `integration`) the same harness runs against a
`postgres:17` service container via `INTEGRATION_DSN` (whose `public` schema it drops
and recreates) — `pgserver` is not needed there.

## Safety model (`tests/_db_guard.py`)

Each db file calls `require_db()`, which accepts exactly two things:

1. `INTEGRATION_DB_OK=1` **and** a `DATABASE_URL` pointing at localhost/a unix socket —
   the ephemeral DB;
2. otherwise, a DSN (env or the historical `../supabase-backend/.env` /
   `../Planning/supabase/.env`) containing the **DEV** project ref `pxxqumcvkoltbjubyvod`.

Anything else — prod included — is refused with an assert. No DSN at all → the module
skips, so plain `pytest -m "not db"` stays green anywhere (db files skipped).

`tests/conftest.py` adds a second, suite-wide belt: it sets `CONSOLE_NO_DOTENV=1`, which
makes `console_config` / `form_builder` ignore `.env` files altogether. The developer
`.env` at the repo root points at **prod**; with the flag a test can only reach a
database through an explicit `DATABASE_URL` in the process environment — i.e. the
harness above or `require_db()`. Don't remove it.

The db files are script-style on purpose (asserts run at module import); each ends with a
`test_db_module_ran` sentinel so the pass shows up in pytest's report.
`test_proposals_review.py` is the exception: its body is a real test function
(`test_proposal_round_trip`) — the old `__main__` guard meant pytest collected the file
but never executed it.

## What the local schema is — and is not

`tests/integration/10_schema.sql` is **derived**, not the authoritative schema. The real
migrations live in the `supabase-backend` repo, which is **not on GitHub under
`PronaturaNoroeste/`** (checked 2026-12-07 — only report-automation, catalog-review-app
and capture-app exist there); the only machine-readable schema sources here are
`docs/Diccionario_de_Datos.md` (generated from migrations 0001–0016) and the console
code's own SQL, from which the DDL was reconstructed (enums, FK graph — the console
discovers FKs via `information_schema` — lifecycle columns, the 0017 nullable
`tiempo_efectivo_pesca_h`, the 0018 `cat_tipo_arte` whitelist, UNIQUEs).

Honest limits of a local run:

- **RLS is not exercised** — the 32 prod policies aren't recreated and tests connect as
  superuser (the console's own DSN bypasses RLS too, so this matches console behavior,
  but it is not a security test).
- **No RPCs** — `crear_faena_completa` / `merge_catalog_by_name` live in the migrations;
  no current console test calls them (the tablet-side e2e lived in the migrations repo).
- **No Supabase Auth** — `SUPABASE_URL/ANON_KEY` are stubbed; nothing calls GoTrue
  (`users_admin.create_usuario` is pure SQL).
- **Geometry columns are TEXT stubs** (no PostGIS in the pgserver wheel); PG 16 locally
  vs 17 in CI vs Supabase's version.
- Divergence risk: if a real migration changes a column the tests touch, this schema
  must follow. When the migrations repo is reachable, set `MIGRATIONS_DIR=/path/to/migrations`
  and the harness applies the real chain (after `00_shim.sql`) instead of `10_schema.sql`
  — that's the intended end state; `10_schema.sql` is the stopgap that keeps integration
  coverage running until then.

## First executions worth knowing about (2026-12-07)

- `test_users_formato.py` — fixed earlier the same day but never executed (no dev DSN on
  this machine) — **passes** against the derived schema, published-form fixture included.
- `test_proposals_review.py` — had never run under pytest at all (see above) — passes.
- All 8 db files pass: `29 passed` for the full suite.
