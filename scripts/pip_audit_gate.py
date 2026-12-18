#!/usr/bin/env python3
"""Gate for `pip-audit -f json` output (used by .github/workflows/security.yml).

pip-audit alone is all-or-nothing: one unfixable advisory keeps the job red
forever and people stop looking at it. This wrapper fails only for findings that
are NOT in scripts/pip_audit_accepted.json — and for accepted ones whose
`expires` date has passed, so an accepted risk can't be forgotten.

  pip-audit -r requirements.txt --no-deps --disable-pip -f json -o audit.json || true
  python scripts/pip_audit_gate.py audit.json

Exit 0 = nothing new; 1 = unaccepted or expired findings; 2 = bad input.
Stdlib only. Prints GitHub workflow annotations when run in Actions.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sys

ACCEPTED = pathlib.Path(__file__).with_name("pip_audit_accepted.json")


def _norm(name: str) -> str:
    return name.lower().replace("_", "-")


def load_accepted(path: pathlib.Path = ACCEPTED) -> dict[tuple[str, str], dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {(_norm(a["package"]), a["version"]): a for a in data.get("accepted", [])}


def evaluate(report: dict, accepted: dict, today: dt.date) -> tuple[list[str], list[str]]:
    """Return (failures, notes) — human-readable lines."""
    failures, notes = [], []
    for dep in report.get("dependencies", []):
        vulns = dep.get("vulns") or []
        if not vulns:
            continue
        name, version = _norm(dep["name"]), dep.get("version", "?")
        ids = ", ".join(sorted(v["id"] for v in vulns))
        fixes = sorted({f for v in vulns for f in v.get("fix_versions", [])})
        line = (f"{name} {version}: {len(vulns)} advisories ({ids}); "
                f"fixed in: {', '.join(fixes) or 'no fix released'}")
        acc = accepted.get((name, version))
        if acc is None:
            failures.append(line)
            continue
        expires = dt.date.fromisoformat(acc["expires"])
        if today > expires:
            failures.append(f"{line} — acceptance EXPIRED on {expires} ({acc['reason']})")
        else:
            notes.append(f"{line} — accepted until {expires}: {acc['reason']}")
    return failures, notes


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        report = json.loads(pathlib.Path(argv[1]).read_text(encoding="utf-8"))
        accepted = load_accepted()
    except (OSError, ValueError, KeyError) as e:
        print(f"pip_audit_gate: cannot read input: {e}", file=sys.stderr)
        return 2
    failures, notes = evaluate(report, accepted, dt.date.today())
    gha = os.environ.get("GITHUB_ACTIONS") == "true"
    for n in notes:
        print(f"::warning title=Accepted vulnerable dependency::{n}" if gha else f"ACCEPTED  {n}")
    for f in failures:
        print(f"::error title=Vulnerable dependency::{f}" if gha else f"FAIL      {f}")
    if not failures:
        print(f"pip-audit gate: OK ({len(notes)} accepted finding(s), 0 new)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
