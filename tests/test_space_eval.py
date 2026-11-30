import hashlib
import json
import re
import socket
from pathlib import Path

import pytest

from scripts import run_space_eval
from scripts.run_space_eval import main, scoring_version
from text2part.agent import service as service_module
from text2part.agent.models import ModelError, ScriptedModel
from text2part.agent.prompts import PROMPT_VERSION
from text2part.core.source import rcq_source
from text2part.core.spec import check_proposal
from text2part.evaluation.data import data_version, load_cases
from text2part.evaluation.space import code_row, spec_row, status_of, summary
from text2part.server import build_service, create_app

FOLDER = Path(__file__).resolve().parent.parent / "eval" / "test_set_v1"
RESULTS = FOLDER.parent / "results"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
EXPERIMENT_A = {
    "space_a_84c14eb_test_set_v1.json": "1993ae6ed91dc54cdbd359d081876d249ea01348689623337e5eef0fcbbcacb3",
    "space_a_84c14eb_test_set_v1.log.jsonl": "78385f5301eee409ad17337b2038be9cf2cb1484f33ba7f87e0b92d53937a3d6",
}
CASES = {case.id: case for case in load_cases(FOLDER)}


def program(spec: dict) -> str:
    return "```python\n" + rcq_source(check_proposal({"spec": spec}).spec) + "```"


def confirm(status: str, spec: dict | None = None, **extra) -> dict:
    return {"phase": "confirm", "spec_status": status, "spec": spec, "model_calls": 1, **extra}


def done(outcome: str, *statuses: str, **extra) -> dict:
    attempts = [{"number": index + 1, "status": status} for index, status in enumerate(statuses)]
    return {
        "phase": "done",
        "model_calls": len(statuses),
        "result": {"outcome": outcome, "attempts": attempts, **extra},
    }


def test_the_status_comes_from_the_phase():
    assert status_of(confirm("NEEDS_ANSWER")) == "NEEDS_ANSWER"
    assert status_of(done("UNSUPPORTED")) == "UNSUPPORTED"
    assert status_of({"phase": "error", "code": "model_timeout"}) == "ERROR"
    assert status_of({"phase": "incomplete"}) == status_of({}) == "UNKNOWN"


def test_a_complete_case_is_correct_only_with_the_exact_part():
    gold = CASES["t02"].gold
    assert spec_row("t02", gold, confirm("VALID", gold["spec"]))["correct"]
    other = json.loads(json.dumps(gold["spec"]))
    other["corner_radius"] = 9
    row = spec_row("t02", gold, confirm("VALID", other))
    assert not row["correct"] and not row["parts"]["corner_radius"] and row["parts"]["holes"]
    assert not spec_row("t02", gold, confirm("NEEDS_ANSWER", gold["spec"]))["correct"]


def asked(*questions: dict) -> dict:
    return confirm("NEEDS_ANSWER", {}, questions=list(questions))


def effect(path: str) -> dict:
    return {
        "id": "q",
        "text": "Which value?",
        "options": ["5 mm"],
        "effects": [{"option": 0, "path": path, "value": 5}],
    }


def test_a_question_is_correct_only_when_it_asks_for_the_missing_value():
    gold = CASES["t27"].gold
    assert gold["missing"] == ["body.height"] and "targets" not in gold
    right = spec_row("t27", gold, asked(effect("body.height")))
    assert (right["correct"], right["scoring"], right["missed_paths"], right["review_paths"]) == (True, "auto", [], [])
    wrong = spec_row("t27", gold, asked(effect("holes.0.depth")))
    assert (wrong["correct"], wrong["scoring"], wrong["missed_paths"]) == (False, "auto", ["body.height"])
    assert not spec_row("t27", gold, confirm("VALID", {}, questions=[effect("body.height")]))["correct"]


