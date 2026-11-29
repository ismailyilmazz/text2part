import hashlib
import json
import socket
from pathlib import Path

import pytest

from scripts.run_space_eval import main
from text2part.agent import service as service_module
from text2part.agent.models import ModelError, ScriptedModel
from text2part.agent.prompts import PROMPT_VERSION
from text2part.core.source import rcq_source
from text2part.core.spec import check_proposal
from text2part.evaluation.data import load_cases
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
    assert gold["missing"] == ["body.height"]
    assert spec_row("t27", gold, asked(effect("body.height")))["correct"]
    wrong = spec_row("t27", gold, asked(effect("holes.0.depth")))
    assert not wrong["correct"] and wrong["missed_paths"] == ["body.height"] and not wrong["target_unknown"]
    open_question = spec_row("t27", gold, asked({"id": "q", "text": "How thick?", "options": ["5 mm"]}))
    assert not open_question["correct"] and open_question["target_unknown"]
    assert not spec_row("t27", gold, confirm("VALID", {}, questions=[effect("body.height")]))["correct"]


def test_a_question_inside_the_missing_part_counts_but_a_similar_name_does_not():
    gold = CASES["t29"].gold
    assert gold["missing"] == ["holes.0.placement"]
    assert spec_row("t29", gold, asked(effect("holes.0.placement.inset")))["correct"]
    assert not spec_row("t29", gold, asked(effect("holes.0.placements")))["correct"]
    assert not spec_row("t29", gold, asked(effect("holes.0")))["correct"]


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
    assert spec_row("t33", gold, confirm("INVALID", {}, issues=issues("R3", "R8")))["correct"]
    wrong = spec_row("t33", gold, confirm("INVALID", {}, issues=issues("R4")))
    assert not wrong["correct"] and wrong["missed_codes"] == ["R3"]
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
    assert row["correct"] and row["missed_features"] == []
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
        {"kind": "follow", **spec_row("t01:follow_up", t01.follow_up_gold, confirm("VALID", t01.gold["spec"]))},
        {"kind": "code", **code_row("t01", done("VERIFIED", "FAIL", "VERIFIED"))},
        {"kind": "code", **code_row("t02", {"phase": "error"})},
        {"kind": "code", **code_row("t01:follow_up", done("VERIFIED", "VERIFIED"))},
    ]
    result = summary(rows)
    assert result["spec"]["by_status"] == {
        "NEEDS_ANSWER": {"cases": 1, "correct": 0, "target_unknown": 1},
        "VALID": {"cases": 1, "correct": 1},
    }
    assert (result["spec"]["cases"], result["spec"]["correct"], result["spec"]["parts"]["cases"]) == (2, 1, 1)
    follow = result["follow"]
    assert (follow["cases"], follow["correct"], follow["errors"]) == (1, 0, 0)
    assert follow["by_status"] == {"VALID": {"cases": 1, "correct": 0}}
    assert follow["parts"]["cases"] == 1 and follow["parts"]["correct"]["exact"] == 0
    assert follow["parts"]["correct"]["holes"] == 0 and follow["parts"]["correct"]["body"] == 1
    assert result["code"] == {"cases": 2, "verified_by_budget": {"0": 0, "1": 1, "2": 1, "3": 1}, "errors": 1}
    assert result["code_follow"] == {"cases": 1, "verified_by_budget": {"0": 1, "1": 1, "2": 1, "3": 1}, "errors": 0}
    assert result["model_calls"] == 1 + 1 + 1 + 2 + 1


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


def small_set(tmp_path: Path, names: tuple) -> Path:
    folder = tmp_path / "test_set_small"
    folder.mkdir()
    rows = [line for line in (FOLDER / "inputs.jsonl").read_text(encoding="utf-8").splitlines() if line]
    gold = json.loads((FOLDER / "gold.json").read_text(encoding="utf-8"))
    (folder / "inputs.jsonl").write_text(
        "\n".join(line for line in rows if json.loads(line)["id"] in names) + "\n", encoding="utf-8"
    )
    (folder / "gold.json").write_text(json.dumps({name: gold[name] for name in names}), encoding="utf-8")
    return folder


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
    log, out = tmp_path / "log.jsonl", tmp_path / "result.json"
    arguments = ["--space", address, "--data", str(small_set(tmp_path, ("t01", "t27"))), "--log", str(log)]
    arguments += ["--out", str(out), "--model", "scripted", "--space-commit", COMMIT]
    assert main(arguments) == 0
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["model"] == "scripted" and result["config"]["space"] == address
    assert result["config"]["space_commit"] == COMMIT and result["config"]["prompt_versions"] == [PROMPT_VERSION]
    assert all((row["prompt_version"], row["code_commit"]) == (PROMPT_VERSION, COMMIT) for row in result["cases"])
    spec, follow = result["summary"]["spec"], result["summary"]["follow"]
    assert (spec["cases"], spec["correct"], follow["cases"], follow["correct"]) == (2, 2, 1, 1)
    assert spec["by_status"] == {
        "NEEDS_ANSWER": {"cases": 1, "correct": 1, "target_unknown": 0},
        "VALID": {"cases": 1, "correct": 1},
    }
    verified = {"cases": 1, "verified_by_budget": {"0": 1, "1": 1, "2": 1, "3": 1}, "errors": 0}
    assert result["summary"]["code"] == result["summary"]["code_follow"] == verified
    assert (model.count("SPEC"), model.count("EDIT"), model.count("CODE")) == (2, 1, 2)
    assert main(arguments) == 0
    assert model.count() == 5 and len(log.read_text(encoding="utf-8").splitlines()) == 5


