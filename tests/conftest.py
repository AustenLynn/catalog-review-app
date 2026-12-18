"""Suite-wide safety net (loaded by pytest before any test module).

The developer `.env` at the repo root points at the PRODUCTION database and
carries the service-role key. `CONSOLE_NO_DOTENV=1` makes console_config and
form_builder ignore `.env` files entirely, so a test can only ever reach a
database through an explicit DATABASE_URL in the process env — which only the
integration harness (scripts/integration_db.sh) or tests/_db_guard.py set.
"""
import os
import pathlib
import sys

os.environ["CONSOLE_NO_DOTENV"] = "1"
# Never-routable placeholders: modules import these names at import time.
os.environ.setdefault("SUPABASE_URL", "http://127.0.0.1:9")
os.environ.setdefault("SUPABASE_ANON_KEY", "test-anon-key")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "test-service-role-key")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