def test_a_question_without_a_target_goes_to_manual_review():
    gold = CASES["t27"].gold
    open_question = {"id": "q", "text": "How thick should the plate be?", "options": ["5 mm"]}
    row = spec_row("t27", gold, asked(open_question))
    assert (row["correct"], row["scoring"], row["review_paths"]) == (None, "manual_review", ["body.height"])
    assert row["output"]["questions"][0]["text"] == "How thick should the plate be?"
    both = spec_row("t27", gold, asked(open_question, effect("body.height")))
    assert (both["correct"], both["scoring"]) == (True, "auto")
    assert not spec_row("t27", gold, {**asked(open_question), "spec_status": "VALID"})["correct"]


def values(*paths: str) -> dict:
    effects = [{"option": 0, "path": path, "value": 10} for path in paths]
    return {"id": "q", "text": "Where should the holes go?", "options": ["10 mm"], "effects": effects}


PLACEMENT = "holes.0.placement"
CORNER_CENTERS = [f"{PLACEMENT}.centers.{hole}.{axis}" for hole in range(4) for axis in range(2)]
ROW_X = [f"{PLACEMENT}.centers.{hole}.0" for hole in range(4)]


@pytest.mark.parametrize(
    ("case", "questions", "correct", "scoring"),
    [
        ("t29", [[f"{PLACEMENT}.inset"]], True, "auto"),
        ("t29", [CORNER_CENTERS], True, "auto"),
        ("t29", [CORNER_CENTERS[:4], CORNER_CENTERS[4:]], True, "auto"),
        ("t29", [CORNER_CENTERS[:-1]], None, "manual_review"),
        ("t29", [[f"{PLACEMENT}.centers.2.1"]], None, "manual_review"),
        ("t29", [ROW_X], None, "manual_review"),
        ("t29", [[f"{PLACEMENT}.pitch_x", f"{PLACEMENT}.pitch_y"]], True, "auto"),
        ("t29", [[f"{PLACEMENT}.pitch_x"], [f"{PLACEMENT}.pitch_y"]], True, "auto"),
        ("t29", [[f"{PLACEMENT}.pitch_x"]], None, "manual_review"),
        ("t29", [[f"{PLACEMENT}.pitch_y"]], None, "manual_review"),
        ("t29", [[f"{PLACEMENT}s.inset"]], False, "auto"),
        ("t29", [["holes.0.diameter"]], False, "auto"),
        ("t32", [[f"{PLACEMENT}.center.0"]], True, "auto"),
        ("t32", [ROW_X], True, "auto"),
        ("t32", [ROW_X[:3]], None, "manual_review"),
        ("t32", [[f"{PLACEMENT}.centers.3.0"]], None, "manual_review"),
        ("t32", [[f"{PLACEMENT}.center.1"]], None, "manual_review"),
        ("t32", [["holes.1.placement.center.0"]], False, "auto"),
    ],
)
def test_a_missing_placement_needs_one_complete_set_of_targets(case, questions, correct, scoring):
    row = spec_row(case, CASES[case].gold, asked(*(values(*paths) for paths in questions)))
    assert (row["correct"], row["scoring"]) == (correct, scoring)


def test_a_fastener_question_points_at_its_paths():
    gold = CASES["t28"].gold
    fastener = {"id": "m6_fit", "text": "Which fit?", "fastener": {"size": "M6", "paths": ["holes.0.diameter"]}}
    row = spec_row("t28", gold, asked(fastener))
    assert row["correct"] and row["output"]["questions"] == [
        {"id": "m6_fit", "text": "Which fit?", "targets": ["holes.0.diameter"]}
    ]


def issues(*codes: str) -> list:
    return [{"code": code, "severity": "invalid", "path": "holes.0.depth", "message": "Too shallow."} for code in codes]


