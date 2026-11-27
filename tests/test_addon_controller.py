import base64
import itertools
from pathlib import Path

import pytest
from t2p import client
from t2p.controller import SERVERS, Controller, parse_spec
from t2p.session import Session

SPEC = {"schema_version": "1.0", "units": "mm", "family": "plate", "body": {"length": 60, "width": 40, "height": 5}}
STEP = b"ISO-10303-21;\nHEADER;"
QUESTION = {"id": "m6_fit", "text": "Which fit?", "options": ["Fine", "Medium", "Coarse"]}


class Screen:
    def __init__(self, path=None):
        self.views, self.states, self.programs, self.path = [], [], [], path

    def present(self, view):
        self.views.append(view)

    def busy(self, state):
        self.states.append(state)

    def code(self, program):
        self.programs.append(program)

    def ask_path(self, name):
        self.asked = name
        return self.path

    def last(self):
        return self.views[-1]


class Document:
    def __init__(self, current=None, problem=None, added=True):
        self.found, self.problem, self.added, self.inserted = current, problem, added, []

    def folder(self):
        return Path("C:/parts")

    def current(self):
        return self.found

    def insert(self, part):
        self.inserted.append(part)
        if self.added and not part["draft"]:
            self.found = {"spec": part["spec"], "revision": part["revision"], "program": part["program"]}
        return self.added, self.problem


class Settings:
    def __init__(self, name="space"):
        self.name = name

    def server(self):
        return self.name

    def set_server(self, name):
        self.name = name


class Server:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, address, endpoint, payload):
        self.calls.append((address, endpoint, payload))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer(payload)


class Later:
    def __init__(self):
        self.jobs = []

    def __call__(self, work, done):
        self.jobs.append((work, done))

    def run(self, index=0):
        work, done = self.jobs.pop(index)
        done(work())


def now(work, done):
    done(work())


def confirm(spec=SPEC, **extra):
    return lambda payload: {
        "request_id": payload["request_id"],
        "phase": "confirm",
        "spec_status": "VALID",
        "spec": spec,
        **extra,
    }


def verified(revision):
    def answer(payload):
        result = {
            "outcome": "VERIFIED",
            "spec": SPEC,
            "revision": revision,
            "program": "import cadquery as cq\n",
            "step_base64": base64.b64encode(STEP).decode(),
        }
        return {"request_id": payload["request_id"], "phase": "done", "result": result}

    return answer


def failure(code):
    return lambda payload: {
        "request_id": payload["request_id"],
        "phase": "error",
        "error": {"code": code, "message": "x"},
    }


def make(*answers, document=None, runner=now, settings=None, screen=None):
    counter = itertools.count(1)
    session = Session(session_id="s1", new_id=lambda: f"00000000-0000-4000-8000-{next(counter):012d}")
    server = Server(*answers)
    screen = screen or Screen()
    document = document or Document()
    controller = Controller(session, screen, document, runner, settings or Settings(), call=server)
    return controller, server, screen, document


def test_a_part_goes_from_message_to_the_document():
    controller, server, screen, document = make(confirm(), verified(1))
    controller.send("a plate")
    assert screen.last().kind == "confirm" and screen.states == [True, False]
    controller.approve()
    assert screen.last().lines == ["The part is verified and added as revision 1."]
    assert [part["revision"] for part in document.inserted] == [1] and controller.drawn["step"] == STEP
    assert [call[:2] for call in server.calls] == [(SERVERS["space"], "message"), (SERVERS["space"], "approve")]


def test_the_chosen_server_is_used_and_remembered():
    settings = Settings()
    controller, server, screen, _ = make(confirm(), settings=settings)
    controller.choose_server("local")
    assert settings.name == "local" and screen.last().lines == ["Server: this computer (127.0.0.1:7860)."]
    controller.send("a plate")
    assert server.calls[0][0] == client.LOCAL_URL
    controller.choose_server("elsewhere")
    assert settings.name == "local" and screen.last().lines == ["Unknown server choice."]


def test_an_unknown_saved_server_falls_back_to_the_space():
    controller, server, _, _ = make(confirm(), settings=Settings("ftp"))
    controller.send("a plate")
    assert server.calls[0][0] == client.SPACE_URL


