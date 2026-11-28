import base64
import itertools

import pytest
from t2p.client import ClientError
from t2p.session import Session, decode_step

SPEC = {"schema_version": "1.0", "units": "mm", "family": "plate", "body": {"length": 60, "width": 40, "height": 5}}
STEP = b"ISO-10303-21;\nHEADER;"
STEP64 = base64.b64encode(STEP).decode()


def ids():
    counter = itertools.count(1)
    return lambda: f"00000000-0000-4000-8000-{next(counter):012d}"


def session() -> Session:
    return Session(session_id="s1", new_id=ids())


def confirm(request_id: str, status: str = "VALID", **extra) -> dict:
    return {"request_id": request_id, "phase": "confirm", "spec_status": status, "spec": SPEC, **extra}


def done(request_id: str, outcome: str, **result) -> dict:
    return {"request_id": request_id, "phase": "done", "result": {"outcome": outcome, "spec": SPEC, **result}}


def verified(request_id: str, revision: int, **result) -> dict:
    return done(
        request_id, "VERIFIED", revision=revision, step_base64=STEP64, program="import cadquery as cq\n", **result
    )


def through(state: Session, revision: int = 1) -> None:
    _, payload = state.ask("a plate")
    state.accept(confirm(payload["request_id"]))
    _, decision = state.decide("approve")
    state.accept(verified(decision["request_id"], revision))


def test_a_new_part_flows_from_message_to_a_verified_revision():
    state = session()
    endpoint, payload = state.ask("  a 60 x 40 x 5 plate  ")
    assert endpoint == "message"
    assert payload == {
        "request_id": "00000000-0000-4000-8000-000000000001",
        "session_id": "s1",
        "message": "a 60 x 40 x 5 plate",
    }
    view = state.accept(confirm(payload["request_id"]))
    assert (view.kind, view.spec_status, view.actions) == ("confirm", "VALID", ("approve", "edit", "cancel"))
    endpoint, decision = state.decide("approve")
    assert (endpoint, decision) == ("approve", {"request_id": payload["request_id"], "action": "approve"})
    view = state.accept(verified(payload["request_id"], 1))
    assert view.kind == "done" and view.lines == ["The part is verified and added as revision 1."]
    assert view.part["step"] == STEP and view.part["label"] == "text2part r1" and not view.part["draft"]
    assert state.part["revision"] == 1 and not state.busy()


def test_a_follow_up_message_is_an_edit_of_the_current_part():
    state = session()
    through(state)
    _, payload = state.ask("make the plate 8 mm thick")
    assert payload["base_spec"] == SPEC and payload["base_revision"] == 1
    payload["base_spec"]["body"]["height"] = 99
    assert state.part["spec"]["body"]["height"] == 5
    state.accept(confirm(payload["request_id"]))
    state.decide("approve")
    view = state.accept(verified(payload["request_id"], 2))
    assert state.part["revision"] == 2 and view.part["label"] == "text2part r2"


def test_new_part_ignores_the_current_part():
    state = session()
    through(state)
    _, payload = state.ask("a block", new_part=True)
    assert "base_spec" not in payload and "base_revision" not in payload


def test_a_verified_answer_built_on_an_older_revision_is_only_a_draft():
    state = session()
    through(state)
    _, payload = state.ask("make it thicker")
    state.accept(confirm(payload["request_id"]))
    state.adopt(SPEC, 2)
    state.decide("approve")
    view = state.accept(verified(payload["request_id"], 2))
    assert view.lines[0] == "The part is verified, but the current part changed while it was being built."
    assert view.part["draft"] and view.part["label"] == "text2part draft from r1" and view.part["revision"] is None
    assert state.part["revision"] == 2


def test_a_new_part_replaces_the_current_part():
    state = session()
    through(state, 1)
    _, payload = state.ask("a block", new_part=True)
    state.accept(confirm(payload["request_id"]))
    state.decide("approve")
    view = state.accept(verified(payload["request_id"], 1))
    assert view.lines == ["The part is verified and added as revision 1."] and not view.part["draft"]
    assert state.part["revision"] == 1