def test_an_invalid_case_needs_the_rule_the_gold_answer_names():
    gold = CASES["t33"].gold
    assert gold["codes"] == ["R3"]
    extra = spec_row("t33", gold, confirm("INVALID", {}, issues=issues("R3", "R8")))
    assert extra["correct"] and extra["unexpected_codes"] == ["R8"] and extra["missed_codes"] == []
    wrong = spec_row("t33", gold, confirm("INVALID", {}, issues=issues("R4")))
    assert not wrong["correct"] and wrong["missed_codes"] == ["R3"] and wrong["unexpected_codes"] == ["R4"]
    assert not spec_row("t33", gold, confirm("INVALID", {}))["correct"]
    assert not spec_row("t33", gold, confirm("VALID", {}, issues=issues("R3")))["correct"]


def refused(*features: str, **extra) -> dict:
    response = done("UNSUPPORTED", issues=[f"Not supported: {name}." for name in features])
    unsupported = [{"feature": name, "detail": "said by the user"} for name in features]
    issues = [{"code": "U_DECLARED", "severity": "unsupported", "path": "unsupported.0", "message": "x"}]
    return {**response, "spec_report": {"status": "UNSUPPORTED", "unsupported": unsupported, "issues": issues}, **extra}


def test_an_unsupported_case_needs_every_feature_in_the_structured_list():
    gold = CASES["t40"].gold
    row = spec_row("t40", gold, refused("inch_units", "non_rectangular_outline", "text", "boss"))
    assert row["correct"] and row["missed_features"] == [] and row["unexpected_features"] == ["boss"]
    assert row["output"]["unsupported"] == ["boss", "inch_units", "non_rectangular_outline", "text"]
    partial = spec_row("t40", gold, refused("inch_units", "text"))
    assert not partial["correct"] and partial["missed_features"] == ["non_rectangular_outline"]
    text_only = done("UNSUPPORTED", issues=["Not supported: inch_units.", "Not supported: text.", "an L outline"])
    assert not spec_row("t40", gold, text_only)["correct"]


def test_only_checked_fields_of_the_model_answer_are_kept():
    question = {**effect("body." + "h" * 200), "text": "How thick? " * 40, "options": ["option words " * 9]}
    response = asked(question)
    response["unsupported"] = [{"feature": "chamfer", "detail": "free text " * 20}, {"feature": "laser"}]
    response["issues"] = [{"code": "SCHEMA", "severity": "invalid", "path": "spec." + "k" * 300, "message": "m" * 500}]
    output = spec_row("t27", CASES["t27"].gold, response)["output"]
    assert output == {
        "spec": {},
        "questions": [{"id": "q", "text": ("How thick? " * 40)[:300], "targets": [("body." + "h" * 200)[:80]]}],
        "unsupported": ["chamfer"],
        "issues": [{"code": "SCHEMA", "path": ("spec." + "k" * 300)[:80]}],
    }
    assert "option words" not in json.dumps(output) and "free text" not in json.dumps(output)


def test_every_row_records_the_prompt_and_the_commit_the_server_reported():
    versions = {"prompt_version": "0123456789ab", "code_commit": "c" * 40}
    spec = spec_row("t27", CASES["t27"].gold, {**asked(), **versions})
    code = code_row("t01", {**done("VERIFIED", "VERIFIED"), **versions})
    assert {key: spec[key] for key in versions} == {key: code[key] for key in versions} == versions
    assert code_row("t01", done("VERIFIED", "VERIFIED"))["code_commit"] is None


def test_an_error_keeps_its_code_and_message():
    row = spec_row("t33", CASES["t33"].gold, {"phase": "error", "code": "unreachable", "message": "no route"})
    assert row == {
        "case": "t33",
        "expected": "INVALID",
        "status": "ERROR",
        "model_calls": None,
        "prompt_version": None,
        "code_commit": None,
        "scoring": "auto",
        "error": "unreachable",
        "message": "no route",
        "correct": False,
    }
    server = {"phase": "error", "error": {"code": "quota_exceeded", "message": "HTTP 429", "retry_after": 60}}
    assert (spec_row("t33", CASES["t33"].gold, server)["error"], code_row("t01", server)["error"]) == (
        "quota_exceeded",
        "quota_exceeded",
    )