def test_buttons_pressed_while_waiting_explain_instead_of_sending():
    runner = Later()
    controller, server, screen, _ = make(confirm(), runner=runner)
    controller.send("a plate")
    for press in (lambda: controller.send("again"), controller.approve, controller.cancel, controller.again):
        press()
        assert screen.last().lines == ["Still working on the previous request. Please wait for it to finish."]
    controller.edit('{"a": 1}')
    assert screen.last().lines == ["Still working on the previous request. Please wait for it to finish."]
    runner.run()
    assert screen.last().kind == "confirm" and len(server.calls) == 1


def test_a_late_answer_does_not_end_the_wait_for_the_new_request():
    runner = Later()
    controller, server, screen, _ = make(failure("unknown_request"), confirm(), runner=runner)
    controller.send("a plate")
    runner.run()
    assert screen.last().actions == ("resend",)
    controller.again()
    stale = server.calls[0][2]["request_id"]
    controller.finish({"request_id": stale, "phase": "confirm", "spec": SPEC}, stale)
    assert controller.session.busy() and screen.states == [True, False, True]
    runner.run()
    assert screen.last().kind == "confirm" and screen.states[-1] is False


def test_retry_sends_the_same_request():
    controller, server, screen, _ = make(failure("model_timeout"), confirm())
    controller.send("a plate")
    assert screen.last().actions == ("retry",)
    controller.again()
    assert server.calls[0][2] == server.calls[1][2] and screen.last().kind == "confirm"


def test_an_unexpected_failure_in_the_call_still_ends_the_wait():
    controller, _, screen, _ = make(RuntimeError("boom"))
    controller.send("a plate")
    assert screen.last().kind == "error" and screen.states == [True, False]
    assert screen.last().lines == ["text2part failed while talking to the server (RuntimeError)."]
    assert not controller.session.busy()


def test_a_client_error_is_shown_with_its_next_step():
    controller, _, screen, _ = make(client.ClientError("server_down", "Nothing is listening at the server address."))
    controller.send("a plate")
    assert screen.last().lines == ["Nothing is listening at the server address."] and screen.last().actions == (
        "retry",
    )


@pytest.mark.parametrize(
    "text, expected",
    [
        ("", "The specification is empty. Describe a part first."),
        ('{"a": 1', "The edited specification is not valid JSON (line 1, column 8)."),
        ('{"a": NaN}', "The edited specification has values that are not allowed, such as NaN or Infinity."),
        ("[1, 2]", "The edited specification must be a JSON object."),
        (None, "The specification is empty. Describe a part first."),
    ],
)
def test_broken_edits_are_explained_and_not_sent(text, expected):
    controller, server, screen, _ = make(confirm())
    controller.send("a plate")
    controller.edit(text)
    assert screen.last().lines == [expected] and len(server.calls) == 1


def test_an_edited_spec_is_sent():
    controller, server, _, _ = make(confirm(), confirm())
    controller.send("a plate")
    controller.edit('{\n  "family": "plate"\n}')
    assert server.calls[1][1:] == (
        "approve",
        {"request_id": server.calls[0][2]["request_id"], "action": "edit", "spec": {"family": "plate"}},
    )
    assert parse_spec('{"family": "plate"}') == {"family": "plate"}


def test_questions_are_answered_with_an_option_or_text():
    free = {"id": "depth", "text": "How deep?"}
    controller, server, screen, _ = make(confirm(questions=[QUESTION]), confirm(questions=[free]), confirm())
    controller.answer(option=1)
    assert screen.last().lines == ["There is no open question to answer."]
    controller.send("a plate with M6 holes")
    for option in (None, 3, -1, True):
        controller.answer(option=option)
        assert screen.last().lines == ["Pick one of the offered answers first."]
    controller.answer(option=2)
    assert server.calls[1][2] == {
        "request_id": server.calls[0][2]["request_id"],
        "action": "answer",
        "question_id": "m6_fit",
        "option": 2,
    }
    controller.answer(text="  ")
    assert screen.last().lines == ["Write an answer first."]
    controller.answer(text="10 mm")
    assert server.calls[2][2]["text"] == "10 mm" and server.calls[2][2]["question_id"] == "depth"


def test_a_part_freecad_cannot_add_is_reported():
    problem = "FreeCAD could not add the part (OCCError)."
    controller, _, screen, _ = make(confirm(), verified(1), document=Document(problem=problem, added=False))
    controller.send("a plate")
    controller.approve()
    assert screen.last().lines[-1] == problem and controller.drawn is None


