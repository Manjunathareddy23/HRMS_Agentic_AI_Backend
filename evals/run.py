"""Release gate: `python -m evals.run` exits non-zero when any criterion fails."""

import argparse
import json
import sys
from pathlib import Path

from evals.harness import run_suite


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "report.json")
    args = parser.parse_args()
    report = run_suite(args.repeats)
    args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    for check in report["criteria"]:
        print(f"{'PASS' if check['passed'] else 'FAIL'}  {check['name']}: {check['actual']} (threshold {check['threshold']})")
    for case in report["cases"]:
        if not case["passed"]:
            print(f"  case {case['id']}: {case['details']}")
    print(f"Pass rate {report['pass_rate']:.0%} over {report['runs']} run(s), model mode: {report['llm_mode']}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
