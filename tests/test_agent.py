import base64
import json
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from scripts.check_space_api import call_endpoint
from text2part.agent import prompts
from text2part.agent import service as service_module
from text2part.agent.graph import Agent, apply_effects, build_graph
from text2part.agent.models import ModelError, ScriptedModel
from text2part.agent.parsing import extract_code, extract_json
from text2part.agent.service import Service
from text2part.core.source import rcq_source
from text2part.core.spec import check_proposal
from text2part.rcq.executor import Execution
from text2part.rcq.ir import RcqError
from text2part.server import build_service, create_app

GOLDEN = Path(__file__).parent / "golden" / "specs"
P1 = json.loads((GOLDEN / "P1.json").read_text(encoding="utf-8"))["proposal"]
N9 = json.loads((GOLDEN / "N9.json").read_text(encoding="utf-8"))["proposal"]
N10 = json.loads((GOLDEN / "N10.json").read_text(encoding="utf-8"))["proposal"]
SPEC = P1["spec"]
BAD = {"spec": {**SPEC, "body": {"length": 60, "width": 40, "height": 5}, "corner_radius": 25}}


def fenced(code: str) -> str:
    return "```python\n" + code + "```"


def code_for(spec: dict) -> str:
    return fenced(rcq_source(check_proposal({"spec": spec}).spec))


def with_diameter(diameter: float) -> dict:
    holes = [{**SPEC["holes"][0], "diameter": diameter}]
    return {**SPEC, "holes": holes}


def report(status: str, code: str = "", difference: float = 0.0, problems: tuple = ()) -> dict:
    check = {
        "name": "symmetric_difference",
        "status": "PASS" if status == "VERIFIED" else status,
        "code": code,
        "message": problems[0] if problems else "",
        "problems": list(problems),
        "data": {"difference": difference},
    }
    return {"status": status, "code": code, "checks": [check]}


VERIFIED = Execution(ok=True, report=report("VERIFIED"), step=b"ISO-10303-21;")
UNVERIFIED = Execution(ok=True, report=report("UNVERIFIED", "boolean_unreliable"))
CRASHED = Execution(ok=False, error=RcqError("execute", "geometry_error", "fillet failed: no edges", 3, 9))


def failed(difference: float, problem: str = "Missing hole of diameter 6.00 mm at (24.00, 14.00).") -> Execution:
    return Execution(ok=True, report=report("FAIL", "geometry_mismatch", difference, (problem,)), step=b"PART")


class FakeExecutor:
    def __init__(self, outcomes: list):
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(self, program: object, spec: object) -> Execution:
        self.calls += 1
        return self.outcomes.pop(0)


def make(replies: dict, outcomes: list = (), saver: object = None, max_repairs: int = 3) -> tuple:
    model = ScriptedModel({task: list(items) for task, items in replies.items()})
    executor = FakeExecutor(list(outcomes))
    graph = build_graph(Agent(model, executor, max_repairs), saver if saver is not None else InMemorySaver())
    return Service(graph), model, executor


def new_id() -> str:
    return str(uuid.uuid4())


def start(service: Service, request_id: str, **extra) -> dict:
    return service.message({"request_id": request_id, "session_id": "s1", "message": "a 60 x 40 x 5 plate", **extra})


def act(service: Service, request_id: str, action: str, **extra) -> dict:
    return service.approve({"request_id": request_id, "action": action, **extra})


def test_scenario_1_new_part():
    service, model, executor = make({"SPEC": [json.dumps(P1)], "CODE": [code_for(SPEC)]}, [VERIFIED])
    request_id = new_id()
    response = start(service, request_id)
    assert (response["phase"], response["spec_status"]) == ("confirm", "VALID")
    assert response["spec"]["body"] == {"length": 60.0, "width": 40.0, "height": 5.0}
    assert model.count() == 1 and model.count("SPEC") == 1
    done = act(service, request_id, "approve")
    result = done["result"]
    assert (done["phase"], result["outcome"], result["revision"]) == ("done", "VERIFIED", 1)
    assert base64.b64decode(result["step_base64"]) == b"ISO-10303-21;"
    assert (model.count("CODE"), executor.calls) == (1, 1)