def test_a_part_added_with_a_cosmetic_problem_can_still_be_saved():
    note = "The part was added, but the view could not be fitted (RuntimeError)."
    controller, _, screen, _ = make(confirm(), verified(1), document=Document(problem=note))
    controller.send("a plate")
    controller.approve()
    assert screen.last().lines[-1] == note and controller.drawn["revision"] == 1


def test_the_part_in_the_document_is_the_base_for_edits():
    document = Document(current={"spec": SPEC, "revision": 3, "program": "p"})
    controller, server, screen, _ = make(confirm(), confirm(), document=document)
    controller.start_up()
    assert screen.last().lines[2].startswith("Continuing from revision 3 in this document.")
    controller.send("thicker")
    assert server.calls[0][2]["base_revision"] == 3 and server.calls[0][2]["base_spec"] == SPEC
    document.found = None
    controller.send("thicker again")
    assert "base_spec" not in server.calls[1][2]


def test_start_up_without_a_part_just_greets():
    controller, _, screen, _ = make()
    controller.start_up()
    assert screen.last().lines[0].startswith("Describe a part in English") and len(screen.last().lines) == 2


def test_the_document_is_not_read_while_a_request_is_running():
    runner = Later()
    document = Document()
    controller, _, _, _ = make(confirm(), document=document, runner=runner)
    controller.send("a plate")
    document.found = {"spec": SPEC, "revision": 2}
    controller.sync()
    assert controller.session.part is None


def test_code_and_step_can_be_shown_and_saved(tmp_path):
    screen = Screen()
    controller, _, _, _ = make(confirm(), verified(1), screen=screen)
    controller.show_code()
    controller.save_step()
    assert [view.lines for view in screen.views] == [
        ["There is no program to show yet. Build a part first."],
        ["There is no part from this session to save yet."],
    ]
    controller.send("a plate")
    controller.approve()
    controller.show_code()
    assert screen.programs == ["import cadquery as cq\n"]
    controller.save_step()
    assert screen.asked == str(Path("C:/parts") / "text2part_r1.step") and screen.views[-1].kind == "done"
    screen.path = str(tmp_path / "part.step")
    controller.save_step()
    assert (tmp_path / "part.step").read_bytes() == STEP and screen.last().lines == ["Saved part.step."]
    screen.path = str(tmp_path)
    controller.save_step()
    assert screen.last().lines[0].startswith("The STEP file could not be saved:")


@pytest.mark.parametrize("error", [SystemExit(3), KeyboardInterrupt(), RecursionError("deep")])
def test_even_a_hard_failure_in_the_call_ends_the_wait(error):
    controller, _, screen, _ = make(error)
    controller.send("a plate")
    assert screen.last().kind == "error" and screen.states == [True, False] and not controller.session.busy()


def test_a_finished_part_is_revised_from_its_json_without_the_model():
    controller, server, screen, _ = make(confirm(), verified(1), confirm())
    controller.send("a plate")
    controller.approve()
    controller.edit('{"family": "plate", "body": {"length": 70}}')
    address, endpoint, payload = server.calls[2]
    assert endpoint == "message" and payload["edited_spec"] == {"family": "plate", "body": {"length": 70}}
    assert payload["message"] == "" and payload["base_spec"] == SPEC and payload["base_revision"] == 1
    assert screen.last().kind == "confirm"


def test_json_without_a_part_or_with_new_part_starts_a_new_part():
    controller, server, _, _ = make(confirm(), confirm(), verified(1), confirm())
    controller.edit('{"family": "plate"}')
    assert server.calls[0][1] == "message" and "base_spec" not in server.calls[0][2]
    controller.edit('{"family": "plate", "body": {}}')
    assert server.calls[1][1] == "approve" and server.calls[1][2]["action"] == "edit"
    controller.approve()
    controller.edit('{"family": "block"}', new_part=True)
    assert server.calls[3][1] == "message" and "base_spec" not in server.calls[3][2]


def test_the_document_part_is_the_base_for_json_edits_too():
    document = Document(current={"spec": SPEC, "revision": 4, "program": None})
    controller, server, _, _ = make(confirm(), document=document)
    controller.edit('{"family": "plate"}')
    assert server.calls[0][2]["base_revision"] == 4
