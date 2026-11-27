import json
import socket
from pathlib import Path

import pytest
from t2p import client
from t2p.session import Session

from text2part.agent.models import ScriptedModel
from text2part.core.source import rcq_source
from text2part.core.spec import check_proposal
from text2part.core.verify import Check, Report
from text2part.rcq.executor import Execution
from text2part.rcq.ir import RcqError
from text2part.server import build_service, create_app

GOLDEN = Path(__file__).parent / "golden" / "specs"
SPEC = json.loads((GOLDEN / "P1.json").read_text(encoding="utf-8"))["proposal"]["spec"]
THICK = {**SPEC, "body": {**SPEC["body"], "height": 8}}
WIDE_HOLES = {**THICK, "holes": [{**THICK["holes"][0], "diameter": 8}]}
STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;"


def program(spec: dict) -> str:
    return "```python\n" + rcq_source(check_proposal({"spec": spec}).spec) + "```"


def canonical(spec: dict) -> dict:
    return check_proposal({"spec": spec}).spec.model_dump(mode="json")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def server(tmp_path):
    started = []

    def start(model: ScriptedModel, executor: object = None) -> str:
        app = create_app(build_service(model, tmp_path / f"state{len(started)}.sqlite", executor))
        port = free_port()
        app.launch(server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True)
        started.append(app)
        return f"http://127.0.0.1:{port}"

    yield start
    for app in started:
        app.close()


def drive(state: Session, address: str, step: tuple) -> object:
    if not isinstance(step, tuple):
        return step
    endpoint, payload = step
    sent = payload["request_id"]
    try:
        return state.accept(client.call(address, endpoint, payload, token="never-sent-token"), sent=sent)
    except client.ClientError as error:
        return state.failed(error, sent=sent)


def test_new_part_edit_failed_edit_and_cancel_through_a_real_server(server):
    model = ScriptedModel(
        {
            "SPEC": [json.dumps({"spec": SPEC}), json.dumps({"spec": SPEC})],
            "EDIT": [json.dumps({"spec": THICK}), json.dumps({"spec": WIDE_HOLES})],
            "CODE": [program(SPEC), program(THICK), program(THICK)],
            "REPAIR": [program(THICK)],
        }
    )
    address = server(model)
    state = Session(session_id="flow")

    view = drive(state, address, state.ask("a 60 x 40 x 5 plate with four 6 mm holes"))
    assert (view.kind, view.spec_status, view.spec) == ("confirm", "VALID", canonical(SPEC))
    view = drive(state, address, state.decide("approve"))
    assert view.lines == ["The part is verified and added as revision 1."]
    assert view.part["step"].startswith(b"ISO-10303-21") and view.part["label"] == "text2part r1"
    assert view.part["spec"] == canonical(SPEC) and view.part["program"].startswith("import cadquery")

    view = drive(state, address, state.ask("make it 8 mm thick"))
    assert view.spec == canonical(THICK)
    view = drive(state, address, state.decide("approve"))
    assert view.lines == ["The part is verified and added as revision 2."] and state.part["revision"] == 2

    view = drive(state, address, state.ask("make the holes 8 mm"))
    view = drive(state, address, state.decide("approve"))
    assert view.lines[0] == "The part does not match the specification, so it is shown as a failed draft."
    assert view.lines[1].startswith("Main difference: ") and "8.00" in view.lines[1]
    assert "does not match" not in view.lines[1] and view.lines[2] == "It took 2 attempts."
    assert view.part["draft"] and view.part["label"] == "text2part failed draft"
    assert state.part["revision"] == 2 and state.part["spec"] == canonical(THICK)

    view = drive(state, address, state.ask("something else", new_part=True))
    view = drive(state, address, state.decide("cancel"))
    assert view.lines == ["Cancelled. The current part is unchanged."] and state.part["revision"] == 2
    assert (model.count("SPEC"), model.count("EDIT"), model.count("CODE"), model.count("REPAIR")) == (2, 2, 3, 1)


def test_a_restarted_server_asks_for_a_new_request(server):
    first = server(ScriptedModel({"SPEC": [json.dumps({"spec": SPEC})]}))
    state = Session(session_id="restart")
    drive(state, first, state.ask("a plate"))
    second = server(ScriptedModel({"SPEC": [json.dumps({"spec": SPEC})]}))
    view = drive(state, second, state.decide("approve"))
    assert (view.kind, view.actions) == ("error", ("resend",))
    view = drive(state, second, state.resend())
    assert (view.kind, view.spec_status) == ("confirm", "VALID")


def report(status: str, code: str, *checks: Check) -> dict:
    return Report(status, code, checks).as_dict()


class Outcomes:
    def __init__(self, *executions: Execution):
        self.executions = list(executions)

    def __call__(self, compiled: object, spec: object) -> Execution:
        return self.executions.pop(0)


