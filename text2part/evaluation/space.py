from typing import get_args

from text2part.core.spec import UnsupportedName
from text2part.evaluation.score import compare

BUDGETS = (0, 1, 2, 3)
FEATURES = get_args(UnsupportedName)
MAX_PATH = 80


def dicts(value: object) -> list:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def error_of(response: dict) -> dict:
    details = response.get("error") if isinstance(response.get("error"), dict) else {}
    wait = details.get("retry_after")
    return {
        "error": details.get("code") or response.get("code") or "error",
        "message": str(details.get("message") or response.get("message") or "")[:300],
        **({"retry_after": wait} if isinstance(wait, int) and not isinstance(wait, bool) and wait >= 0 else {}),
    }


def status_of(response: dict) -> str:
    phase = response.get("phase")
    if phase == "confirm":
        return response.get("spec_status") or "UNKNOWN"
    if phase == "done":
        return (response.get("result") or {}).get("outcome") or "UNKNOWN"
    if phase == "error":
        return "ERROR"
    return "UNKNOWN"


def checked_report(response: dict) -> dict:
    if response.get("phase") == "done":
        report = response.get("spec_report")
        return report if isinstance(report, dict) else {}
    return response


def targets_of(question: dict) -> list:
    paths = [effect.get("path") for effect in dicts(question.get("effects"))]
    fastener = question.get("fastener")
    if isinstance(fastener, dict) and isinstance(fastener.get("paths"), list):
        paths.extend(fastener["paths"])
    return sorted({path[:MAX_PATH] for path in paths if isinstance(path, str)})


def output_of(response: dict) -> dict:
    report = checked_report(response)
    spec = response.get("spec") if response.get("phase") == "confirm" else (response.get("result") or {}).get("spec")
    features = {item.get("feature") for item in dicts(report.get("unsupported"))}
    return {
        "spec": spec if isinstance(spec, dict) else None,
        "questions": [
            {"id": str(item.get("id", ""))[:40], "text": str(item.get("text", ""))[:300], "targets": targets_of(item)}
            for item in dicts(response.get("questions") if response.get("phase") == "confirm" else None)
        ],
        "unsupported": sorted(name for name in FEATURES if name in features),
        "issues": [
            {"code": str(item.get("code", ""))[:20], "path": str(item.get("path", ""))[:MAX_PATH]}
            for item in dicts(report.get("issues"))
        ],
    }


def covers(target: str, missing: str) -> bool:
    return target == missing or target.startswith(missing + ".")


def versions_of(response: dict) -> dict:
    return {"prompt_version": response.get("prompt_version"), "code_commit": response.get("code_commit")}


def spec_row(case_id: str, gold: dict, response: dict) -> dict:
    status = status_of(response)
    row = {
        "case": case_id,
        "expected": gold["status"],
        "status": status,
        "model_calls": response.get("model_calls"),
        **versions_of(response),
    }
    if status == "ERROR":
        return {**row, **error_of(response), "correct": False}
    output = output_of(response)
    row["output"] = output
    if gold["status"] == "VALID":
        parts = compare(output["spec"] if status == "VALID" else None, gold["spec"])
        row["parts"] = parts
        row["correct"] = status == "VALID" and parts["exact"]
    elif gold["status"] == "UNSUPPORTED":
        found = set(output["unsupported"])
        row["missed_features"] = sorted(set(gold["features"]) - found)
        row["correct"] = status == "UNSUPPORTED" and not row["missed_features"]
    elif gold["status"] == "INVALID":
        codes = {issue["code"] for issue in output["issues"]}
        row["missed_codes"] = sorted(set(gold["codes"]) - codes)
        row["correct"] = status == "INVALID" and not row["missed_codes"]
    else:
        targets = [target for question in output["questions"] for target in question["targets"]]
        missed = [path for path in gold["missing"] if not any(covers(target, path) for target in targets)]
        row["missed_paths"] = missed
        row["correct"] = status == "NEEDS_ANSWER" and not missed
        row["target_unknown"] = (
            status == "NEEDS_ANSWER" and bool(missed) and any(not item["targets"] for item in output["questions"])
        )
    return row


def code_row(case_id: str, response: dict) -> dict:
    status = status_of(response)
    attempts = dicts((response.get("result") or {}).get("attempts")) if status != "ERROR" else []
    statuses = [attempt.get("status") for attempt in attempts]
    first = next((index + 1 for index, item in enumerate(statuses) if item == "VERIFIED"), None)
    return {
        "case": case_id,
        "status": status,
        "attempts": statuses,
        "attempt_codes": [str(attempt.get("code") or "")[:40] for attempt in attempts],
        "model_calls": response.get("model_calls"),
        **versions_of(response),
        "budgets": {str(budget): first is not None and first <= budget + 1 for budget in BUDGETS},
        **(error_of(response) if status == "ERROR" else {}),
    }


def spec_summary(rows: list) -> dict:
    by_status = {}
    for row in rows:
        bucket = by_status.setdefault(row["expected"], {"cases": 0, "correct": 0})
        bucket["cases"] += 1
        bucket["correct"] += int(row["correct"])
        if row["expected"] == "NEEDS_ANSWER":
            bucket["target_unknown"] = bucket.get("target_unknown", 0) + int(row.get("target_unknown", False))
    valid = [row for row in rows if row["expected"] == "VALID" and "parts" in row]
    parts = {}
    for row in valid:
        for key, value in row["parts"].items():
            parts[key] = parts.get(key, 0) + int(value)
    return {
        "cases": len(rows),
        "correct": sum(int(row["correct"]) for row in rows),
        "errors": sum(1 for row in rows if row["status"] == "ERROR"),
        "by_status": dict(sorted(by_status.items())),
        "parts": {"cases": len(valid), "correct": parts},
    }


def code_summary(rows: list) -> dict:
    return {
        "cases": len(rows),
        "verified_by_budget": {
            str(budget): sum(int(row["budgets"][str(budget)]) for row in rows) for budget in BUDGETS
        },
        "errors": sum(1 for row in rows if row["status"] == "ERROR"),
    }


def summary(rows: list) -> dict:
    code = [row for row in rows if row["kind"] == "code"]
    follow_code = [row for row in code if row["case"].endswith(":follow_up")]
    first_code = [row for row in code if not row["case"].endswith(":follow_up")]
    return {
        "spec": spec_summary([row for row in rows if row["kind"] == "spec"]),
        "follow": spec_summary([row for row in rows if row["kind"] == "follow"]),
        "code": code_summary(first_code),
        "code_follow": code_summary(follow_code),
        "model_calls": sum(row.get("model_calls") or 0 for row in rows),
    }