@pytest.mark.parametrize(
    ("statuses", "outcome", "budgets"),
    [
        (("VERIFIED",), "VERIFIED", [True, True, True, True]),
        (("FAIL", "ERROR", "VERIFIED"), "VERIFIED", [False, False, True, True]),
        (("FAIL", "FAIL", "FAIL", "FAIL"), "FAIL", [False, False, False, False]),
        (("UNVERIFIED",), "UNVERIFIED", [False, False, False, False]),
    ],
)
def test_one_run_gives_the_result_for_every_repair_budget(statuses, outcome, budgets):
    row = code_row("t01", done(outcome, *statuses))
    assert row["attempts"] == list(statuses) and list(row["budgets"].values()) == budgets


def test_first_requests_and_follow_ups_are_summed_separately():
    t01 = CASES["t01"]
    rows = [
        {"kind": "spec", **spec_row("t02", CASES["t02"].gold, confirm("VALID", CASES["t02"].gold["spec"]))},
        {"kind": "spec", **spec_row("t27", CASES["t27"].gold, asked({"id": "q", "text": "How thick?"}))},
        {"kind": "spec", **spec_row("t28", CASES["t28"].gold, asked(effect("holes.0.depth")))},
        {"kind": "spec", **spec_row("t33", CASES["t33"].gold, confirm("INVALID", {}, issues=issues("R3", "R8")))},
        {"kind": "follow", **spec_row("t01:follow_up", t01.follow_up_gold, confirm("VALID", t01.gold["spec"]))},
        {"kind": "code", **code_row("t01", done("VERIFIED", "FAIL", "VERIFIED"))},
        {"kind": "code", **code_row("t02", {"phase": "error"})},
        {"kind": "code", **code_row("t01:follow_up", done("VERIFIED", "VERIFIED"))},
    ]
    result = summary(rows)
    spec = result["spec"]
    assert {key: spec[key] for key in ("cases", "scored_cases", "manual_review_cases", "correct", "errors")} == {
        "cases": 4,
        "scored_cases": 3,
        "manual_review_cases": 1,
        "correct": 2,
        "errors": 0,
    }
    assert spec["by_status"] == {
        "INVALID": {"cases": 1, "scored_cases": 1, "manual_review_cases": 0, "correct": 1, "with_unexpected": 1},
        "NEEDS_ANSWER": {"cases": 2, "scored_cases": 1, "manual_review_cases": 1, "correct": 0},
        "VALID": {"cases": 1, "scored_cases": 1, "manual_review_cases": 0, "correct": 1},
    }
    assert spec["parts"]["cases"] == 1 and spec["parts"]["correct"]["exact"] == 1
    follow = result["follow"]
    assert (follow["cases"], follow["scored_cases"], follow["correct"], follow["errors"]) == (1, 1, 0, 0)
    assert follow["parts"]["correct"]["exact"] == 0 and follow["parts"]["correct"]["holes"] == 0
    assert follow["parts"]["correct"]["body"] == 1
    assert result["code"] == {"cases": 2, "verified_by_budget": {"0": 0, "1": 1, "2": 1, "3": 1}, "errors": 1}
    assert result["code_follow"] == {"cases": 1, "verified_by_budget": {"0": 1, "1": 1, "2": 1, "3": 1}, "errors": 0}
    assert result["model_calls"] == 1 + 1 + 1 + 1 + 1 + 2 + 1


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def local_space(tmp_path, monkeypatch):
    monkeypatch.setattr(service_module, "CODE_COMMIT", COMMIT)
    apps = []

    def start(model: ScriptedModel) -> str:
        app = create_app(build_service(model, tmp_path / f"state{len(apps)}.sqlite"))
        port = free_port()
        app.launch(server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True)
        apps.append(app)
        return f"http://127.0.0.1:{port}"

    yield start
    for app in apps:
        app.close()