UNRELIABLE = Check(
    "symmetric_difference", "UNVERIFIED", "boolean_unreliable", "The geometric comparison is not reliable: BOP warning."
)
MISSING = "Missing hole of diameter 6.00 mm at (24.00, 14.00)."


@pytest.mark.parametrize(
    "execution, expected",
    [
        (
            Execution(
                ok=True,
                report=report("UNVERIFIED", "boolean_unreliable", Check("validity", "PASS"), UNRELIABLE),
                step=STEP,
            ),
            [
                "The part could not be verified, so it is shown as an unverified draft.",
                "Reason: the geometry comparison could not be completed reliably.",
                "It stopped while comparing the part with the reference shape.",
                "Details: The geometric comparison is not reliable: BOP warning.",
            ],
        ),
        (
            Execution(
                ok=True,
                report=report(
                    "UNVERIFIED",
                    "internal_inconsistency",
                    Check("validity", "PASS"),
                    Check("symmetric_difference", "PASS"),
                    Check("holes", "FAIL", "hole_missing", MISSING, (MISSING,)),
                ),
                step=STEP,
            ),
            [
                "The part could not be verified, so it is shown as an unverified draft.",
                "Reason: the overall shape matches, but a feature check disagrees, so the result is not trusted.",
                "It stopped while checking the holes.",
                f"Details: {MISSING}",
            ],
        ),
        (
            Execution(ok=True, report=None, step=STEP),
            [
                "The part could not be verified, so it is shown as an unverified draft.",
                "Reason: the checker returned no report.",
                "It stopped while reading the checker's report.",
            ],
        ),
    ],
)
def test_unverified_results_of_the_real_graph_say_why_and_where(server, execution, expected):
    model = ScriptedModel({"SPEC": [json.dumps({"spec": SPEC})], "CODE": [program(SPEC)]})
    address = server(model, Outcomes(execution))
    state = Session()
    drive(state, address, state.ask("a plate"))
    view = drive(state, address, state.decide("approve"))
    assert view.lines == expected
    assert view.part["draft"] and view.part["status"] == "UNVERIFIED" and view.part["step"] == STEP


@pytest.mark.parametrize(
    "code, expected",
    [
        (
            "worker_crash",
            ["The part could not be finished because of a problem on our side.", "Reason: the build process crashed."],
        ),
        (
            "export_failed",
            [
                "The part could not be finished because of a problem on our side.",
                "Reason: the part was built but could not be saved as STEP.",
            ],
        ),
        (
            "resource_limit",
            ["The part could not be finished within the memory and time limits of the build. Try a simpler part."],
        ),
        (
            "geometry_error",
            ["The model could not write a working program for this part. Try describing it differently."],
        ),
    ],
)
def test_failures_of_the_real_graph_give_a_simple_reason(server, code, expected):
    error = RcqError("execute", code, "It went wrong.", 3, 1)
    model = ScriptedModel({"SPEC": [json.dumps({"spec": SPEC})], "CODE": [program(SPEC)], "REPAIR": [program(SPEC)]})
    address = server(model, Outcomes(Execution(ok=False, error=error), Execution(ok=False, error=error)))
    state = Session()
    drive(state, address, state.ask("a plate"))
    view = drive(state, address, state.decide("approve"))
    assert view.lines == [*expected, "It took 2 attempts."] and view.part is None


def test_a_program_the_compiler_rejects_is_the_models_failure(server):
    model = ScriptedModel({"SPEC": [json.dumps({"spec": SPEC})], "CODE": ["import os\n"], "REPAIR": ["import os\n"]})
    address = server(model, Outcomes())
    state = Session()
    drive(state, address, state.ask("a plate"))
    view = drive(state, address, state.decide("approve"))
    assert view.lines == [
        "The model could not write a working program for this part. Try describing it differently.",
        "It took 2 attempts.",
    ]


def test_a_finished_part_is_revised_from_json_through_a_real_server(server):
    nine = {**SPEC, "body": {**SPEC["body"], "height": 9}}
    model = ScriptedModel({"SPEC": [json.dumps({"spec": SPEC})], "CODE": [program(SPEC), program(nine)]})
    address = server(model)
    state = Session(session_id="revise")
    drive(state, address, state.ask("a plate"))
    drive(state, address, state.decide("approve"))
    assert state.part["revision"] == 1
    view = drive(state, address, state.revise(state.part["spec"] | {"body": {**SPEC["body"], "height": 9}}))
    assert (view.kind, view.spec_status, view.spec) == ("confirm", "VALID", canonical(nine))
    view = drive(state, address, state.decide("approve"))
    assert view.lines == ["The part is verified and added as revision 2."] and state.part["spec"] == canonical(nine)
    assert (model.count("SPEC"), model.count("EDIT"), model.count("CODE")) == (1, 0, 2)
