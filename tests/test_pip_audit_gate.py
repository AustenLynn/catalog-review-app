"""Unit tests for scripts/pip_audit_gate.py (the Security workflow's verdict)."""
import datetime as dt
import importlib.util
import json
import pathlib

SCRIPTS = pathlib.Path(__file__).resolve().parent.parent / "scripts"
spec = importlib.util.spec_from_file_location("pip_audit_gate", SCRIPTS / "pip_audit_gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

ACC = {("pillow", "12.3.0"): {"package": "pillow", "version": "12.3.0",
                              "expires": "2027-03-31", "reason": "needs streamlit bump"}}


def _report(*deps):
    return {"dependencies": [{"name": n, "version": v,
                              "vulns": [{"id": i, "fix_versions": ["9.9"]} for i in ids]}
                             for n, v, ids in deps]}


def test_clean_report_passes():
    assert gate.evaluate(_report(("requests", "2.34.2", [])), ACC, dt.date(2026, 12, 17)) == ([], [])


def test_accepted_finding_is_a_note_until_it_expires():
    rep = _report(("Pillow", "12.3.0", ["CVE-1", "CVE-2"]))
    fails, notes = gate.evaluate(rep, ACC, dt.date(2027, 3, 31))
    assert fails == [] and len(notes) == 1 and "CVE-1, CVE-2" in notes[0]
    fails, notes = gate.evaluate(rep, ACC, dt.date(2027, 4, 1))
    assert len(fails) == 1 and "EXPIRED" in fails[0] and notes == []


def test_acceptance_is_per_version_and_per_package():
    fails, _ = gate.evaluate(_report(("pillow", "12.3.1", ["CVE-1"])), ACC, dt.date(2026, 12, 17))
    assert len(fails) == 1                       # a different pin needs its own decision
    fails, _ = gate.evaluate(_report(("urllib3", "2.8.0", ["CVE-9"])), ACC, dt.date(2026, 12, 17))
    assert len(fails) == 1 and fails[0].startswith("urllib3 2.8.0")


def test_committed_accept_list_is_valid_and_matches_a_real_pin():
    accepted = gate.load_accepted()
    reqs = (SCRIPTS.parent / "requirements.txt").read_text(encoding="utf-8")
    pins = {line.split("#")[0].strip() for line in reqs.splitlines() if "==" in line}
    for (name, version), entry in accepted.items():
        dt.date.fromisoformat(entry["expires"])
        assert entry["reason"].strip()
        assert f"{name}=={version}" in pins, f"stale acceptance: {name}=={version} is not pinned"


def test_main_exit_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps(_report(("requests", "2.34.2", []))))
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(_report(("urllib3", "2.8.0", ["CVE-9"]))))
    assert gate.main(["x", str(ok)]) == 0
    assert gate.main(["x", str(bad)]) == 1
    assert "FAIL      urllib3 2.8.0" in capsys.readouterr().out
    assert gate.main(["x", str(tmp_path / "missing.json")]) == 2
    assert gate.main(["x"]) == 2
