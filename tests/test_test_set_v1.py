import itertools
import json
import re
from collections import Counter
from pathlib import Path

import pytest

from text2part.core.builder import build_reference
from text2part.core.spec import check_proposal

FOLDER = Path(__file__).resolve().parent.parent / "eval" / "test_set_v1"
INPUTS = [json.loads(line) for line in (FOLDER / "inputs.jsonl").read_text(encoding="utf-8").splitlines() if line]
GOLD = json.loads((FOLDER / "gold.json").read_text(encoding="utf-8"))
STATUS = {"complete": "VALID", "needs_question": "NEEDS_ANSWER", "invalid": "INVALID", "unsupported": "UNSUPPORTED"}
NUMBER = r"(\d+(?:\.\d+)?)"
CASES = [
    (row["id"], key, entry, row["follow_up_intent"] if key else row["intent"])
    for row in INPUTS
    for key, entry in (("", GOLD[row["id"]]), ("follow_up", GOLD[row["id"]].get("follow_up")))
    if entry and "spec" in entry
]


def points(text: str) -> set:
    found = {(float(a), float(b)) for a, b in re.findall(rf"\({NUMBER}, {NUMBER}\)", text)}
    xs = re.search(r"X = ([\d., and]+?) mm from the left edge", text)
    ys = re.search(r"Y = ([\d., and]+?) mm from the bottom edge", text)
    if xs and ys:
        found |= set(itertools.product(*(map(float, re.findall(NUMBER, m.group(1))) for m in (xs, ys))))
    return found


def test_the_set_has_the_planned_shape():
    assert [row["id"] for row in INPUTS] == sorted(GOLD) == [f"t{index:02d}" for index in range(1, 41)]
    assert Counter(row["category"] for row in INPUTS) == {
        "complete": 26,
        "needs_question": 6,
        "invalid": 4,
        "unsupported": 4,
    }
    assert (
        sum(1 for row in INPUTS if row["follow_up"]) == sum(1 for entry in GOLD.values() if "follow_up" in entry) == 10
    )
    assert all(
        set(row) == {"id", "category", "persona", "text", "intent", "follow_up", "follow_up_intent"} for row in INPUTS
    )


@pytest.mark.parametrize("row", INPUTS, ids=lambda row: row["id"])
def test_every_answer_matches_its_category(row):
    entry = GOLD[row["id"]]
    assert entry["status"] == STATUS[row["category"]]
    assert ("spec" in entry) == (entry["status"] in ("VALID", "INVALID"))
    assert bool(entry.get("missing")) == (entry["status"] == "NEEDS_ANSWER")
    assert bool(entry.get("features")) == (entry["status"] == "UNSUPPORTED")
    assert bool(row["follow_up"]) == ("follow_up" in entry)


@pytest.mark.parametrize(
    ("name", "key", "entry", "intent"), CASES, ids=[f"{c[0]}{'_takip' if c[1] else ''}" for c in CASES]
)
def test_every_answer_passes_the_checker_and_matches_the_intent(name, key, entry, intent):
    report = check_proposal({"spec": entry["spec"]})
    assert report.status == entry["status"], [issue.message for issue in report.issues]
    assert sorted({issue.code for issue in report.issues}) == entry.get("codes", [])
    if report.status != "VALID":
        return
    length, width = report.spec.body.length, report.spec.body.width
    centers = {(hole.x + length / 2, hole.y + width / 2) for hole in report.holes}
    centers |= {(pocket.center[0] + length / 2, pocket.center[1] + width / 2) for pocket in report.spec.pockets}
    assert centers <= points(intent)
    assert build_reference(report.spec).isValid()
