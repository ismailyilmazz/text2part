import itertools
import json
import re
from collections import Counter
from pathlib import Path

import pytest

from text2part.core.builder import build_reference
from text2part.core.spec import Spec, check_proposal, expand_holes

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
    assert "targets" not in entry or entry["status"] == "NEEDS_ANSWER"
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


def test_accepted_question_targets_are_written_out_and_lie_inside_the_missing_field():
    written = {name: entry["targets"] for name, entry in GOLD.items() if "targets" in entry}
    assert sorted(written) == ["t29", "t32"]
    for name, targets in written.items():
        assert set(targets) <= set(GOLD[name]["missing"])
        for missing, choices in targets.items():
            assert choices and len({tuple(sorted(choice)) for choice in choices}) == len(choices)
            for choice in choices:
                assert choice and len(set(choice)) == len(choice)
                for path in choice:
                    assert path.startswith(missing + ".")
                    assert re.fullmatch(r"[a-z_]+(\.([a-z_]+|[0-9]+))*", path)


def plate(placement: dict) -> Spec:
    hole = {"diameter": 6, "depth": "through", "placement": placement}
    body = {"length": 180, "width": 50, "height": 10}
    return Spec.model_validate(
        {"schema_version": "1.0", "units": "mm", "family": "plate", "body": body, "holes": [hole]}
    )


def test_one_inset_or_one_row_position_fixes_every_hole():
    for inset in (10, 15):
        centers = {(hole.x, hole.y) for hole in expand_holes(plate({"kind": "corners", "inset": inset}))}
        assert centers == {(x * (90 - inset), y * (25 - inset)) for x in (-1, 1) for y in (-1, 1)}
    for start in (-40.0, 0.0, 12.5):
        row = {"kind": "grid", "nx": 4, "ny": 1, "pitch_x": 35, "pitch_y": 0, "center": [start, 0]}
        centers = [(hole.x, hole.y) for hole in expand_holes(plate(row))]
        assert centers == [(start + offset, 0.0) for offset in (-52.5, -17.5, 17.5, 52.5)]
    for pitch_x, pitch_y in ((140, 30), (120, 20)):
        square = {"kind": "grid", "nx": 2, "ny": 2, "pitch_x": pitch_x, "pitch_y": pitch_y}
        centers = {(hole.x, hole.y) for hole in expand_holes(plate(square))}
        assert centers == {(x * pitch_x / 2, y * pitch_y / 2) for x in (-1, 1) for y in (-1, 1)}


def test_an_explicit_answer_must_name_every_coordinate_the_text_leaves_open():
    assert GOLD["t29"]["targets"]["holes.0.placement"][2] == ["holes.0.placement.pitch_x", "holes.0.placement.pitch_y"]
    corners = GOLD["t29"]["targets"]["holes.0.placement"][1]
    row = GOLD["t32"]["targets"]["holes.0.placement"][1]
    assert sorted(corners) == sorted(
        f"holes.0.placement.centers.{hole}.{axis}" for hole in range(4) for axis in range(2)
    )
    assert sorted(row) == [f"holes.0.placement.centers.{hole}.0" for hole in range(4)]
    texts = {row["id"]: row["text"] for row in INPUTS}
    assert "four" in texts["t29"] and "four" in texts["t32"] and "35 mm spacing" in texts["t32"]