@pytest.mark.parametrize("revision", [True, -5, 0, 10**30, 3, 1, "2", None])
def test_an_unexpected_revision_number_is_only_a_draft(revision):
    state = session()
    through(state, 1)
    _, payload = state.ask("thicker")
    state.accept(confirm(payload["request_id"]))
    state.decide("approve")
    view = state.accept(verified(payload["request_id"], revision))
    assert view.lines[0] == "The part is verified, but the server sent an unexpected revision number."
    assert view.part["draft"] and state.part["revision"] == 1


UNVERIFIED_HEAD = "The part could not be verified, so it is shown as an unverified draft."
FAILED_HEAD = "The part does not match the specification, so it is shown as a failed draft."
LONG = "x" * 500


@pytest.mark.parametrize(
    "outcome, result, expected",
    [
        (
            "UNVERIFIED",
            {"code": "odd", "report": {"checks": "broken"}},
            [UNVERIFIED_HEAD, "Reason: the check ended with 'odd'.", "It stopped while reading the checker's report."],
        ),
        (
            "UNVERIFIED",
            {"code": ["x"], "report": {"checks": [7, None]}},
            [UNVERIFIED_HEAD, "Reason: the check ended with ['x'].", "It stopped while reading the checker's report."],
        ),
        (
            "UNVERIFIED",
            {
                "code": "empty_shape",
                "report": {"checks": [{"name": "brand_new", "status": "UNVERIFIED", "message": LONG}]},
            },
            [
                UNVERIFIED_HEAD,
                "Reason: the program produced an empty shape.",
                "It stopped while checking the part.",
                f"Details: {'x' * 237}...",
            ],
        ),
        ("FAIL", {"code": "body_size", "report": {"checks": [{"name": "body", "status": "PASS"}]}}, [FAILED_HEAD]),
        (
            "FAIL",
            {
                "report": {
                    "checks": [
                        {"name": "symmetric_difference", "status": "FAIL", "problems": ["Off by 2 mm3."]},
                        {"name": "holes", "status": "FAIL", "problems": [], "message": "Hole missing.\nmore"},
                    ]
                }
            },
            [FAILED_HEAD, "Main difference: Hole missing."],
        ),
        (
            "FAIL",
            {"code": "unknown_method", "report": None, "attempts": [{}, {}, {}]},
            [
                "The model could not write a working program for this part. Try describing it differently.",
                "It took 3 attempts.",
            ],
        ),
    ],
)
def test_odd_reports_still_give_readable_lines(outcome, result, expected):
    state = session()
    _, payload = state.ask("a plate")
    state.accept(confirm(payload["request_id"]))
    state.decide("approve")
    view = state.accept(done(payload["request_id"], outcome, step_base64=STEP64, **result))
    assert view.lines == expected
    assert view.part["draft"] and view.part["status"] == outcome and state.part is None


def test_a_failure_without_a_step_file_draws_nothing():
    state = session()
    _, payload = state.ask("a plate")
    view = state.accept(done(payload["request_id"], "FAIL", code="worker_crash"))
    assert view.part is None and view.lines[0] == "The part could not be finished because of a problem on our side."


@pytest.mark.parametrize(
    "outcome, issues, first",
    [
        (
            "UNSUPPORTED",
            ["thread at holes.0: threaded holes"],
            "This part needs features text2part does not support yet:",
        ),
        ("CANCELLED", [], "Cancelled. The current part is unchanged."),
        (
            "INVALID_BASE",
            ["R6 at body: too thin"],
            "The current part's specification is not valid any more, so it cannot be edited:",
        ),
        ("SOMETHING", [], "The server finished with an outcome text2part does not know: SOMETHING."),
    ],
)
def test_other_outcomes_are_explained(outcome, issues, first):
    state = session()
    _, payload = state.ask("a plate")
    view = state.accept(done(payload["request_id"], outcome, issues=issues))
    assert view.lines[0] == first and view.part is None
    assert all(f"- {issue}" in view.lines for issue in issues)


