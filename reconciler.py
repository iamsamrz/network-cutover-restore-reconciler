"""Reconcile an approved cutover restore against the active baseline and site checks."""

import argparse
from datetime import datetime
import hashlib
from html import escape
import importlib.util
import json
from pathlib import Path
import re
import shutil
import sys


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)


def fingerprint(value):
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("timestamps require a UTC offset")
    date = datetime.fromisoformat(value.replace("Z", "+00:00") if value.endswith("Z") else value)
    if date.utcoffset() is None:
        raise ValueError("timestamps require a UTC offset")
    return date


def manifest(root):
    if not root.is_dir():
        raise ValueError(f"missing baseline directory: {root}")
    reports = {}
    for path in sorted(root.rglob("*.json")):
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"expected a regular JSON report: {path}")
        reports[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return reports


def approved_hash(verdict):
    if (verdict["status"] != "approved" or verdict["changed_binding_fields"] != []
            or not isinstance(verdict["approval_reviewer"], str) or not verdict["approval_reviewer"].strip()):
        raise ValueError("expected an approved Restore Approval Gate verdict")
    binding, impact = verdict["binding"], verdict["impact"]
    slack = impact["rollback_slack"]
    if (impact["status"] not in {"ready_for_review", "reapproval_required"}
            or slack["shortfall_seconds"] != 0 or slack["restored_seconds"] < slack["minimum_seconds"]
            or binding != {
                "active_baseline_sha256": impact["active_baseline_sha256"],
                "restored_baseline_sha256": impact["restored_baseline_sha256"],
                "impact_sha256": fingerprint(impact),
                "recovery_option": slack["option"],
                "minimum_slack_seconds": slack["minimum_seconds"],
            }):
        raise ValueError("approval verdict and impact binding disagree")
    for key in ("active_baseline_sha256", "restored_baseline_sha256"):
        if not isinstance(binding[key], str) or not re.fullmatch("[0-9a-f]{64}", binding[key]):
            raise ValueError("invalid baseline fingerprint in approval verdict")
    return binding["restored_baseline_sha256"]


def compare(expected, active):
    changes = []
    for name in sorted(expected.keys() | active.keys()):
        before, after = expected.get(name), active.get(name)
        if before != after:
            kind = "added" if before is None else "removed" if after is None else "modified"
            changes.append({"report": name, "change": kind, "expected_sha256": before, "active_sha256": after})
    return changes


def load_evaluator(path):
    spec = importlib.util.spec_from_file_location("cutover_check_evaluator", path.resolve())
    if spec is None or spec.loader is None:
        raise ValueError("expected a Check Evaluator Python file")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not callable(getattr(module, "evaluate", None)):
        raise ValueError("Check Evaluator provides no evaluate function")
    return module.evaluate


def site_checks(evaluate, rules, observations, restored_at, at):
    restored, evaluated = timestamp(restored_at), timestamp(at)
    if evaluated < restored:
        raise ValueError("check evaluation must be at or after the restore")
    results = evaluate(rules, observations, at)
    checks = []
    for name, (status, reason, expected, value, age) in sorted(results.items()):
        observation = observations.get(rules[name]["metric"])
        observed_at = observation["observed_at"] if observation is not None else None
        if status == "pass" and timestamp(observed_at) < restored:
            status, reason = "pending", "Observation predates the restore"
        checks.append({"check": name, "status": status, "reason": reason, "expected": expected,
                       "observed": value, "observed_at": observed_at, "age_seconds": age})
    return checks


def reconcile(verdict, expected, active, checks, restored_at, at):
    expected_hash = approved_hash(verdict)
    if fingerprint(expected) != expected_hash:
        raise ValueError("reference baseline does not match the approved restore fingerprint")
    changes = compare(expected, active)
    open_checks = [check for check in checks if check["status"] != "pass"]
    if changes:
        status = "baseline_mismatch"
    elif open_checks:
        status = "keep_open"
    else:
        status = "restore_verified"
    return {
        "status": status,
        "approval_verdict_sha256": fingerprint(verdict),
        "expected_baseline_sha256": expected_hash,
        "active_baseline_sha256": fingerprint(active),
        "restored_at": timestamp(restored_at).isoformat(),
        "evaluated_at": timestamp(at).isoformat(),
        "report_changes": changes,
        "open_checks": open_checks,
        "checks": checks,
    }


def markdown(report):
    def safe(value):
        return "".join("\\" + char if char in "\\`*_{}[]~|" else char
                       for char in escape(" ".join(value.split()), quote=False))

    lines = ["# Network cutover restore closeout", "",
             f"**{report['status'].replace('_', ' ').upper()}**", "",
             f"- Restored at: {report['restored_at']}",
             f"- Evaluated at: {report['evaluated_at']}",
             f"- Approval verdict SHA-256: `{report['approval_verdict_sha256']}`",
             f"- Approved restored baseline SHA-256: `{report['expected_baseline_sha256']}`",
             f"- Active baseline SHA-256: `{report['active_baseline_sha256']}`",
             "", "## Baseline report changes", ""]
    lines.extend(f"- {item['change'].title()}: {safe(item['report'])}" for item in report["report_changes"])
    if not report["report_changes"]:
        lines.append("No changes.")
    lines.extend(["", "## Site checks", ""])
    lines.extend(f"- **{item['status'].upper()}** {safe(item['check'])}. {safe(item['reason'])}."
                 for item in report["checks"])
    return "\n".join(lines) + "\n"


def write_reports(output, report):
    output.mkdir()
    try:
        (output / "receipt.md").write_text(markdown(report), encoding="utf-8")
        (output / "verdict.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    except (OSError, ValueError):
        shutil.rmtree(output)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("approval", "expected", "active", "evaluator", "rules", "observations", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--restored-at", required=True, help="recorded restore timestamp with UTC offset")
    parser.add_argument("--at", required=True, help="check evaluation timestamp with UTC offset")
    args = parser.parse_args(argv)
    try:
        output = args.output.resolve()
        if output.exists() or any(output.is_relative_to(root.resolve()) for root in (args.expected, args.active)):
            raise ValueError("output must be new and outside both baseline directories")
        checks = site_checks(load_evaluator(args.evaluator), read_json(args.rules), read_json(args.observations),
                             args.restored_at, args.at)
        report = reconcile(read_json(args.approval), manifest(args.expected), manifest(args.active),
                           checks, args.restored_at, args.at)
        write_reports(output, report)
    except (OSError, ValueError, TypeError, KeyError, ImportError, OverflowError, RecursionError) as exc:
        print(f"Invalid reconciliation input: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return int(report["status"] != "restore_verified")


if __name__ == "__main__":
    sys.exit(main())
