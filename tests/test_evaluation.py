import json
import shutil
from pathlib import Path

import pytest

from scripts.run_eval import main
from text2part.evaluation.data import data_version, load_cases
from text2part.evaluation.reference import result_file, targets
from text2part.evaluation.score import compare

FOLDER = Path(__file__).resolve().parent.parent / "eval" / "test_set_v1"
CASES = {case.id: case for case in load_cases(FOLDER)}


def small_set(tmp_path: Path, names: tuple) -> Path:
    folder = tmp_path / "test_set_small"
    folder.mkdir()
    rows = [line for line in (FOLDER / "inputs.jsonl").read_text(encoding="utf-8").splitlines() if line]
    keep = [line for line in rows if json.loads(line)["id"] in names]
    gold = json.loads((FOLDER / "gold.json").read_text(encoding="utf-8"))
    (folder / "inputs.jsonl").write_text("\n".join(keep) + "\n", encoding="utf-8")
    (folder / "gold.json").write_text(json.dumps({name: gold[name] for name in names}), encoding="utf-8")
    return folder


def test_the_set_loads_with_its_answers():
    assert len(CASES) == 40 and sum(1 for case in CASES.values() if case.follow_up_gold) == 10
    assert len(targets(list(CASES.values()))) == 36
    assert CASES["t01"].follow_up.startswith("Make those M8") and CASES["t27"].gold["missing"] == ["body.height"]


def test_the_data_version_ignores_windows_line_endings(tmp_path):
    copy = tmp_path / FOLDER.name
    shutil.copytree(FOLDER, copy)
    text = (copy / "inputs.jsonl").read_text(encoding="utf-8")
    (copy / "inputs.jsonl").write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    assert data_version(copy) == data_version(FOLDER)
    (copy / "gold.json").write_text("{}", encoding="utf-8")
    assert data_version(copy) != data_version(FOLDER)


def test_a_set_whose_answers_do_not_match_is_refused(tmp_path):
    folder = small_set(tmp_path, ("t01", "t02"))
    gold = json.loads((folder / "gold.json").read_text(encoding="utf-8"))
    (folder / "gold.json").write_text(json.dumps({"t01": gold["t01"]}), encoding="utf-8")
    with pytest.raises(ValueError, match="same cases"):
        load_cases(folder)
    (folder / "gold.json").write_text(json.dumps({**gold, "t02": {"status": "INVALID"}}), encoding="utf-8")
    with pytest.raises(ValueError, match="t02"):
        load_cases(folder)


def test_the_same_part_written_another_way_scores_as_exact():
    gold = CASES["t04"].gold["spec"]
    explicit = json.loads(json.dumps(gold))
    explicit["holes"][0]["placement"] = {"kind": "explicit", "centers": [[x, 0] for x in (-90, -45, 0, 45, 90)]}
    assert compare(explicit, gold) == {key: True for key in compare(gold, gold)}


def test_each_kind_of_mistake_is_reported_on_its_own():
    gold = CASES["t13"].gold["spec"]
    wrong = json.loads(json.dumps(gold))
    wrong["holes"][0].pop("thread")
    wrong["holes"][0]["diameter"] = 6.0
    wrong["pockets"][0]["depth"] = 11
    result = compare(wrong, gold)
    assert result["valid"] and not result["exact"]
    assert [key for key, value in result.items() if not value] == ["exact", "holes", "threads", "pockets"]


@pytest.mark.parametrize("produced", [None, "spec", {"schema_version": "1.0"}])
def test_a_missing_or_broken_answer_scores_nothing(produced):
    result = compare(produced, CASES["t02"].gold["spec"])
    assert not any(result.values())


def test_an_invalid_gold_answer_cannot_be_scored_against():
    with pytest.raises(ValueError):
        compare(CASES["t02"].gold["spec"], CASES["t33"].gold["spec"])


def test_the_result_file_carries_its_settings():
    rows = [
        {"case": "t01", "status": "VERIFIED"},
        {"case": "t02", "status": "FAIL"},
        {"case": "t03", "status": "VERIFIED"},
    ]
    result = result_file("kind", {"a": 1}, "model-x", "set:abc", rows)
    assert set(result) == {"kind", "model", "data_version", "date", "config", "summary", "cases"}
    assert result["summary"] == {"cases": 3, "counts": {"FAIL": 1, "VERIFIED": 2}}
    assert result["date"].endswith("+00:00") and result["cases"] == rows


def test_the_reference_programs_verify_through_the_worker(tmp_path):
    out = tmp_path / "result.json"
    assert main(["--data", str(small_set(tmp_path, ("t25", "t33"))), "--out", str(out)]) == 0
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["summary"] == {"cases": 1, "counts": {"VERIFIED": 1}}
    assert result["model"] == "reference" and result["data_version"].startswith("test_set_small:")
    assert result["cases"][0]["case"] == "t25" and result["config"]["program"] == "rcq_source"