def test_questions_and_problems_are_shown_on_the_card():
    state = session()
    _, payload = state.ask("a plate with M6 holes")
    question = {"id": "m6_fit", "text": "Which fit?", "options": ["Fine", "Medium", "Coarse"]}
    issues = [{"code": "R6", "message": "The hole is too close to the edge."}]
    view = state.accept(confirm(payload["request_id"], "NEEDS_ANSWER", questions=[question], issues=issues))
    assert view.lines == [
        "Answer the open question before the part can be built.",
        "- The hole is too close to the edge.",
    ]
    assert view.actions == ("approve", "edit", "cancel", "answer") and view.questions == [question]
    _, answer = state.decide("answer", question_id="m6_fit", option=1)
    assert answer == {"request_id": payload["request_id"], "action": "answer", "question_id": "m6_fit", "option": 1}
    view = state.accept(confirm(payload["request_id"], notice="That question is not open any more."))
    assert view.lines[0] == "That question is not open any more."
    _, answer = state.decide("answer", question_id="m6_fit", text="  medium fit ")
    assert answer["text"] == "medium fit" and "option" not in answer


def test_an_edited_spec_is_sent_with_the_same_request():
    state = session()
    _, payload = state.ask("a plate")
    state.accept(confirm(payload["request_id"]))
    assert state.decide("edit", spec="not a dict").lines == ["The edited specification is not valid JSON."]
    _, edit = state.decide("edit", spec={**SPEC, "corner_radius": 2})
    assert edit == {"request_id": payload["request_id"], "action": "edit", "spec": {**SPEC, "corner_radius": 2}}


def test_buttons_never_need_to_be_disabled():
    state = session()
    assert state.ask("   ").lines == ["Describe the part first."]
    assert state.ask("x" * 4001).lines[0].startswith("The message is too long")
    assert state.decide("approve").lines == ["There is no specification waiting for a decision. Describe a part first."]
    assert state.retry().lines == ["There is nothing to send again."]
    assert state.resend().lines == ["There is nothing to send again."]
    state.ask("a plate")
    busy = "Still working on the previous request. Please wait for it to finish."
    assert [state.ask("again").lines, state.decide("cancel").lines, state.retry().lines, state.resend().lines] == [
        [busy]
    ] * 4
    with pytest.raises(ValueError):
        state.decide("build")


def test_late_or_foreign_answers_are_not_applied():
    state = session()
    assert state.accept(confirm("x")).kind == "ignored"
    _, payload = state.ask("a plate")
    view = state.accept(verified("99999999-0000-4000-8000-000000000000", 1))
    assert view.kind == "error" and view.actions == ("retry",) and state.part is None
    assert state.accept("garbage").kind == "ignored"


@pytest.mark.parametrize(
    "failure, line, actions",
    [
        (
            {"code": "unknown_request", "message": "x"},
            "The server no longer remembers this request (it may have restarted). Send it again.",
            ("resend",),
        ),
        (
            {"code": "quota_exceeded", "message": "x", "retry_after": 33},
            "The model quota is used up. Try again in 33 seconds.",
            ("retry",),
        ),
        ({"code": "quota_exceeded", "message": "x"}, "The model quota is used up. Try again later.", ("retry",)),
        (
            {"code": "model_timeout", "message": "x"},
            "The model did not answer in time. Send the request again.",
            ("retry",),
        ),
        (
            {"code": "internal_error", "message": "x"},
            "The server failed while handling the request. Send it again.",
            ("retry",),
        ),
        (
            {"code": "bad_request", "message": "message must be a string."},
            "The server refused the request: message must be a string. This is a bug in text2part.",
            (),
        ),
        ({"code": "model_auth", "message": "x"}, "The server's model key was rejected. The server needs fixing.", ()),
        ({"code": "brand_new", "message": "Something odd."}, "The server reported a problem: Something odd.", ()),
    ],
)
def test_server_errors_are_explained_with_a_next_step(failure, line, actions):
    state = session()
    _, payload = state.ask("a plate")
    view = state.accept({"request_id": payload["request_id"], "phase": "error", "error": failure})
    assert (view.kind, view.lines, view.actions) == ("error", [line], actions)