def small_set(tmp_path: Path, names: tuple, folder_name: str = "test_set_small") -> Path:
    folder = tmp_path / folder_name
    folder.mkdir()
    rows = [line for line in (FOLDER / "inputs.jsonl").read_text(encoding="utf-8").splitlines() if line]
    gold = json.loads((FOLDER / "gold.json").read_text(encoding="utf-8"))
    (folder / "inputs.jsonl").write_text(
        "\n".join(line for line in rows if json.loads(line)["id"] in names) + "\n", encoding="utf-8"
    )
    (folder / "gold.json").write_text(json.dumps({name: gold[name] for name in names}), encoding="utf-8")
    return folder


def exam(space: str, data: Path, folder: Path, **changes: str) -> list:
    options = {"space": space, "data": str(data), "log": str(folder / "log.jsonl"), "out": str(folder / "out.json")}
    options |= {"model": "scripted", "space_commit": COMMIT, **changes}
    return [part for key, value in options.items() for part in ("--" + key.replace("_", "-"), value)]


def lines(path: Path) -> list:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_the_whole_exam_runs_against_a_local_server_and_resumes(tmp_path, local_space):
    t01 = CASES["t01"]
    question = {"id": "thickness", "text": "How thick is the plate?", "options": ["5 mm", "8 mm"]}
    question["effects"] = [
        {"option": 0, "path": "body.height", "value": 5},
        {"option": 1, "path": "body.height", "value": 8},
    ]
    guessed = {**json.loads(json.dumps(t01.gold["spec"])), "body": {"length": 120, "width": 80, "height": 5}}
    guessed.pop("holes")
    model = ScriptedModel(
        {
            "SPEC": [json.dumps({"spec": t01.gold["spec"]}), json.dumps({"spec": guessed, "questions": [question]})],
            "EDIT": [json.dumps({"spec": t01.follow_up_gold["spec"]})],
            "CODE": [program(t01.gold["spec"]), program(t01.follow_up_gold["spec"])],
        }
    )
    address = local_space(model)
    data = small_set(tmp_path, ("t01", "t27"))
    arguments = exam(address, data, tmp_path)
    assert main(arguments) == 0
    result = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    manifest = {
        "space": address,
        "space_commit": COMMIT,
        "model": "scripted",
        "data_version": data_version(data),
        "parts": "spec,follow,code",
        "max_repairs": 3,
        "scoring_version": scoring_version(),
    }
    assert result["config"] == {**manifest, "prompt_version": PROMPT_VERSION}
    assert re.fullmatch(r"[0-9a-f]{12}", manifest["scoring_version"])
    assert lines(tmp_path / "log.jsonl")[0] == {"kind": "manifest", "manifest": manifest}
    assert all((row["prompt_version"], row["code_commit"]) == (PROMPT_VERSION, COMMIT) for row in result["cases"])
    spec, follow = result["summary"]["spec"], result["summary"]["follow"]
    assert (spec["cases"], spec["scored_cases"], spec["correct"], follow["cases"], follow["correct"]) == (2, 2, 2, 1, 1)
    verified = {"cases": 1, "verified_by_budget": {"0": 1, "1": 1, "2": 1, "3": 1}, "errors": 0}
    assert result["summary"]["code"] == result["summary"]["code_follow"] == verified
    assert (model.count("SPEC"), model.count("EDIT"), model.count("CODE")) == (2, 1, 2)
    assert main(arguments) == 0
    assert model.count() == 5 and len(lines(tmp_path / "log.jsonl")) == 6
    assert [row["case"] for row in json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))["cases"]] == [
        "t01",
        "t01:follow_up",
        "t01",
        "t01:follow_up",
        "t27",
    ]


