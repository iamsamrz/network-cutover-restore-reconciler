"""Verify a two-site approved restore with released approval and check tools."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys

EXAMPLES = Path(__file__).resolve().parent
RECONCILER = EXAMPLES.parent / "reconciler.py"


def run(script, *args, code=0):
    result = subprocess.run([sys.executable, str(script), *map(str, args)],
                            capture_output=True, text=True, check=False)
    if result.returncode != code:
        raise RuntimeError(f"{script.name}: expected {code}, got {result.returncode}\n"
                           f"{result.stdout}\n{result.stderr}")
    return result.stdout


def replay(args):
    fixtures = args.analyzer.resolve().parent / "examples"
    restored = fixtures / "label-only" / "restore"
    expected = restored / "restored-baseline"
    root = args.output
    root.mkdir()
    approval = root / "approval.json"
    common = ["--analyzer", args.analyzer, "--active", fixtures / "active", "--restore", restored,
              "--recovery-option", "parallel-validation", "--minimum-slack-seconds", "120"]
    run(args.gate, "draft", *common, "--reviewer", "Fictional change reviewer", "--output", approval)
    decision = root / "decision"
    run(args.gate, "check", *common, "--approval", approval, "--output", decision)

    active = root / "active"
    shutil.copytree(expected, active)
    changed = root / "changed-active"
    shutil.copytree(expected, changed)
    (changed / "summary.json").write_text('{"report_title":"Unapproved revision"}\n', encoding="utf-8")
    (changed / "handoff.json").unlink()
    (changed / "extra.json").write_text('{}\n', encoding="utf-8")

    reports = root / "reports"
    reports.mkdir()
    cases = [
        ("healthy", active, "healthy", "restore_verified", None),
        ("missing", active, "missing", "keep_open", "Observation missing"),
        ("stale", active, "stale", "keep_open", "Observation is stale"),
        ("failing", active, "failing", "keep_open", "Differs from expectation"),
        ("mismatch", changed, "healthy", "baseline_mismatch", None),
    ]
    for name, baseline, observation, status, reason in cases:
        output = reports / name
        stdout = run(RECONCILER, "--approval", decision / "verdict.json", "--expected", expected,
                     "--active", baseline, "--observations", EXAMPLES / f"{observation}.json",
                     "--rules", EXAMPLES / "rules.json", "--evaluator", args.evaluator,
                     "--restored-at", "2026-12-20T04:00:00Z", "--at", "2026-12-20T04:03:00Z",
                     "--output", output, code=int(status != "restore_verified"))
        verdict = json.loads(stdout)
        assert verdict["status"] == status, name
        assert verdict == json.loads((output / "verdict.json").read_bytes()), name
        receipt = (output / "receipt.md").read_text(encoding="utf-8")
        assert status.replace("_", " ").upper() in receipt, name
        if reason is not None:
            assert [(item["check"], item["reason"]) for item in verdict["open_checks"]] == [
                ("Site B optics", reason)
            ], name
            assert f"Site B optics. {reason}." in receipt, name
        else:
            assert verdict["open_checks"] == [], name
        changes = [(item["report"], item["change"]) for item in verdict["report_changes"]]
        if name == "mismatch":
            assert changes == [("extra.json", "added"), ("handoff.json", "removed"),
                               ("summary.json", "modified")], name
            for report, change in changes:
                assert f"{change.title()}: {report}" in receipt, name
        else:
            assert changes == [], name
        print(f"{name}: {status}" + (f" ({reason})" if reason else ""))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("analyzer", "gate", "evaluator", "output"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    replay(parser.parse_args())