def test_retry_sends_the_same_request_and_resend_starts_a_new_one():
    state = session()
    _, payload = state.ask("a plate")
    state.accept({"request_id": payload["request_id"], "phase": "error", "error": {"code": "model_timeout"}})
    assert state.retry() == ("message", payload)
    state.accept({"request_id": payload["request_id"], "phase": "error", "error": {"code": "unknown_request"}})
    endpoint, again = state.resend()
    assert endpoint == "message" and again["request_id"] != payload["request_id"]
    assert {key: value for key, value in again.items() if key != "request_id"} == {
        key: value for key, value in payload.items() if key != "request_id"
    }


def test_an_approve_that_timed_out_can_be_retried_and_still_applies():
    state = session()
    _, payload = state.ask("a plate")
    state.accept(confirm(payload["request_id"]))
    _, decision = state.decide("approve")
    state.accept({"request_id": payload["request_id"], "phase": "error", "error": {"code": "model_timeout"}})
    assert state.retry() == ("approve", decision)
    state.accept(verified(payload["request_id"], 1))
    assert state.part["revision"] == 1


@pytest.mark.parametrize(
    "code, actions",
    [
        ("server_down", ("retry",)),
        ("timeout", ("retry",)),
        ("bad_response", ("retry",)),
        ("token_rejected", ("settings",)),
        ("bad_address", ("settings",)),
        ("redirect_refused", ("settings",)),
    ],
)
def test_client_errors_offer_retry_or_settings(code, actions):
    state = session()
    state.ask("a plate")
    view = state.failed(ClientError(code, "Something went wrong."))
    assert (view.kind, view.lines, view.actions) == ("error", ["Something went wrong."], actions)
    assert not state.busy()


def test_broken_step_files_are_not_drawn():
    assert decode_step(STEP64) == STEP
    for value in (None, "", "%%%", base64.b64encode(b"<html>").decode(), 12):
        assert decode_step(value) is None
    state = session()
    _, payload = state.ask("a plate")
    view = state.accept(done(payload["request_id"], "VERIFIED", revision=1, step_base64="%%%"))
    assert view.lines == ["The part is verified, but its STEP file could not be read."]
    assert view.part is None and state.part is None


def test_adopting_a_part_from_the_document():
    state = session()
    assert not state.adopt(SPEC, 0) and not state.adopt("x", 1) and not state.adopt(SPEC, True)
    assert state.adopt(SPEC, 4, "program")
    _, payload = state.ask("thicker")
    assert payload["base_revision"] == 4
    state.forget_part()
    _, payload = session().ask("again")
    assert "base_spec" not in payload


def test_an_answer_without_the_request_id_is_not_applied():
    state = session()
    _, payload = state.ask("a plate")
    answer = verified(payload["request_id"], 1)
    del answer["request_id"]
    view = state.accept(answer)
    assert view.kind == "error" and state.part is None
    state.retry()
    view = state.accept({"request_id": None, "phase": "error", "error": {"code": "bad_request", "message": "no id."}})
    assert view.lines == ["The server refused the request: no id. This is a bug in text2part."]


def test_a_late_answer_of_an_older_call_leaves_the_current_one_waiting():
    state = session()
    _, first = state.ask("a plate")
    state.failed(ClientError("timeout", "slow"), sent=first["request_id"])
    _, second = state.resend()
    assert state.accept(confirm(first["request_id"]), sent=first["request_id"]).kind == "ignored"
    assert state.failed(ClientError("timeout", "late"), sent=first["request_id"]).kind == "ignored"
    assert state.busy()
    view = state.accept(confirm(second["request_id"]), sent=second["request_id"])
    assert view.kind == "confirm" and not state.busy()


