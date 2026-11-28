import json
import socket
from pathlib import Path

import pytest

from scripts.run_space_eval import main
from text2part.agent.models import ModelError, ScriptedModel
from text2part.core.source import rcq_source
from text2part.core.spec import check_proposal
from text2part.evaluation.data import load_cases
from text2part.evaluation.space import code_row, spec_row, status_of, summary
from text2part.server import build_service, create_app

FOLDER = Path(__file__).resolve().parent.parent / "eval" / "test_set_v1"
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


def test_questions_invalid_parts_and_errors_are_scored_by_status():
    assert spec_row("t27", CASES["t27"].gold, confirm("NEEDS_ANSWER", {}))["correct"]
    assert not spec_row("t27", CASES["t27"].gold, confirm("VALID", {}))["correct"]
    assert spec_row("t33", CASES["t33"].gold, confirm("INVALID", {}))["correct"]
    row = spec_row("t33", CASES["t33"].gold, {"phase": "error", "code": "unreachable", "message": "no route"})
    assert row == {
        "case": "t33",
        "expected": "INVALID",
        "status": "ERROR",
        "model_calls": None,
        "error": "unreachable",
        "message": "no route",
        "correct": False,
    }
    server = {"phase": "error", "error": {"code": "quota_exceeded", "message": "HTTP 429", "retry_after": 60}}
    assert (spec_row("t33", CASES["t33"].gold, server)["error"], code_row("t01", server)["error"]) == (
        "quota_exceeded",
        "quota_exceeded",
    )


def test_unsupported_features_are_found_in_the_list_or_the_issue_text():
    gold = CASES["t40"].gold
    response = done("UNSUPPORTED", issues=["Not supported: inch_units.", "Not supported: text.", "an L shaped outline"])
    response["unsupported"] = [{"feature": "non_rectangular_outline"}]
    row = spec_row("t40", gold, response)
    assert row["correct"] and row["all_features"]
    assert row["features"] == ["inch_units", "non_rectangular_outline", "text"]
    partial = spec_row("t40", gold, done("UNSUPPORTED", issues=["Not supported: text2part units."]))
    assert partial["correct"] and not partial["all_features"] and partial["features"] == []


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


def test_the_summary_counts_by_expected_status_and_by_budget():
    spec_rows = [
        spec_row("t02", CASES["t02"].gold, confirm("VALID", CASES["t02"].gold["spec"])),
        spec_row("t27", CASES["t27"].gold, confirm("VALID", {})),
    ]
    code_rows = [code_row("t01", done("VERIFIED", "FAIL", "VERIFIED")), code_row("t02", {"phase": "error"})]
    result = summary(spec_rows, code_rows)
    assert result["spec"] == {
        "cases": 2,
        "correct": 1,
        "by_status": {"VALID": {"cases": 1, "correct": 1}, "NEEDS_ANSWER": {"cases": 1, "correct": 0}},
    }
    assert result["spec_parts"]["cases"] == 1 and result["spec_parts"]["correct"]["exact"] == 1
    assert result["code"] == {"cases": 2, "verified_by_budget": {"0": 0, "1": 1, "2": 1, "3": 1}, "errors": 1}
    assert result["model_calls"] == 1 + 1 + 2


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def local_space(tmp_path):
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
    arguments += ["--out", str(out), "--model", "scripted", "--space-commit", "test"]
    assert main(arguments) == 0
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["model"] == "scripted" and result["config"]["space"] == address
    assert result["summary"]["spec"] == {
        "cases": 3,
        "correct": 3,
        "by_status": {"VALID": {"cases": 2, "correct": 2}, "NEEDS_ANSWER": {"cases": 1, "correct": 1}},
    }
    assert result["summary"]["code"] == {
        "cases": 2,
        "verified_by_budget": {"0": 2, "1": 2, "2": 2, "3": 2},
        "errors": 0,
    }
    assert (model.count("SPEC"), model.count("EDIT"), model.count("CODE")) == (2, 1, 2)
    assert main(arguments) == 0
    assert model.count() == 5 and len(log.read_text(encoding="utf-8").splitlines()) == 5


def test_the_exam_stops_at_a_quota_error_and_keeps_what_it_has(tmp_path, local_space):
    model = ScriptedModel({"SPEC": [ModelError("quota_exceeded", "HTTP 429", 3600)]})
    log, out = tmp_path / "log.jsonl", tmp_path / "result.json"
    arguments = ["--space", local_space(model), "--data", str(small_set(tmp_path, ("t01", "t02"))), "--log", str(log)]
    arguments += ["--out", str(out), "--model", "scripted", "--space-commit", "test"]
    assert main(arguments) == 1
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [(row["kind"], row["case"], row["error"]) for row in rows] == [("spec", "t01", "quota_exceeded")]
    assert model.count() == 1 and json.loads(out.read_text(encoding="utf-8"))["summary"]["spec"]["cases"] == 1
