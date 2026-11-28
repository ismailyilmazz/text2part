import argparse
import json
import subprocess
import sys
from pathlib import Path

from text2part.evaluation.data import data_version, load_cases
from text2part.evaluation.reference import KIND, result_file, run_one, targets

ROOT = Path(__file__).resolve().parent.parent


def commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=ROOT / "eval" / "test_set_v1")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    cases = load_cases(args.data)
    rows = []
    for name, spec in targets(cases):
        rows.append(run_one(name, spec))
        print(f"{name}: {rows[-1]['status']} {rows[-1]['seconds']} s", flush=True)
    result = result_file(
        KIND, {"program": "rcq_source", "commit": commit()}, "reference", data_version(args.data), rows
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(result["summary"]))
    return 0 if result["summary"]["counts"] == {"VERIFIED": len(rows)} else 1


if __name__ == "__main__":
    sys.exit(main())