@pytest.mark.parametrize(
    "response",
    [
        {"phase": "confirm", "spec_status": ["x"], "questions": 5, "issues": True, "spec": [1]},
        {"phase": "confirm", "issues": [{"message": ["x"]}, {"message": None}], "notice": 7},
        {"phase": "error", "error": "boom"},
        {"phase": "error", "error": [1]},
        {"phase": "error", "error": {"code": ["x"], "message": {"a": 1}, "retry_after": "soon"}},
        {"phase": ["done"]},
        {"phase": "done", "result": [1]},
        {"phase": "done", "result": {"outcome": ["FAIL"], "code": {"a": 1}, "attempts": "many"}},
        {
            "phase": "done",
            "result": {"outcome": "FAIL", "code": ["x"], "report": {"checks": [{"name": ["x"], "status": "FAIL"}]}},
        },
        {
            "phase": "done",
            "result": {
                "outcome": "UNVERIFIED",
                "code": ["x"],
                "report": {"checks": [{"name": {"a": 1}, "status": "UNVERIFIED", "problems": "x"}]},
            },
        },
        {"phase": "done", "result": {"outcome": "UNSUPPORTED", "issues": "x"}},
    ],
)
def test_strange_answers_never_crash(response):
    state = session()
    _, payload = state.ask("a plate")
    view = state.accept({"request_id": payload["request_id"], **response})
    assert view.kind in ("confirm", "done", "error") and all(isinstance(line, str) for line in view.lines)
    assert state.part is None and not state.busy()


def test_server_text_is_cleaned_before_it_is_shown():
    token = "hf_TESTtoken0123456789abcdef"
    state = Session(session_id="s1", new_id=ids(), secret=token)
    _, payload = state.ask("a plate")
    view = state.accept(
        confirm(
            payload["request_id"],
            notice=f"echo {token}\u202e\x1b[2J",
            issues=[{"message": "y" * 10000}],
        )
    )
    assert token not in " ".join(view.lines) and "***" in view.lines[0]
    assert all(character.isprintable() for line in view.lines for character in line)
    assert all(len(line) <= 300 for line in view.lines)
    state.decide("approve")
    view = state.accept(done(payload["request_id"], f"{token}" * 100))
    assert token not in view.lines[0] and len(view.lines[0]) <= 300


def test_question_and_issue_texts_are_cleaned_but_ids_are_kept():
    token = "hf_TESTtoken0123456789abcdef"
    state = Session(session_id="s1", new_id=ids())
    state.use_token(token)
    _, payload = state.ask("a plate")
    question = {"id": f"q_{token}", "text": f"leak {token}", "options": [f"a {token}", "b\x1b"], "extra": 3}
    view = state.accept(
        confirm(payload["request_id"], questions=[question], issues=[{"code": "R1", "message": f"m {token}"}])
    )
    [shown] = view.questions
    assert shown["id"] == question["id"] and shown["extra"] == 3
    assert shown["text"] == "leak ***" and shown["options"] == ["a ***", "b "]
    assert view.issues == [{"code": "R1", "message": "m ***"}] and view.lines[1] == "- m ***"


def test_an_undescribed_server_error_says_so():
    state = session()
    _, payload = state.ask("a plate")
    view = state.accept({"request_id": payload["request_id"], "phase": "error", "error": "boom"})
    assert view.lines == ["The server reported a problem it did not describe."]


def nested(depth):
    value = 1
    for _ in range(depth):
        value = {"a": [value]}
    return value


@pytest.mark.parametrize(
    "build",
    [
        lambda rid: confirm(rid, spec=nested(900)),
        lambda rid: confirm(rid, spec={"text": "x" * 70000}),
        lambda rid: confirm(rid, questions=[{"id": str(index), "text": "q"} for index in range(51)]),
        lambda rid: confirm(rid, questions=[{"id": "q", "text": "q", "options": ["o"] * 51}]),
        lambda rid: confirm(rid, issues=[{"message": "m"}] * 51),
        lambda rid: confirm(rid, issues=nested(30)),
        lambda rid: verified(rid, 1, spec=nested(900)),
        lambda rid: verified(rid, 1, spec={"text": "x" * 70000}),
        lambda rid: done(rid, "UNSUPPORTED", issues=["i"] * 51),
        lambda rid: done(rid, "UNSUPPORTED", issues=["i"] * 1000000),
        lambda rid: done(rid, "FAIL", report={"checks": [{"name": "holes", "status": "FAIL"}] * 100000}),
        lambda rid: done(rid, "FAIL", attempts=[{}] * 100000),
    ],
)
def test_oversized_or_deeply_nested_answers_are_refused(build):
    state = session()
    _, payload = state.ask("a plate")
    view = state.accept(build(payload["request_id"]))
    assert (view.kind, view.lines, view.actions) == (
        "error",
        ["The server sent an answer in an unexpected shape."],
        ("retry",),
    )
    assert view.part is None and state.part is None and not state.busy()


