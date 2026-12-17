# Network Cutover Restore Reconciler

[![Tests](https://github.com/iamsamrz/network-cutover-restore-reconciler/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/iamsamrz/network-cutover-restore-reconciler/actions/workflows/tests.yml)
[![Latest release](https://img.shields.io/github/v/release/iamsamrz/network-cutover-restore-reconciler)](https://github.com/iamsamrz/network-cutover-restore-reconciler/releases/latest)
[![MIT license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)](#quick-start)

Verify the result of an approved cutover baseline restore. The reconciler checks the active JSON reports against the restore fingerprint recorded by the [Restore Approval Gate](https://github.com/iamsamrz/network-cutover-restore-approval-gate) and evaluates saved post-restore observations with the [Check Evaluator](https://github.com/iamsamrz/network-cutover-check-evaluator).

## Quick start

From this checkout with Python 3.9 or later, clone the released dependencies into a temporary directory and run the fictional two-site replay.

```bash
tools=$(mktemp -d)
git clone --depth 1 --branch v1.0.0 https://github.com/iamsamrz/network-cutover-restore-approval-gate.git "$tools/gate"
git clone --depth 1 --branch v1.0.0 https://github.com/iamsamrz/network-cutover-restore-impact-analyzer.git "$tools/analyzer"
git clone --depth 1 --branch v1.0.0 https://github.com/iamsamrz/network-cutover-check-evaluator.git "$tools/evaluator"
python3 examples/two_site.py --gate "$tools/gate/gate.py" --analyzer "$tools/analyzer/analyzer.py" \
  --evaluator "$tools/evaluator/evaluator.py" --output demo
cat demo/reports/healthy/receipt.md
```

| Two-site case | Verdict | Evidence |
| --- | --- | --- |
| Fresh passing checks at both sites | RESTORE VERIFIED | Active baseline matches the approved restore |
| Missing Site B optics | KEEP OPEN | Observation missing |
| Stale Site B optics | KEEP OPEN | Observation is stale |
| Failed Site B optics | KEEP OPEN | Differs from expectation |
| Active baseline drift | BASELINE MISMATCH | Added `extra.json`, removed `handoff.json`, modified `summary.json` |

## Reconcile a single restore

```bash
python3 reconciler.py --approval demo/decision/verdict.json \
  --expected "$tools/analyzer/examples/label-only/restore/restored-baseline" \
  --active demo/active --evaluator "$tools/evaluator/evaluator.py" \
  --rules examples/rules.json --observations examples/healthy.json \
  --restored-at 2026-12-20T04:00:00Z --at 2026-12-20T04:03:00Z --output closeout
```

Use a trusted approval verdict, the exact approved reference reports, a pinned evaluator, the required site-check rules, and a recorded restore timestamp. Approval verdicts are unsigned. The CLI compares relative JSON paths and exact report bytes. Checks must pass their freshness rules and have been observed at or after the recorded restore. Run the evaluation at the intended closeout time.

The CLI writes `receipt.md` and `verdict.json` to a new output directory. Exit 0 means verified. Exit 1 means an open check or a baseline mismatch. Invalid inputs exit 2. The reconciler runs offline and leaves devices and input reports untouched.

Run `python3 -m unittest discover -s tests -v` for unit tests. CI also runs the full replay on released dependencies and uploads its five receipts and five JSON verdicts.

CI requires at least 95% combined line and branch coverage for the reconciler. To check it locally with Python 3.14:

```bash
python -m pip install coverage==7.15.4
python -m coverage run --branch --source=reconciler -m unittest discover -s tests -v
python -m coverage json -o coverage.json
python -c 'import json; raise SystemExit(json.load(open("coverage.json"))["totals"]["percent_covered"] < 95)'
```

[Changelog](CHANGELOG.md)
