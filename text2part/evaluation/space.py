import re
from typing import get_args

from text2part.core.spec import UnsupportedName
from text2part.evaluation.score import compare

BUDGETS = (0, 1, 2, 3)
FEATURES = get_args(UnsupportedName)


def error_of(response: dict) -> dict:
    details = response.get("error") if isinstance(response.get("error"), dict) else {}
    return {
        "error": details.get("code") or response.get("code") or "error",
        "message": str(details.get("message") or response.get("message") or "")[:300],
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


def features_in(response: dict) -> list:
    listed = {item.get("feature") for item in response.get("unsupported") or [] if isinstance(item, dict)}
    text = " ".join(str(item) for item in (response.get("result") or {}).get("issues") or [])
    return sorted(name for name in FEATURES if name in listed or re.search(rf"\b{name}\b", text))


def spec_row(case_id: str, gold: dict, response: dict) -> dict:
    status = status_of(response)
    row = {
        "case": case_id,
        "expected": gold["status"],
        "status": status,
        "model_calls": response.get("model_calls"),
    }
    if status == "ERROR":
        return {**row, **error_of(response), "correct": False}
    if gold["status"] == "VALID":
        parts = compare(response.get("spec") if status == "VALID" else None, gold["spec"])
        row["parts"] = parts
        row["correct"] = status == "VALID" and parts["exact"]
    elif gold["status"] == "UNSUPPORTED":
        found = features_in(response)
        row["features"] = found
        row["correct"] = status == "UNSUPPORTED"
        row["all_features"] = set(gold["features"]) <= set(found)
    else:
        row["correct"] = status == gold["status"]
    return row


def code_row(case_id: str, response: dict) -> dict:
    status = status_of(response)
    attempts = (response.get("result") or {}).get("attempts") or [] if status != "ERROR" else []
    statuses = [attempt.get("status") for attempt in attempts if isinstance(attempt, dict)]
    first = next((index + 1 for index, item in enumerate(statuses) if item == "VERIFIED"), None)
    return {
        "case": case_id,
        "status": status,
        "attempts": statuses,
        "model_calls": response.get("model_calls"),
        "budgets": {str(budget): first is not None and first <= budget + 1 for budget in BUDGETS},
        **(error_of(response) if status == "ERROR" else {}),
    }


def summary(spec_rows: list, code_rows: list) -> dict:
    by_status = {}
    for row in spec_rows:
        bucket = by_status.setdefault(row["expected"], {"cases": 0, "correct": 0})
        bucket["cases"] += 1
        bucket["correct"] += int(row["correct"])
    valid = [row for row in spec_rows if row["expected"] == "VALID" and "parts" in row]
    parts = {}
    for row in valid:
        for key, value in row["parts"].items():
            parts[key] = parts.get(key, 0) + int(value)
    return {
        "spec": {
            "cases": len(spec_rows),
            "correct": sum(int(row["correct"]) for row in spec_rows),
            "by_status": by_status,
        },
        "spec_parts": {"cases": len(valid), "correct": parts},
        "code": {
            "cases": len(code_rows),
            "verified_by_budget": {
                str(budget): sum(int(row["budgets"][str(budget)]) for row in code_rows) for budget in BUDGETS
            },
            "errors": sum(1 for row in code_rows if row["status"] == "ERROR"),
        },
        "model_calls": sum(row.get("model_calls") or 0 for row in spec_rows + code_rows),
    }