def test_a_huge_program_is_not_kept():
    state = session()
    _, payload = state.ask("a plate")
    state.accept(confirm(payload["request_id"]))
    state.decide("approve")
    view = state.accept(done(payload["request_id"], "VERIFIED", revision=1, step_base64=STEP64, program="x" * 70000))
    assert view.part["program"] is None and state.part["revision"] == 1


def test_options_that_are_not_text_keep_their_place():
    state = session()
    _, payload = state.ask("a plate")
    question = {"id": "q", "text": "Pick", "options": ["a", {"big": "x" * 1000}, 3]}
    view = state.accept(confirm(payload["request_id"], questions=[question]))
    assert view.questions[0]["options"] == ["a", "(unreadable option)", "(unreadable option)"]


def test_a_crash_while_reading_any_answer_still_ends_the_wait(monkeypatch):
    state = session()
    _, payload = state.ask("a plate")
    monkeypatch.setattr(state, "read", lambda response, pending: (_ for _ in ()).throw(RecursionError("deep")))
    view = state.accept(confirm(payload["request_id"]))
    assert view.kind == "error" and not state.busy()


def test_revise_sends_the_json_with_the_current_part_as_base():
    state = session()
    assert state.revise("x").lines == ["The edited specification is not valid JSON."]
    endpoint, payload = state.revise({"family": "plate"})
    assert endpoint == "message" and payload["edited_spec"] == {"family": "plate"} and "base_spec" not in payload
    state.accept(confirm(payload["request_id"]))
    state.decide("approve")
    state.accept(verified(payload["request_id"], 1))
    assert state.revise({"family": "plate"}) is not None
    assert state.busy() and state.revise({"a": 1}).lines == [
        "Still working on the previous request. Please wait for it to finish."
    ]


def test_a_revision_from_json_survives_a_server_restart():
    state = session()
    through(state)
    _, payload = state.revise({**SPEC, "body": {**SPEC["body"], "height": 9}})
    state.accept({"request_id": payload["request_id"], "phase": "error", "error": {"code": "unknown_request"}})
    _, again = state.resend()
    assert again["edited_spec"]["body"]["height"] == 9 and again["base_revision"] == 1
    assert again["request_id"] != payload["request_id"]


def test_pressing_a_card_button_on_a_finished_part_says_what_to_do():
    state = session()
    through(state)
    assert state.decide("approve").lines == [
        "Nothing is waiting for approval. Write the change below and press Send, "
        "or edit the specification and press 'Send edits'."
    ]


def test_a_part_with_tapped_holes_says_the_thread_is_not_modelled():
    tapped = {
        **SPEC,
        "holes": [
            {
                "diameter": 5.0,
                "depth": "through",
                "thread": "M6",
                "placement": {"kind": "explicit", "centers": [[0, 0]]},
            }
        ],
    }
    for outcome, extra in (("VERIFIED", {"revision": 1, "step_base64": STEP64}), ("UNVERIFIED", {}), ("FAIL", {})):
        state = session()
        _, payload = state.ask("a plate with an M6 tapped hole")
        state.accept(confirm(payload["request_id"]))
        state.decide("approve")
        view = state.accept(done(payload["request_id"], outcome, **{**extra, "spec": tapped}))
        assert view.lines[-1] == "Tapped holes are drilled at tap-drill size; the thread itself is not modelled."
