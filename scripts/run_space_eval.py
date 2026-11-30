import argparse
import hashlib
import json
import re
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "freecad_addon" / "text2part"))

from t2p.client import SPACE_URL, ClientError, call  # noqa: E402

from text2part.agent.graph import MAX_REPAIRS  # noqa: E402
from text2part.evaluation.data import data_version, load_cases  # noqa: E402
from text2part.evaluation.reference import result_file  # noqa: E402
from text2part.evaluation.space import code_row, spec_row, summary  # noqa: E402

SESSION = "evaluation"
STOP = ("quota_exceeded", "model_auth", "model_not_found", "model_config")
SHORT_WAIT = 120
RETRIES = 6
PARTS = ("spec", "follow", "code")
SCORING_FILES = (
    "text2part/evaluation/space.py",
    "text2part/evaluation/score.py",
    "text2part/evaluation/data.py",
    "text2part/evaluation/reference.py",
    "text2part/core/spec.py",
    "freecad_addon/text2part/t2p/client.py",
    "scripts/run_space_eval.py",
)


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


def parts_of(value: str) -> str:
    chosen = set(value.split(","))
    if not chosen <= set(PARTS):
        raise argparse.ArgumentTypeError("parts are spec, follow and code, separated by commas")
    return ",".join(part for part in PARTS if part in chosen)


def scoring_version(root: Path = ROOT) -> str:
    digest = hashlib.sha256()
    for name in SCORING_FILES:
        digest.update(name.encode() + b"\0" + (root / name).read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()[:12]


def experiment(args: argparse.Namespace) -> dict:
    return {
        "space": args.space,
        "space_commit": args.space_commit,
        "model": args.model,
        "data_version": data_version(args.data),
        "parts": args.parts,
        "max_repairs": MAX_REPAIRS,
        "scoring_version": scoring_version(),
    }


def difference(found: dict, expected: dict) -> list:
    return sorted(key for key in set(found) | set(expected) if found.get(key) != expected.get(key))


def mismatch(row: dict, manifest: dict, prompt: str | None) -> str | None:
    if row.get("status") == "ERROR":
        return None
    if row.get("code_commit") != manifest["space_commit"]:
        return f"the Space runs commit {row.get('code_commit')}, not {manifest['space_commit']}"
    if not isinstance(row.get("prompt_version"), str):
        return "the Space did not report a prompt version"
    if prompt is not None and row["prompt_version"] != prompt:
        return f"the prompt version changed from {prompt} to {row['prompt_version']}"
    return None


def lines_of(path: Path) -> list:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def earlier(path: Path, manifest: dict, planned: set) -> tuple:
    lines = lines_of(path)
    if not lines:
        return {}, None
    if lines[0].get("kind") != "manifest":
        raise SystemExit(f"{path} has no experiment manifest; use a new log file.")
    changed = difference(lines[0].get("manifest") or {}, manifest)
    if changed:
        raise SystemExit(f"{path} belongs to another experiment ({', '.join(changed)} differ); use a new log file.")
    done, prompt = {}, None
    for row in lines[1:]:
        step = (row.get("kind"), row.get("case"))
        if step not in planned:
            raise SystemExit(f"{path} has a step this experiment does not plan: {step[0]} {step[1]}.")
        reason = mismatch(row, manifest, prompt)
        if reason:
            raise SystemExit(f"{path}: {reason}; use a new log file.")
        if row.get("status") == "ERROR":
            continue
        if step in done:
            raise SystemExit(f"{path} has two results for {step[0]} {step[1]}.")
        done[step], prompt = row, row["prompt_version"]
    return done, prompt


def check_out(path: Path, log: Path, manifest: dict, prompt: str | None) -> None:
    if not path.exists():
        return
    if not lines_of(log):
        raise SystemExit(f"{path} exists without its log {log}; choose a new output file.")
    config = dict(json.loads(path.read_text(encoding="utf-8")).get("config") or {})
    recorded = config.pop("prompt_version", None)
    changed = difference(config, manifest)
    if changed:
        raise SystemExit(f"{path} holds another experiment ({', '.join(changed)} differ); choose a new output file.")
    if recorded is not None and recorded != prompt:
        raise SystemExit(
            f"{path} records prompt version {recorded} but the log has {prompt}; choose a new output file."
        )


def write(log: object, row: dict) -> None:
    log.write(json.dumps(row) + "\n")
    log.flush()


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
    parser.add_argument("--parts", type=parts_of, default="spec,follow,code")
    parser.add_argument("--pause", type=float, default=0.0)
    args = parser.parse_args(argv)
    manifest = experiment(args)
    planned = steps(load_cases(args.data), set(args.parts.split(",")))
    done, prompt = earlier(args.log, manifest, {(kind, name) for kind, name, _ in planned})
    check_out(args.out, args.log, manifest, prompt)
    latest = dict(done)
    fresh = not lines_of(args.log)
    args.log.parent.mkdir(parents=True, exist_ok=True)
    with args.log.open("a", encoding="utf-8") as log:
        if fresh:
            write(log, {"kind": "manifest", "manifest": manifest})
        for kind, name, item in planned:
            if (kind, name) in done:
                continue
            for _ in range(RETRIES):
                row = run_step(args.space, kind, name, item)
                reason = mismatch(row, manifest, prompt)
                if reason:
                    break
                latest[(kind, name)] = row
                prompt = row["prompt_version"] if row["status"] != "ERROR" else prompt
                write(log, row)
                print(f"{kind} {name}: {row['status']} {row.get('error', '')}".rstrip(), flush=True)
                if not (stops(row) and row.get("retry_after", SHORT_WAIT + 1) <= SHORT_WAIT):
                    break
                time.sleep(row["retry_after"] + 2)
            if reason:
                print(f"Stopped: {reason}. Nothing was written for {kind} {name}.", flush=True)
                break
            if stops(row):
                print(f"Stopped: {row['error']}. {row.get('message', '')} Run again later to continue.", flush=True)
                break
            time.sleep(args.pause)
    rows = [latest[(kind, name)] for kind, name, _ in planned if (kind, name) in latest]
    config = {**manifest, "prompt_version": prompt}
    result = result_file("space_baseline", config, args.model, manifest["data_version"], rows)
    result["summary"] = summary(rows)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(result["summary"]))
    finished = len(rows) == len(planned) and not any(row["status"] == "ERROR" for row in rows)
    return 0 if finished else 1


if __name__ == "__main__":
    sys.exit(main())
