import argparse
import json
import re
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "freecad_addon" / "text2part"))

from t2p.client import SPACE_URL, ClientError, call  # noqa: E402

from text2part.evaluation.data import data_version, load_cases  # noqa: E402
from text2part.evaluation.reference import result_file  # noqa: E402
from text2part.evaluation.space import code_row, spec_row, summary  # noqa: E402

SESSION = "evaluation"
STOP = ("quota_exceeded", "model_auth", "model_not_found", "model_config")
SHORT_WAIT = 120
RETRIES = 6


def ask(address: str, endpoint: str, payload: dict) -> dict:
    try:
        return call(address, endpoint, payload)
    except ClientError as failure:
        return {"phase": "error", "code": failure.code, "message": str(failure)}


def message(address: str, **fields: object) -> dict:
    return ask(address, "message", {"request_id": str(uuid.uuid4()), "session_id": SESSION, **fields})


def stops(row: dict) -> bool:
    return row["status"] == "ERROR" and row.get("error") in STOP


def commit(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise argparse.ArgumentTypeError("give the full 40 character commit SHA of the Space")
    return value


def foreign(row: dict, expected: str) -> bool:
    return row["status"] != "ERROR" and row.get("code_commit") != expected


def earlier_rows(path: Path, expected: str) -> dict:
    done = {}
    if not path.exists():
        return done
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if foreign(row, expected):
            raise SystemExit(f"{path} holds results of commit {row.get('code_commit')}; use a new log file.")
        if row["status"] != "ERROR":
            done[(row["kind"], row["case"])] = row
    return done


def check_out(path: Path, expected: str) -> None:
    if path.exists() and json.loads(path.read_text(encoding="utf-8")).get("config", {}).get("space_commit") != expected:
        raise SystemExit(f"{path} holds another experiment; choose a new output file.")


def steps(cases: list, parts: set) -> list:
    planned = []
    for case in cases:
        if "spec" in parts:
            planned.append(("spec", case.id, case))
        if "follow" in parts and case.follow_up_gold:
            planned.append(("follow", case.id + ":follow_up", case))
        for key, answer in (("", case.gold), (":follow_up", case.follow_up_gold)):
            if "code" in parts and answer and answer.get("status") == "VALID":
                planned.append(("code", case.id + key, answer))
    return planned


def run_step(address: str, kind: str, name: str, item: object) -> dict:
    if kind == "spec":
        return {"kind": kind, **spec_row(name, item.gold, message(address, message=item.text))}
    if kind == "follow":
        response = message(address, message=item.follow_up, base_spec=item.gold["spec"], base_revision=1)
        return {"kind": kind, **spec_row(name, item.follow_up_gold, response)}
    confirm = message(address, message="", edited_spec=item["spec"])
    if confirm.get("phase") != "confirm" or confirm.get("spec_status") != "VALID":
        failed = confirm if confirm.get("phase") == "error" else {"phase": "error", "code": "not_confirmed"}
        return {"kind": kind, **code_row(name, failed)}
    done = ask(address, "approve", {"request_id": confirm["request_id"], "action": "approve"})
    return {"kind": kind, **code_row(name, done)}


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--space", default=SPACE_URL)
    parser.add_argument("--data", type=Path, default=ROOT / "eval" / "test_set_v1")
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--space-commit", type=commit, required=True)
    parser.add_argument("--parts", default="spec,follow,code")
    parser.add_argument("--pause", type=float, default=0.0)
    args = parser.parse_args(argv)
    cases = load_cases(args.data)
    check_out(args.out, args.space_commit)
    done = earlier_rows(args.log, args.space_commit)
    args.log.parent.mkdir(parents=True, exist_ok=True)
    with args.log.open("a", encoding="utf-8") as log:
        for kind, name, item in steps(cases, set(args.parts.split(","))):
            if (kind, name) in done:
                continue
            for _ in range(RETRIES):
                row = run_step(args.space, kind, name, item)
                if foreign(row, args.space_commit):
                    break
                done[(kind, name)] = row
                log.write(json.dumps(row) + "\n")
                log.flush()
                print(f"{kind} {name}: {row['status']} {row.get('error', '')}".rstrip(), flush=True)
                if not (stops(row) and row.get("retry_after", SHORT_WAIT + 1) <= SHORT_WAIT):
                    break
                time.sleep(row["retry_after"] + 2)
            if foreign(row, args.space_commit):
                print(f"Stopped: the Space runs commit {row.get('code_commit')}, not {args.space_commit}.", flush=True)
                break
            if stops(row):
                print(f"Stopped: {row['error']}. {row.get('message', '')} Run again later to continue.", flush=True)
                break
            time.sleep(args.pause)
    rows = list(done.values())
    config = {
        "space": args.space,
        "space_commit": args.space_commit,
        "prompt_versions": sorted({row["prompt_version"] for row in rows if row.get("prompt_version")}),
        "parts": args.parts,
        "max_repairs": 3,
    }
    result = result_file("space_baseline", config, args.model, data_version(args.data), rows)
    result["summary"] = summary(rows)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(result["summary"]))
    finished = len(rows) == len(steps(cases, set(args.parts.split(","))))
    return 0 if finished and not any(row["status"] == "ERROR" for row in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