def test_the_exam_stops_at_a_quota_error_and_keeps_what_it_has(tmp_path, local_space):
    model = ScriptedModel({"SPEC": [ModelError("quota_exceeded", "HTTP 429", 3600)]})
    assert main(exam(local_space(model), small_set(tmp_path, ("t01", "t02")), tmp_path)) == 1
    rows = lines(tmp_path / "log.jsonl")[1:]
    assert [(row["kind"], row["case"], row["error"]) for row in rows] == [("spec", "t01", "quota_exceeded")]
    result = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    assert model.count() == 1 and result["summary"]["spec"]["cases"] == 1 and result["config"]["prompt_version"] is None


def test_a_short_rate_limit_is_waited_out_and_the_step_retried(tmp_path, local_space):
    t02 = CASES["t02"]
    model = ScriptedModel(
        {
            "SPEC": [
                ModelError("quota_exceeded", "HTTP 429, try again in 1 seconds", 1),
                json.dumps({"spec": t02.gold["spec"]}),
            ],
            "CODE": [program(t02.gold["spec"])],
        }
    )
    assert main(exam(local_space(model), small_set(tmp_path, ("t02",)), tmp_path)) == 0
    assert [(row["kind"], row["status"], row.get("retry_after")) for row in lines(tmp_path / "log.jsonl")[1:]] == [
        ("spec", "ERROR", 1),
        ("spec", "VALID", None),
        ("code", "VERIFIED", None),
    ]
    assert json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))["summary"]["spec"]["correct"] == 1


def test_the_exam_stops_when_the_space_runs_another_commit(tmp_path, local_space, monkeypatch, capsys):
    model = ScriptedModel({"SPEC": [json.dumps({"spec": CASES["t02"].gold["spec"]})]})
    address = local_space(model)
    monkeypatch.setattr(service_module, "CODE_COMMIT", "f" * 40)
    assert main(exam(address, small_set(tmp_path, ("t02",)), tmp_path)) == 1
    assert [row["kind"] for row in lines(tmp_path / "log.jsonl")] == ["manifest"] and model.count() == 1
    assert "runs commit " + "f" * 40 in capsys.readouterr().out


def test_the_exam_stops_when_the_prompt_version_changes(tmp_path, local_space, monkeypatch, capsys):
    t02, t03 = CASES["t02"], CASES["t03"]
    replies = [json.dumps({"spec": t02.gold["spec"]}), ModelError("quota_exceeded", "HTTP 429", 3600)]
    model = ScriptedModel({"SPEC": [*replies, json.dumps({"spec": t03.gold["spec"]})]})
    arguments = exam(local_space(model), small_set(tmp_path, ("t02", "t03")), tmp_path, parts="spec")
    assert main(arguments) == 1
    monkeypatch.setattr(service_module, "PROMPT_VERSION", "0" * 12)
    assert main(arguments) == 1
    assert [(row["kind"], row.get("case"), row.get("status")) for row in lines(tmp_path / "log.jsonl")] == [
        ("manifest", None, None),
        ("spec", "t02", "VALID"),
        ("spec", "t03", "ERROR"),
    ]
    assert f"prompt version changed from {PROMPT_VERSION} to 000000000000" in capsys.readouterr().out
    assert json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))["config"]["prompt_version"] == PROMPT_VERSION


def test_a_run_that_crashed_before_writing_its_result_continues(tmp_path, local_space, monkeypatch):
    model = ScriptedModel(
        {"SPEC": [ModelError("quota_exceeded", "HTTP 429", 3600), json.dumps({"spec": CASES["t02"].gold["spec"]})]}
    )
    arguments = exam(local_space(model), small_set(tmp_path, ("t02",)), tmp_path, parts="spec")
    assert main(arguments) == 1
    out = tmp_path / "out.json"
    assert json.loads(out.read_text(encoding="utf-8"))["config"]["prompt_version"] is None
    stale = out.read_bytes()

    def crash(rows: list) -> dict:
        raise RuntimeError("the process died before the result was written")

    with monkeypatch.context() as patch:
        patch.setattr(run_space_eval, "summary", crash)
        with pytest.raises(RuntimeError):
            main(arguments)
    assert out.read_bytes() == stale and lines(tmp_path / "log.jsonl")[-1]["status"] == "VALID"
    assert main(arguments) == 0 and model.count() == 2
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["config"]["prompt_version"] == PROMPT_VERSION
    assert [(row["case"], row["status"]) for row in result["cases"]] == [("t02", "VALID")]


