import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import reconciler as rc

RESTORED = "2026-12-20T04:00:00Z"
AT = "2026-12-20T04:01:00Z"


def approval(expected):
    slack = {"option": "parallel-validation", "minimum_seconds": 120,
             "restored_seconds": 120, "shortfall_seconds": 0}
    impact = {"status": "ready_for_review", "active_baseline_sha256": "a" * 64,
              "restored_baseline_sha256": rc.fingerprint(expected), "rollback_slack": slack}
    return {
        "status": "approved", "approval_reviewer": "Fictional reviewer", "changed_binding_fields": [],
        "binding": {
            "active_baseline_sha256": impact["active_baseline_sha256"],
            "restored_baseline_sha256": impact["restored_baseline_sha256"],
            "impact_sha256": rc.fingerprint(impact),
            "recovery_option": slack["option"], "minimum_slack_seconds": slack["minimum_seconds"],
        },
        "impact": impact,
    }


class ReconcilerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.expected = {"handoff.json": "a", "summary.json": "b"}

    def test_healthy_and_open_check(self):
        verdict = approval(self.expected)
        for health, expected in [("pass", "restore_verified"), ("pending", "keep_open"), ("fail", "keep_open")]:
            with self.subTest(health=health):
                checks = [{"check": "Site B optics", "status": health, "reason": "example"}]
                report = rc.reconcile(verdict, self.expected, self.expected, checks, RESTORED, AT)
                self.assertEqual(report["status"], expected)
                self.assertEqual(report["open_checks"], [] if health == "pass" else checks)
                self.assertIn("Site B optics", rc.markdown(report))

    def test_baseline_mismatch_precedes_open_checks(self):
        active = {"summary.json": "new", "nested/extra.json": "new"}
        check = {"check": "Site B optics", "status": "pending"}
        report = rc.reconcile(approval(self.expected), self.expected, active, [check], RESTORED, AT)
        self.assertEqual(report["status"], "baseline_mismatch")
        self.assertEqual([(c["report"], c["change"]) for c in report["report_changes"]],
                         [("handoff.json", "removed"), ("nested/extra.json", "added"), ("summary.json", "modified")])
        self.assertEqual(report["open_checks"], [check])

    def test_rejects_unapproved_inconsistent_or_modified_reference(self):
        verdict = approval(self.expected)
        with self.assertRaisesRegex(ValueError, "reference baseline"):
            rc.reconcile(verdict, {}, self.expected, [], RESTORED, AT)
        verdict["impact"]["rollback_slack"]["minimum_seconds"] = 60
        with self.assertRaisesRegex(ValueError, "binding disagree"):
            rc.approved_hash(verdict)
        verdict["status"] = "reapproval_required"
        with self.assertRaisesRegex(ValueError, "expected an approved"):
            rc.approved_hash(verdict)

    def test_recent_pass_before_restore_keeps_check_open(self):
        name = "Site B optics"
        rules = {name: {"metric": "site_b"}}
        observations = {"site_b": {"observed_at": "2026-12-20T03:59:59Z"}}

        def evaluate(*_):
            return {name: ("pass", "Matches expectation", "up", "up", 61)}

        checks = rc.site_checks(evaluate, rules, observations, RESTORED, AT)
        self.assertEqual((checks[0]["status"], checks[0]["reason"]), ("pending", "Observation predates the restore"))
        with self.assertRaisesRegex(ValueError, "at or after"):
            rc.site_checks(evaluate, rules, observations, AT, RESTORED)

    def test_fingerprint_covers_paths_and_bytes(self):
        report = self.root / "summary.json"
        report.write_text("{}\n", encoding="utf-8")
        original = rc.manifest(self.root)
        report.write_text("{ }\n", encoding="utf-8")
        self.assertNotEqual(rc.manifest(self.root), original)
        report.rename(self.root / "moved.json")
        self.assertEqual(list(rc.manifest(self.root)), ["moved.json"])
        (self.root / "link.json").symlink_to(self.root / "moved.json")
        with self.assertRaisesRegex(ValueError, "regular JSON report"):
            rc.manifest(self.root)

    def test_cli_writes_matching_exports_and_rejects_overwrite(self):
        expected = self.root / "expected"
        expected.mkdir()
        (expected / "summary.json").write_text("{}\n", encoding="utf-8")
        verdict = self.root / "approval.json"
        verdict.write_text(json.dumps(approval(rc.manifest(expected))), encoding="utf-8")
        dummy = self.root / "fixture.json"
        dummy.write_text("{}", encoding="utf-8")
        out = self.root / "output"
        args = ["--approval", str(verdict), "--expected", str(expected), "--active", str(expected),
                "--evaluator", str(dummy), "--rules", str(dummy), "--observations", str(dummy),
                "--output", str(out), "--at", AT, "--restored-at", RESTORED]
        checks = [{"check": "Site B optics", "status": "pass", "reason": "Matches expectation"}]
        with patch.object(rc, "load_evaluator"), patch.object(rc, "site_checks", return_value=checks):
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(rc.main(args), 0)
            self.assertEqual(json.loads(stdout.getvalue()), json.loads((out / "verdict.json").read_bytes()))
            self.assertIn("RESTORE VERIFIED", (out / "receipt.md").read_text())
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(rc.main(args), 2)
            self.assertIn("output must be new", stderr.getvalue())

    def test_rejects_duplicate_keys_and_ambiguous_timestamps(self):
        report = self.root / "duplicate.json"
        report.write_text('{"status":"approved","status":"blocked"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate JSON key: status"):
            rc.read_json(report)
        for invalid in (None, "2026-12-20T04:00:00"):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, "UTC offset"):
                    rc.timestamp(invalid)
        with self.assertRaisesRegex(ValueError, "missing baseline directory"):
            rc.manifest(self.root / "absent")

    def test_checks_approval_binding_fingerprint_format(self):
        verdict = approval(self.expected)
        verdict["impact"]["active_baseline_sha256"] = "invalid"
        verdict["binding"]["active_baseline_sha256"] = "invalid"
        verdict["binding"]["impact_sha256"] = rc.fingerprint(verdict["impact"])
        with self.assertRaisesRegex(ValueError, "invalid baseline fingerprint"):
            rc.approved_hash(verdict)

    def test_load_evaluator_and_preserve_missing_and_fresh_evidence(self):
        evaluator = self.root / "evaluator.py"
        evaluator.write_text(
            'def evaluate(rules, observations, at):\n'
            '    return {"Site A": ("pass", "Matches expectation", "up", "up", 0),\n'
            '            "Site B": ("pending", "Observation missing", "up", None, None)}\n',
            encoding="utf-8",
        )
        evaluate = rc.load_evaluator(evaluator)
        checks = rc.site_checks(evaluate, {"Site A": {"metric": "a"}, "Site B": {"metric": "b"}},
                                {"a": {"observed_at": AT}}, RESTORED, AT)
        self.assertEqual([(item["check"], item["status"], item["observed_at"]) for item in checks],
                         [("Site A", "pass", AT), ("Site B", "pending", None)])
        invalid = self.root / "invalid.py"
        invalid.write_text("evaluate = None\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "no evaluate function"):
            rc.load_evaluator(invalid)
        with self.assertRaisesRegex(ValueError, "Check Evaluator Python file"):
            rc.load_evaluator(self.root / "notes.txt")

    def test_mismatch_receipt_names_changes(self):
        report = rc.reconcile(approval(self.expected), self.expected, {"extra.json": "a"}, [], RESTORED, AT)
        receipt = rc.markdown(report)
        self.assertIn("**BASELINE MISMATCH**", receipt)
        for change in ("Added: extra.json", "Removed: handoff.json", "Removed: summary.json"):
            self.assertIn(change, receipt)

    def test_failed_json_write_cleans_up_partial_receipt(self):
        report = rc.reconcile(approval(self.expected), self.expected, self.expected, [], RESTORED, AT)
        output = self.root / "closeout"
        write_text = Path.write_text

        def fail_json(path, data, **kwargs):
            if path.name == "verdict.json":
                raise OSError("simulated write failure")
            return write_text(path, data, **kwargs)

        with patch.object(Path, "write_text", fail_json):
            with self.assertRaisesRegex(OSError, "simulated write failure"):
                rc.write_reports(output, report)
        self.assertFalse(output.exists())