def test_scenario_2_edit_uses_the_base_and_one_edit_call():
    edited = with_diameter(8)
    service, model, _ = make({"EDIT": [json.dumps({"spec": edited})], "CODE": [code_for(edited)]}, [VERIFIED])
    request_id = new_id()
    response = start(service, request_id, message="make the holes 8 mm", base_spec=SPEC, base_revision=3)
    assert response["phase"] == "confirm" and response["spec"]["holes"][0]["diameter"] == 8
    assert (model.count("SPEC"), model.count("EDIT")) == (0, 1)
    task, prompt = model.calls[0]
    assert '"diameter": 6' in prompt and "make the holes 8 mm" in prompt
    result = act(service, request_id, "approve")["result"]
    assert (result["outcome"], result["base_revision"], result["revision"]) == ("VERIFIED", 3, 4)


def test_scenario_3_resume_runs_code_generation_once():
    service, model, executor = make({"SPEC": [json.dumps(P1)], "CODE": [code_for(SPEC)]}, [VERIFIED])
    request_id = new_id()
    start(service, request_id)
    act(service, request_id, "approve")
    assert (model.count("SPEC"), model.count("CODE"), executor.calls) == (1, 1, 1)


def test_scenario_4_lost_state_is_reported_and_the_request_can_be_sent_again():
    first, _, _ = make({"SPEC": [json.dumps(P1)]})
    request_id = new_id()
    start(first, request_id)
    restarted, model, _ = make({"SPEC": [json.dumps(P1)], "CODE": [code_for(SPEC)]}, [VERIFIED])
    response = act(restarted, request_id, "approve")
    assert (response["phase"], response["error"]["code"]) == ("error", "unknown_request")
    assert model.count() == 0
    again = new_id()
    assert start(restarted, again)["phase"] == "confirm"
    assert act(restarted, again, "approve")["result"]["outcome"] == "VERIFIED"


def test_scenario_5_repeated_requests_run_once():
    service, model, executor = make({"SPEC": [json.dumps(P1)], "CODE": [code_for(SPEC)]}, [VERIFIED])
    request_id = new_id()
    assert start(service, request_id) == start(service, request_id)
    assert model.count("SPEC") == 1
    first = act(service, request_id, "approve")
    assert act(service, request_id, "approve") == first
    assert (model.count("CODE"), executor.calls) == (1, 1)


def test_scenario_6_two_edits_on_the_same_base_run_independently():
    eight, ten = with_diameter(8), with_diameter(5)
    replies = {
        "EDIT": [json.dumps({"spec": eight}), json.dumps({"spec": ten})],
        "CODE": [code_for(eight), code_for(ten)],
    }
    service, model, _ = make(replies, [VERIFIED, VERIFIED])
    first, second = new_id(), new_id()
    start(service, first, message="8 mm holes", base_spec=SPEC, base_revision=3)
    start(service, second, message="5 mm holes", base_spec=SPEC, base_revision=3)
    results = [act(service, request_id, "approve")["result"] for request_id in (first, second)]
    assert [(result["base_revision"], result["revision"]) for result in results] == [(3, 4), (3, 4)]
    assert model.count("EDIT") == 2


def test_scenario_7_finished_request_returns_the_stored_result():
    service, model, executor = make({"SPEC": [json.dumps(P1)], "CODE": [code_for(SPEC)]}, [VERIFIED])
    request_id = new_id()
    start(service, request_id)
    done = act(service, request_id, "approve")
    assert act(service, request_id, "cancel") == done
    assert start(service, request_id) == done
    assert (model.count(), executor.calls) == (2, 1)


def test_same_request_id_with_different_content_is_rejected():
    service, model, _ = make({"SPEC": [json.dumps(P1)]})
    request_id = new_id()
    start(service, request_id)
    response = start(service, request_id, message="a different plate")
    assert response["error"]["code"] == "request_conflict"
    assert model.count() == 1