def test_the_scoring_version_covers_every_file_of_the_scoring_chain(tmp_path):
    assert run_space_eval.SCORING_FILES == (
        "text2part/evaluation/space.py",
        "text2part/evaluation/score.py",
        "text2part/evaluation/data.py",
        "text2part/evaluation/reference.py",
        "text2part/core/spec.py",
        "freecad_addon/text2part/t2p/client.py",
        "scripts/run_space_eval.py",
    )
    root = Path(__file__).resolve().parent.parent
    for name in run_space_eval.SCORING_FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes((root / name).read_bytes())
    original = scoring_version(tmp_path)
    assert original == scoring_version(root) == scoring_version()
    for name in run_space_eval.SCORING_FILES:
        content = (tmp_path / name).read_bytes()
        (tmp_path / name).write_bytes(content.replace(b"\n", b"\r\n"))
        assert scoring_version(tmp_path) == original
        (tmp_path / name).write_bytes(content + b"\n")
        assert scoring_version(tmp_path) != original, name
        (tmp_path / name).write_bytes(content)
    assert scoring_version(tmp_path) == original


def test_a_log_is_resumed_only_by_the_same_experiment(tmp_path, local_space, monkeypatch):
    t02 = CASES["t02"]
    model = ScriptedModel({"SPEC": [json.dumps({"spec": t02.gold["spec"]})]})
    address = local_space(model)
    data = small_set(tmp_path, ("t02",))
    assert main(exam(address, data, tmp_path, parts="spec")) == 0
    before = {name: (tmp_path / name).read_bytes() for name in ("log.jsonl", "out.json")}
    other_data = small_set(tmp_path, ("t02", "t03"), "test_set_other")
    changes = [
        ({"model": "other-model"}, "model"),
        ({"data": str(other_data)}, "data_version"),
        ({"space": "http://127.0.0.1:9"}, "space"),
        ({"parts": "spec,code"}, "parts"),
        ({"space_commit": "f" * 40}, "space_commit"),
    ]
    for change, field in changes:
        with pytest.raises(SystemExit, match=rf"another experiment \({field} differ\)"):
            main(exam(**{"space": address, "data": data, "folder": tmp_path, "parts": "spec", **change}))
    with monkeypatch.context() as patch:
        patch.setattr(run_space_eval, "scoring_version", lambda: "0" * 12)
        with pytest.raises(SystemExit, match=r"another experiment \(scoring_version differ\)"):
            main(exam(address, data, tmp_path, parts="spec"))
    assert {name: (tmp_path / name).read_bytes() for name in before} == before and model.count() == 1
    assert main(exam(address, data, tmp_path, parts="spec,spec")) == 0 and model.count() == 1


def written_log(folder: Path, data: Path, rows: list) -> list:
    manifest = {
        "space": "http://127.0.0.1:9",
        "space_commit": COMMIT,
        "model": "scripted",
        "data_version": data_version(data),
        "parts": "spec",
        "max_repairs": 3,
        "scoring_version": scoring_version(),
    }
    (folder / "log.jsonl").write_text(
        "\n".join(json.dumps(row) for row in [{"kind": "manifest", "manifest": manifest}, *rows]) + "\n",
        encoding="utf-8",
    )
    return exam("http://127.0.0.1:9", data, folder, parts="spec")


