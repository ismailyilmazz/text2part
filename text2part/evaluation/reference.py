import time
from datetime import UTC, datetime

from text2part.core.source import rcq_source
from text2part.core.spec import check_proposal
from text2part.rcq.compiler import compile_source
from text2part.rcq.executor import Limits, run_program

KIND = "reference_upper_bound"


def targets(cases: list) -> list:
    found = []
    for case in cases:
        for key, answer in (("", case.gold), ("follow_up", case.follow_up_gold)):
            if answer and answer.get("status") == "VALID":
                found.append((case.id + (":follow_up" if key else ""), answer["spec"]))
    return found


def run_one(name: str, spec_data: dict, limits: Limits = Limits()) -> dict:
    spec = check_proposal({"spec": spec_data}).spec
    started = time.perf_counter()
    execution = run_program(compile_source(rcq_source(spec)), limits, spec=spec)
    seconds = round(time.perf_counter() - started, 3)
    if not execution.ok:
        return {"case": name, "status": "ERROR", "code": execution.error.code, "seconds": seconds}
    report = execution.report or {}
    return {
        "case": name,
        "status": report.get("status", "UNVERIFIED"),
        "code": report.get("code", ""),
        "seconds": seconds,
    }


def result_file(kind: str, config: dict, model: str, version: str, rows: list) -> dict:
    counts = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return {
        "kind": kind,
        "model": model,
        "data_version": version,
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "config": config,
        "summary": {"cases": len(rows), "counts": dict(sorted(counts.items()))},
        "cases": rows,
    }