def test_concurrent_calls_on_one_request_run_the_model_once():
    def slow(prompt: str) -> str:
        time.sleep(0.3)
        return json.dumps(P1)

    service, model, executor = make({"SPEC": [slow], "CODE": [code_for(SPEC)]}, [VERIFIED])
    request_id = new_id()
    responses = []
    threads = [threading.Thread(target=lambda: responses.append(start(service, request_id))) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [response["phase"] for response in responses] == ["confirm"] * 3
    assert model.count("SPEC") == 1
    responses.clear()
    threads = [threading.Thread(target=lambda: responses.append(act(service, request_id, "approve"))) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [response["result"]["outcome"] for response in responses] == ["VERIFIED"] * 3
    assert (model.count("CODE"), executor.calls) == (1, 1)


def test_model_failure_is_reported_and_the_same_request_continues():
    service, model, _ = make({"SPEC": [ModelError("quota_exceeded", "GPU quota exceeded"), json.dumps(P1)]})
    request_id = new_id()
    response = start(service, request_id)
    assert (response["phase"], response["error"]["code"]) == ("error", "quota_exceeded")
    assert start(service, request_id)["phase"] == "confirm"
    assert model.count("SPEC") == 2


def test_edited_spec_skips_the_model():
    service, model, _ = make({})
    response = start(service, new_id(), message="", edited_spec=SPEC)
    assert (response["phase"], response["spec_status"]) == ("confirm", "VALID")
    assert model.count() == 0


def test_invalid_base_ends_without_a_model_call():
    service, model, _ = make({})
    response = start(service, new_id(), message="make it bigger", base_spec=BAD["spec"], base_revision=2)
    assert response["result"]["outcome"] == "INVALID_BASE"
    assert response["result"]["issues"] and model.count() == 0


def test_unsupported_spec_ends_without_code_generation():
    service, model, _ = make({"SPEC": [json.dumps(N9)]})
    response = start(service, new_id())
    assert (response["phase"], response["result"]["outcome"]) == ("done", "UNSUPPORTED")
    assert model.count() == 1
    assert response["spec_report"]["status"] == "UNSUPPORTED"
    assert [item["feature"] for item in response["spec_report"]["unsupported"]] == ["counterbore"]
    assert "U_DECLARED" in [issue["code"] for issue in response["spec_report"]["issues"]]
    assert response["prompt_version"] == prompts.PROMPT_VERSION


class Installed:
    def __init__(self, text: str | None):
        self.text = text

    def read_text(self, name: str) -> str | None:
        return self.text if name == "direct_url.json" else None


@pytest.mark.parametrize(
    ("found", "commit"),
    [
        ('{"url": "https://x", "vcs_info": {"vcs": "git", "commit_id": "' + "a1" * 20 + '"}}', "a1" * 20),
        ('{"url": "https://x", "vcs_info": {"vcs": "git", "commit_id": "main"}}', None),
        ('{"url": "file:///x", "dir_info": {"editable": true}}', None),
        ("[1, 2]", None),
        ("not json", None),
        (None, None),
        (KeyError, None),
    ],
)
def test_the_server_reports_the_commit_it_was_installed_from(monkeypatch, found, commit):
    def distribution(name: str) -> Installed:
        if found is KeyError:
            raise service_module.PackageNotFoundError(name)
        return Installed(found)

    monkeypatch.setattr(service_module, "distribution", distribution)
    assert service_module.installed_commit() == commit


def test_invalid_spec_is_retried_once_with_its_problems():
    service, model, _ = make({"SPEC": [json.dumps(BAD), json.dumps(P1)]})
    response = start(service, new_id())
    assert (response["phase"], response["spec_status"]) == ("confirm", "VALID")
    assert model.count("SPEC") == 2
    assert "R6" not in model.calls[0][1] and "problems" in model.calls[1][1]


def test_invalid_spec_twice_stops_at_confirmation_and_cannot_be_approved():
    service, model, executor = make(
        {"SPEC": ["not json at all", json.dumps(BAD)], "CODE": [code_for(SPEC)]}, [VERIFIED]
    )
    request_id = new_id()
    response = start(service, request_id)
    assert (response["phase"], response["spec_status"]) == ("confirm", "INVALID")
    assert "not a single JSON object" in model.calls[1][1]
    refused = act(service, request_id, "approve")
    assert refused["phase"] == "confirm" and refused["notice"].startswith("The specification cannot be approved yet.")
    assert (model.count("CODE"), executor.calls) == (0, 0)
    fixed = act(service, request_id, "edit", spec=SPEC)
    assert (fixed["phase"], fixed["spec_status"]) == ("confirm", "VALID")
    assert act(service, request_id, "approve")["result"]["outcome"] == "VERIFIED"
    assert model.count("SPEC") == 2


def test_user_edit_that_is_invalid_goes_back_to_confirmation_without_a_model_call():
    service, model, _ = make({"SPEC": [json.dumps(P1)]})
    request_id = new_id()
    start(service, request_id)
    response = act(service, request_id, "edit", spec=BAD["spec"])
    assert (response["phase"], response["spec_status"]) == ("confirm", "INVALID")
    assert model.count() == 1


def test_open_question_blocks_approval():
    service, model, _ = make({"SPEC": [json.dumps(N10)]})
    request_id = new_id()
    assert start(service, request_id)["spec_status"] == "NEEDS_ANSWER"
    refused = act(service, request_id, "approve")
    assert refused["phase"] == "confirm" and "Answer the open question" in refused["notice"]
    assert model.count("CODE") == 0


def test_option_with_effects_is_applied_without_a_model_call():
    question = {
        "id": "clearance",
        "text": "Which clearance class for the M6 bolts?",
        "options": ["Medium (6.6 mm)", "Fine (6.4 mm)"],
        "effects": [
            {"option": 0, "path": "holes.0.diameter", "value": 6.6},
            {"option": 1, "path": "holes.0.diameter", "value": 6.4},
        ],
    }
    service, model, _ = make({"SPEC": [json.dumps({"spec": SPEC, "questions": [question]})]})
    request_id = new_id()
    assert start(service, request_id)["spec_status"] == "NEEDS_ANSWER"
    response = act(service, request_id, "answer", question_id="clearance", option=1)
    assert (response["spec_status"], response["spec"]["holes"][0]["diameter"]) == ("VALID", 6.4)
    assert response["questions"] == [] and model.count() == 1


@pytest.mark.parametrize(
    "answer, expected",
    [({"option": 0}, "Answer: Clearance hole"), ({"text": "a 6.6 mm hole"}, "Answer: a 6.6 mm hole")],
)
def test_answers_without_effects_go_to_the_edit_model(answer, expected):
    service, model, _ = make({"SPEC": [json.dumps(N10)], "EDIT": [json.dumps({"spec": SPEC})]})
    request_id = new_id()
    start(service, request_id)
    response = act(service, request_id, "answer", question_id="m6_hole_type", **answer)
    assert response["spec_status"] == "VALID"
    assert model.count("EDIT") == 1 and expected in model.calls[-1][1]


def test_option_whose_effect_breaks_the_spec_goes_to_the_edit_model():
    question = {
        "id": "clearance",
        "text": "Which clearance class for the M6 bolts?",
        "options": ["Huge"],
        "effects": [{"option": 0, "path": "holes.0.diameter", "value": 1000}],
    }
    service, model, _ = make({"SPEC": [json.dumps({"spec": SPEC, "questions": [question]})], "EDIT": [json.dumps(P1)]})
    request_id = new_id()
    start(service, request_id)
    response = act(service, request_id, "answer", question_id="clearance", option=0)
    assert response["spec_status"] == "VALID"
    assert model.count("EDIT") == 1 and "Answer: Huge" in model.calls[-1][1]


def test_unknown_question_is_explained():
    service, _, _ = make({"SPEC": [json.dumps(N10)]})
    request_id = new_id()
    start(service, request_id)
    response = act(service, request_id, "answer", question_id="nope", option=0)
    assert response["phase"] == "confirm" and response["notice"] == "That question is not open any more."


def test_cancel_ends_the_request():
    service, model, _ = make({"SPEC": [json.dumps(P1)]})
    request_id = new_id()
    start(service, request_id)
    assert act(service, request_id, "cancel")["result"]["outcome"] == "CANCELLED"
    assert model.count() == 1


def approved(replies: dict, outcomes: list, max_repairs: int = 3) -> tuple:
    service, model, executor = make({"SPEC": [json.dumps(P1)], **replies}, outcomes, max_repairs=max_repairs)
    request_id = new_id()
    start(service, request_id)
    return act(service, request_id, "approve")["result"], model, executor


def test_compile_error_is_repaired_with_its_feedback():
    result, model, executor = approved(
        {"CODE": [fenced("import cadquery as cq\nresult = 42\n")], "REPAIR": [code_for(SPEC)]}, [VERIFIED]
    )
    assert result["outcome"] == "VERIFIED"
    assert [attempt["status"] for attempt in result["attempts"]] == ["ERROR", "VERIFIED"]
    assert "The variable result must be a workplane." in model.calls[-1][1]
    assert executor.calls == 1


def test_execution_error_and_geometry_failure_are_repaired():
    result, model, _ = approved(
        {"CODE": [code_for(SPEC)], "REPAIR": [code_for(SPEC), code_for(SPEC)]}, [CRASHED, failed(59.7), VERIFIED]
    )
    assert [attempt["status"] for attempt in result["attempts"]] == ["ERROR", "FAIL", "VERIFIED"]
    assert "fillet failed: no edges" in model.calls[2][1]
    assert "Missing hole of diameter 6.00 mm" in model.calls[3][1]
    assert result["outcome"] == "VERIFIED"


def test_repair_budget_is_respected_and_the_best_attempt_is_returned():
    code = code_for(SPEC)
    result, model, executor = approved(
        {"CODE": [code], "REPAIR": [code, code, code]},
        [failed(30.0, "a"), failed(2.0, "b"), failed(9.0, "c"), failed(5.0, "d")],
    )
    assert model.count("REPAIR") == 3 and executor.calls == 4
    assert (result["outcome"], result["revision"]) == ("FAIL", None)
    assert [attempt["difference"] for attempt in result["attempts"]] == [30.0, 2.0, 9.0, 5.0]
    assert result["feedback"].endswith("b")


@pytest.mark.parametrize("budget", [0, 1, 2])
def test_smaller_budgets_stop_earlier(budget):
    code = code_for(SPEC)
    outcomes = [failed(10.0 - index, str(index)) for index in range(budget + 1)]
    result, model, _ = approved({"CODE": [code], "REPAIR": [code] * budget}, outcomes, max_repairs=budget)
    assert model.count("REPAIR") == budget and len(result["attempts"]) == budget + 1


def test_no_progress_stops_the_repair_loop():
    code = code_for(SPEC)
    result, model, _ = approved({"CODE": [code], "REPAIR": [code, code]}, [failed(5.0), failed(5.0)])
    assert model.count("REPAIR") == 1 and len(result["attempts"]) == 2


def test_unverified_result_is_not_repaired():
    result, model, _ = approved({"CODE": [code_for(SPEC)]}, [UNVERIFIED])
    assert result["outcome"] == "UNVERIFIED" and model.count("REPAIR") == 0


@pytest.mark.parametrize(
    "payload, message",
    [
        ({"request_id": "abc", "message": "x"}, "request_id must be a lowercase UUID"),
        ({"request_id": "11111111-1111-1111-1111-111111111111\n", "message": "x"}, "lowercase UUID"),
        ({"request_id": "AAAAAAAA-1111-1111-1111-111111111111", "message": "x"}, "lowercase UUID"),
        ({"request_id": "11111111-1111-1111-1111-111111111111"}, "message must be a non-empty string"),
        ({"request_id": "11111111-1111-1111-1111-111111111111", "message": "x" * 4001}, "at most 4000"),
        ({"request_id": "11111111-1111-1111-1111-111111111111", "message": "x", "base_spec": SPEC}, "base_revision"),
        ({"request_id": "11111111-1111-1111-1111-111111111111", "message": "x", "base_revision": -1}, "non-negative"),
        ({"request_id": "11111111-1111-1111-1111-111111111111", "message": "x", "edited_spec": [1]}, "object"),
    ],
)
def test_bad_messages_are_rejected(payload, message):
    service, model, _ = make({})
    response = service.message(payload)
    assert response["error"]["code"] == "bad_request" and message in response["error"]["message"]
    assert model.count() == 0


@pytest.mark.parametrize(
    "extra, message",
    [
        ({"action": "build"}, "action must be one of"),
        ({"action": "edit"}, "an edit needs a spec"),
        ({"action": "answer", "question_id": "q"}, "an answer needs an option or a text"),
        ({"action": "answer", "question_id": "q", "option": 9}, "between 0 and 5"),
        ({"action": "answer", "option": 1}, "question_id must be a non-empty string"),
    ],
)
def test_bad_decisions_are_rejected(extra, message):
    service, _, _ = make({})
    response = service.approve({"request_id": "11111111-1111-1111-1111-111111111111", **extra})
    assert response["error"]["code"] == "bad_request" and message in response["error"]["message"]


def test_deeply_nested_specs_are_rejected():
    nested = {}
    for _ in range(5000):
        nested = {"a": nested}
    service, _, _ = make({})
    response = start(service, new_id(), message="", edited_spec=nested)
    assert response["error"] == {"code": "bad_request", "message": "edited_spec is nested too deeply"}
    deep = 1
    for _ in range(12):
        deep = [deep]
    assert start(service, new_id(), message="x", base_spec={"a": deep[0]}, base_revision=0)["phase"] != "error"
    response = start(service, new_id(), message="x", base_spec={"a": deep}, base_revision=0)
    assert response["error"] == {"code": "bad_request", "message": "base_spec is nested too deeply"}
    response = start(service, new_id(), message="", edited_spec={1: 1, "a": 2})
    assert response["error"] == {"code": "bad_request", "message": "edited_spec must be plain JSON"}


def test_unexpected_failure_is_reported_without_details_and_the_request_continues(capsys):
    service, model, _ = make({"SPEC": [RuntimeError("secret detail"), json.dumps(P1)]})
    request_id = new_id()
    response = start(service, request_id)
    assert response["error"]["code"] == "internal_error"
    assert "secret detail" not in json.dumps(response)
    assert "secret detail" in capsys.readouterr().err
    assert start(service, request_id)["phase"] == "confirm"
    assert model.count("SPEC") == 2


def test_request_locks_are_released():
    service, _, _ = make({"SPEC": [json.dumps(P1)], "CODE": [code_for(SPEC)]}, [VERIFIED])
    request_id = new_id()
    threads = [threading.Thread(target=start, args=(service, request_id)) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    act(service, request_id, "approve")
    service.message({"request_id": "bad"})
    assert service.locks.entries == {}


def test_non_object_payloads_are_rejected():
    service, _, _ = make({})
    assert service.message([1, 2])["error"]["code"] == "bad_request"
    assert service.approve("approve")["error"]["code"] == "bad_request"


def test_apply_effects_rejects_paths_that_do_not_exist():
    question = {"effects": [{"option": 0, "path": "holes.5.diameter", "value": 6.6}]}
    with pytest.raises(IndexError):
        apply_effects(SPEC, question, 0)
    with pytest.raises(ValueError):
        apply_effects(SPEC, question, 1)
    assert SPEC["holes"][0]["diameter"] == 6


def test_parsing_model_output():
    assert extract_json('Here you go:\n```json\n{"spec": null}\n```') == {"spec": None}
    assert extract_json('text {"a": 1} more') == {"a": 1}
    assert extract_json("[1, 2]") is None and extract_json("no json") is None
    assert extract_code("```python\nimport cadquery as cq\n```") == "import cadquery as cq\n"
    assert extract_code("import cadquery as cq") == "import cadquery as cq\n"


def test_state_survives_a_new_service_on_the_same_database(tmp_path):
    database = tmp_path / "state.sqlite"
    first = build_service(ScriptedModel({"SPEC": [json.dumps(P1)]}), database)
    request_id = new_id()
    assert start(first, request_id)["phase"] == "confirm"
    model = ScriptedModel({"CODE": [code_for(SPEC)]})
    second = build_service(model, database)
    result = act(second, request_id, "approve")["result"]
    assert result["outcome"] == "VERIFIED" and base64.b64decode(result["step_base64"]).startswith(b"ISO-10303-21;")
    assert model.count() == 1


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_http_api_through_gradio(tmp_path):
    service = build_service(ScriptedModel({"SPEC": [json.dumps(P1)]}), tmp_path / "state.sqlite")
    app = create_app(service)
    port = free_port()
    app.launch(server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True)
    try:
        request_id = new_id()
        address = f"http://127.0.0.1:{port}"
        [response] = call_endpoint(address, "message", [{"request_id": request_id, "message": "plate"}], timeout=60)
        assert (response["phase"], response["spec_status"]) == ("confirm", "VALID")
        [response] = call_endpoint(address, "approve", [{"request_id": request_id, "action": "cancel"}], timeout=60)
        assert response["result"]["outcome"] == "CANCELLED"
    finally:
        app.close()


def many_groups(count: int) -> dict:
    holes = [
        {
            "diameter": 2 + index * 0.01,
            "depth": "through",
            "placement": {"kind": "explicit", "centers": [[-900 + (index % 19) * 95, -900 + (index // 19) * 95]]},
        }
        for index in range(count)
    ]
    return {**SPEC, "body": {"length": 1900, "width": 1900, "height": 5}, "holes": holes}


def test_a_part_too_large_for_one_program_is_reported_before_approval():
    service, model, _ = make({"SPEC": [json.dumps({"spec": many_groups(190)})]})
    response = start(service, new_id())
    result = response["result"]
    assert (response["phase"], result["outcome"]) == ("done", "UNSUPPORTED")
    [issue] = result["issues"]
    assert "too many separate features" in issue and "16384" in issue
    assert model.count() == 1
    smaller, _, _ = make({"SPEC": [json.dumps({"spec": many_groups(100)})]})
    assert start(smaller, new_id())["spec_status"] == "VALID"


def test_fastener_question_takes_its_options_from_iso_273():
    question = {"id": "m6_fit", "text": "Which fit?", "fastener": {"size": "M6", "paths": ["holes.0.diameter"]}}
    service, model, _ = make({"SPEC": [json.dumps({"spec": SPEC, "questions": [question]})]})
    request_id = new_id()
    response = start(service, request_id)
    assert response["spec_status"] == "NEEDS_ANSWER"
    assert response["questions"][0]["options"] == [
        "Fine clearance, 6.4 mm (ISO 273)",
        "Medium clearance, 6.6 mm (ISO 273)",
        "Coarse clearance, 7.0 mm (ISO 273)",
    ]
    answered = act(service, request_id, "answer", question_id="m6_fit", option=2)
    assert (answered["spec_status"], answered["spec"]["holes"][0]["diameter"]) == ("VALID", 7.0)
    assert model.count() == 1


def test_quota_errors_tell_the_client_how_long_to_wait():
    service, _, _ = make({"SPEC": [ModelError("quota_exceeded", "Gemini rate limit reached.", 33)]})
    response = start(service, new_id())
    assert response["error"] == {"code": "quota_exceeded", "message": "Gemini rate limit reached.", "retry_after": 33}


def test_the_server_side_never_loads_cadquery():
    script = (
        "import json, sys\n"
        "from text2part.server import create_app\n"
        "from text2part.agent.graph import size_checked\n"
        "from text2part.agent import prompts\n"
        "from text2part.core.spec import check_proposal\n"
        f"size_checked(check_proposal({{'spec': {json.dumps(SPEC)}}}))\n"
        "assert 'cadquery' not in sys.modules and 'OCP' not in sys.modules\n"
    )
    completed = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
    assert completed.returncode == 0, completed.stderr


def test_prompt_examples_are_valid_and_not_golden_parts():
    assert check_proposal(prompts.SPEC_EXAMPLE).status == "VALID"
    assert check_proposal({"spec": prompts.CODE_EXAMPLE}).status == "VALID"
    examples = (check_proposal(prompts.SPEC_EXAMPLE).spec, check_proposal({"spec": prompts.CODE_EXAMPLE}).spec)
    for path in sorted(GOLDEN.glob("P*.json")):
        golden = check_proposal(json.loads(path.read_text(encoding="utf-8"))["proposal"]).spec
        assert golden not in examples
    assert "M6 6.4/6.6/7.0" in prompts.SPEC_RULES
    assert "M6 5, M8 6.8" in prompts.SPEC_RULES and '"thread"' in prompts.SPEC_RULES
    assert "the pitch in that direction is 0" in prompts.SPEC_RULES
    assert '"manufacturing_tolerance": "f", "m", "c" or "v"' in prompts.SPEC_RULES
    assert "ISO 2768-m, ISO 2768-c or ISO 2768-v" in prompts.SPEC_RULES and "never report" in prompts.SPEC_RULES
    assert "keep the existing value unless the user explicitly changes it" in prompts.edit_prompt({}, "", "thicker")
    assert re.fullmatch(r"[0-9a-f]{12}", prompts.PROMPT_VERSION)
    assert rcq_source(examples[1]) in prompts.CODE_RULES


def test_the_prompt_version_changes_with_the_tables_inside_the_prompt():
    script = (
        "import text2part.core.spec as spec\n"
        "spec.TAP_DRILL['M8'] = 6.9\n"
        "from text2part.agent import prompts\n"
        "print(prompts.PROMPT_VERSION, 'M8 6.9' in prompts.SPEC_RULES)\n"
    )
    completed = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
    version, changed = completed.stdout.split()
    assert completed.returncode == 0 and changed == "True" and version != prompts.PROMPT_VERSION