def success(case: str, prompt: str = PROMPT_VERSION) -> dict:
    return {"kind": "spec", "case": case, "status": "VALID", "code_commit": COMMIT, "prompt_version": prompt}


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([success("t02"), success("t03", "0" * 12)], "prompt version changed"),
        ([success("t02"), success("t02")], "two results for spec t02"),
        ([success("t02"), {**success("t03"), "kind": "code"}], "does not plan: code t03"),
        ([success("t02"), success("t04")], "does not plan: spec t04"),
        ([{**success("t02"), "code_commit": None}], "runs commit None"),
        ([{**success("t02"), "prompt_version": None}], "did not report a prompt version"),
    ],
)
def test_a_log_that_mixes_runs_is_refused(tmp_path, rows, message):
    arguments = written_log(tmp_path, small_set(tmp_path, ("t02", "t03")), rows)
    before = (tmp_path / "log.jsonl").read_bytes()
    with pytest.raises(SystemExit, match=message):
        main(arguments)
    assert (tmp_path / "log.jsonl").read_bytes() == before and not (tmp_path / "out.json").exists()


@pytest.mark.parametrize(
    ("rows", "recorded", "message"),
    [
        ([success("t02")], "0" * 12, f"records prompt version {'0' * 12} but the log has {PROMPT_VERSION}"),
        ([], PROMPT_VERSION, f"records prompt version {PROMPT_VERSION} but the log has None"),
    ],
)
def test_a_result_file_with_another_filled_prompt_version_is_refused(tmp_path, rows, recorded, message):
    arguments = written_log(tmp_path, small_set(tmp_path, ("t02", "t03")), rows)
    manifest = lines(tmp_path / "log.jsonl")[0]["manifest"]
    (tmp_path / "out.json").write_text(
        json.dumps({"config": {**manifest, "prompt_version": recorded}}), encoding="utf-8"
    )
    before = {name: (tmp_path / name).read_bytes() for name in ("log.jsonl", "out.json")}
    with pytest.raises(SystemExit, match=re.escape(message)):
        main(arguments)
    assert {name: (tmp_path / name).read_bytes() for name in before} == before


def test_an_output_file_is_reused_only_with_its_own_log(tmp_path):
    data = small_set(tmp_path, ("t02",))
    arguments = written_log(tmp_path, data, [])
    experiment_a = (RESULTS / "space_a_84c14eb_test_set_v1.json").read_bytes()
    (tmp_path / "out.json").write_bytes(experiment_a)
    with pytest.raises(SystemExit, match="holds another experiment"):
        main(arguments)
    (tmp_path / "log.jsonl").unlink()
    with pytest.raises(SystemExit, match="exists without its log"):
        main(arguments)
    assert (tmp_path / "out.json").read_bytes() == experiment_a and not (tmp_path / "log.jsonl").exists()


def test_the_log_of_experiment_a_cannot_be_continued(tmp_path):
    (tmp_path / "log.jsonl").write_bytes((RESULTS / "space_a_84c14eb_test_set_v1.log.jsonl").read_bytes())
    with pytest.raises(SystemExit, match="has no experiment manifest"):
        main(exam("http://127.0.0.1:9", FOLDER, tmp_path))


@pytest.mark.parametrize(
    ("option", "value", "message"),
    [
        ("--space-commit", "84c14eb", "full 40 character commit"),
        ("--parts", "spec,cod", "parts are spec, follow and code"),
    ],
)
def test_bad_options_are_refused(tmp_path, capsys, option, value, message):
    arguments = ["--log", str(tmp_path / "log"), "--out", str(tmp_path / "out"), "--model", "m"]
    arguments += ["--space-commit", COMMIT, option, value]
    with pytest.raises(SystemExit):
        main(arguments)
    assert message in capsys.readouterr().err


def test_experiment_a_is_kept_as_it_was_recorded():
    for name, digest in EXPERIMENT_A.items():
        content = (RESULTS / name).read_bytes().replace(b"\r\n", b"\n")
        assert hashlib.sha256(content).hexdigest() == digest
    result = json.loads((RESULTS / "space_a_84c14eb_test_set_v1.json").read_text(encoding="utf-8"))
    assert result["config"]["space_commit"] == "84c14eb" and result["model"] == "gemini-3-flash-preview"