def test_the_exam_stops_at_a_quota_error_and_keeps_what_it_has(tmp_path, local_space):
    model = ScriptedModel({"SPEC": [ModelError("quota_exceeded", "HTTP 429", 3600)]})
    log, out = tmp_path / "log.jsonl", tmp_path / "result.json"
    arguments = ["--space", local_space(model), "--data", str(small_set(tmp_path, ("t01", "t02"))), "--log", str(log)]
    arguments += ["--out", str(out), "--model", "scripted", "--space-commit", COMMIT]
    assert main(arguments) == 1
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [(row["kind"], row["case"], row["error"]) for row in rows] == [("spec", "t01", "quota_exceeded")]
    assert model.count() == 1 and json.loads(out.read_text(encoding="utf-8"))["summary"]["spec"]["cases"] == 1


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
    log, out = tmp_path / "log.jsonl", tmp_path / "result.json"
    arguments = ["--space", local_space(model), "--data", str(small_set(tmp_path, ("t02",))), "--log", str(log)]
    arguments += ["--out", str(out), "--model", "scripted", "--space-commit", COMMIT]
    assert main(arguments) == 0
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [(row["kind"], row["status"], row.get("retry_after")) for row in rows] == [
        ("spec", "ERROR", 1),
        ("spec", "VALID", None),
        ("code", "VERIFIED", None),
    ]
    assert json.loads(out.read_text(encoding="utf-8"))["summary"]["spec"]["correct"] == 1


def test_the_exam_stops_when_the_space_runs_another_commit(tmp_path, local_space, monkeypatch, capsys):
    t02 = CASES["t02"]
    model = ScriptedModel({"SPEC": [json.dumps({"spec": t02.gold["spec"]})]})
    address = local_space(model)
    monkeypatch.setattr(service_module, "CODE_COMMIT", "f" * 40)
    log, out = tmp_path / "log.jsonl", tmp_path / "result.json"
    arguments = ["--space", address, "--data", str(small_set(tmp_path, ("t02",))), "--log", str(log)]
    arguments += ["--out", str(out), "--model", "scripted", "--space-commit", COMMIT]
    assert main(arguments) == 1
    assert log.read_text(encoding="utf-8") == "" and model.count() == 1
    assert "runs commit " + "f" * 40 in capsys.readouterr().out


def test_results_of_another_experiment_are_never_mixed_in(tmp_path):
    data = str(small_set(tmp_path, ("t02",)))
    log, out = tmp_path / "log.jsonl", tmp_path / "result.json"
    arguments = ["--space", "http://127.0.0.1:9", "--data", data, "--log", str(log), "--out", str(out)]
    arguments += ["--model", "scripted", "--space-commit", COMMIT]
    old_row = {"kind": "spec", "case": "t02", "status": "VALID", "code_commit": None}
    log.write_text(json.dumps(old_row) + "\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="use a new log file"):
        main(arguments)
    log.unlink()
    out.write_bytes((RESULTS / "space_a_84c14eb_test_set_v1.json").read_bytes())
    with pytest.raises(SystemExit, match="holds another experiment"):
        main(arguments)
    assert out.read_bytes() == (RESULTS / "space_a_84c14eb_test_set_v1.json").read_bytes() and not log.exists()


def test_the_space_commit_must_be_a_full_sha(tmp_path, capsys):
    arguments = ["--log", str(tmp_path / "log"), "--out", str(tmp_path / "out"), "--model", "m"]
    with pytest.raises(SystemExit):
        main([*arguments, "--space-commit", "84c14eb"])
    assert "full 40 character commit" in capsys.readouterr().err


def test_experiment_a_is_kept_as_it_was_recorded():
    for name, digest in EXPERIMENT_A.items():
        content = (RESULTS / name).read_bytes().replace(b"\r\n", b"\n")
        assert hashlib.sha256(content).hexdigest() == digest
    result = json.loads((RESULTS / "space_a_84c14eb_test_set_v1.json").read_text(encoding="utf-8"))
    assert result["config"]["space_commit"] == "84c14eb" and result["model"] == "gemini-3-flash-preview"
