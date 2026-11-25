import _thread
import json
import os
import sys
import threading
import time

import pytest

from scripts import run_server, try_agent
from scripts.try_agent import RECIPES, golden_spec, run, same_part
from text2part.agent.models import ModelError, ScriptedModel
from text2part.core.source import rcq_source
from text2part.core.spec import check_proposal
from text2part.rcq.executor import Execution

KEY = "AIzaSECRET-0123456789abcdefghijkl"
VERIFIED = Execution(ok=True, report={"status": "VERIFIED", "code": "", "checks": []}, step=b"ISO-10303-21;")


def coder(prompt: str) -> str:
    spec = json.loads(prompt.rsplit("Specification:\n", 1)[1])
    return "```python\n" + rcq_source(check_proposal({"spec": spec}).spec) + "```"


def executor(program: object, spec: object) -> Execution:
    return VERIFIED


def changed(name: str, **parts) -> dict:
    spec = golden_spec(name)
    if "diameter" in parts:
        spec["holes"] = [{**spec["holes"][0], "diameter": parts["diameter"]}]
    if "height" in parts:
        spec["body"] = {**spec["body"], "height": parts["height"]}
    return spec


def scenario_replies(first_spec_reply: object = None) -> dict:
    m6 = {
        **golden_spec("P1"),
        "holes": [{**golden_spec("P1")["holes"][0], "diameter": 6, "placement": {"kind": "corners", "inset": 8}}],
    }
    question = {"id": "m6_fit", "text": "Which fit?", "fastener": {"size": "M6", "paths": ["holes.0.diameter"]}}
    spec_replies = [
        json.dumps({"spec": golden_spec("P3")}),
        json.dumps({"spec": golden_spec("P2")}),
        json.dumps({"spec": m6, "questions": [question]}),
        json.dumps({"spec": None, "unsupported": [{"feature": "thread", "detail": "M5 tapped hole"}]}),
    ]
    if first_spec_reply is not None:
        spec_replies.insert(0, first_spec_reply)
    edits = [changed("P3", diameter=6), changed("P3", diameter=4), changed("P3", height=10)]
    return {"SPEC": spec_replies, "EDIT": [json.dumps({"spec": item}) for item in edits], "CODE": [coder] * 5}


def test_all_scenarios_behave_as_designed_with_a_perfect_model():
    lines = []
    trial = run(ScriptedModel(scenario_replies()), "scenarios", lines.append, executor=executor)
    assert [name for name, passed in trial.checks if not passed] == []
    assert len(trial.checks) == 13 and len(trial.recorder.calls) == 12
    assert "  outcomes: VERIFIED 5, CANCELLED 1, UNSUPPORTED 1" in lines
    assert "  checks: 13 of 13 as expected" in lines


def test_a_quota_error_waits_and_sends_the_same_request_again():
    waits = []
    quota = ModelError("quota_exceeded", "Gemini rate limit reached.", 7)
    lines = []
    trial = run(
        ScriptedModel(scenario_replies(quota)), "scenarios", lines.append, executor=executor, sleep=waits.append
    )
    assert waits == [7]
    assert "    quota reached; waiting 7 s and sending the same request again" in lines
    assert [name for name, passed in trial.checks if not passed] == []
    assert any(line.startswith("  model errors: quota_exceeded") for line in lines)


def test_recipes_compare_against_the_golden_specs():
    replies = {"SPEC": [json.dumps({"spec": golden_spec(name)}) for name in RECIPES], "CODE": [coder] * len(RECIPES)}
    replies["SPEC"][1] = json.dumps({"spec": changed("P2", height=4)})
    lines = []
    trial = run(ScriptedModel(replies), "recipes", lines.append, executor=executor, pause=5.0, sleep=lambda _: None)
    failed = [name for name, passed in trial.checks if not passed]
    assert failed == ["P2 describes the same part as the golden spec"]
    assert "  outcomes: VERIFIED 8" in lines


def test_main_reads_the_env_file_and_never_prints_the_key(tmp_path, monkeypatch, capsys):
    (tmp_path / ".env").write_text(f"GEMINI_API_KEY={KEY}\nGEMINI_MODEL=gemini-3.8-flash\n", encoding="utf-8")
    monkeypatch.setattr(try_agent, "ROOT", tmp_path)
    monkeypatch.setattr(os, "environ", {})
    calls = []
    monkeypatch.setattr(try_agent, "run", lambda model, suite, out, **options: calls.append((model, suite, options)))
    monkeypatch.setattr(sys, "argv", ["try_agent.py", "--suite", "recipes", "--pause", "13"])
    assert try_agent.main() == 0
    printed = capsys.readouterr().out
    assert KEY not in printed and "model: gemini-3.8-flash (from .env), suite: recipes, pause: 13.0 s" in printed
    [(model, suite, options)] = calls
    assert (repr(model), suite, options["pause"]) == ("GeminiModel(model='gemini-3.8-flash')", "recipes", 13.0)


OLD_KEY = "AIzaOLD-0123456789abcdefghijklmnopq"


@pytest.mark.parametrize(
    "lines, expected",
    [
        (f"GEMINI_API_KEY={KEY}\nGEMINI_MODEL=gemini-3.8-flash\n", "model: gemini-3.8-flash (from .env)"),
        (f"GEMINI_API_KEY={KEY}\n", "model: gemini-3-flash-preview (from the environment)"),
        (f"GEMINI_API_KEY={KEY}\nGEMINI_MODEL=\n", "model: gemini-3.8-flash (default)"),
    ],
    ids=["env-file-wins", "environment-fills-the-gap", "empty-means-default"],
)
def test_the_env_file_wins_over_old_environment_variables(tmp_path, monkeypatch, capsys, lines, expected):
    (tmp_path / ".env").write_text(lines, encoding="utf-8")
    monkeypatch.setattr(try_agent, "ROOT", tmp_path)
    monkeypatch.setattr(os, "environ", {"GEMINI_MODEL": "gemini-3-flash-preview", "GEMINI_API_KEY": OLD_KEY})
    monkeypatch.setattr(try_agent, "run", lambda *arguments, **options: None)
    monkeypatch.setattr(sys, "argv", ["try_agent.py"])
    assert try_agent.main() == 0
    printed = capsys.readouterr().out
    assert expected in printed and KEY not in printed and OLD_KEY not in printed
    assert os.environ["GEMINI_API_KEY"] == KEY


def test_main_explains_a_missing_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(try_agent, "ROOT", tmp_path)
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(sys, "argv", ["try_agent.py"])
    assert try_agent.main() == 2
    assert capsys.readouterr().out == "GEMINI_API_KEY is missing or malformed.\n"


class FakeApp:
    def __init__(self):
        self.launched = None

    def launch(self, **options):
        self.launched = options


def test_the_local_server_listens_only_on_this_computer(tmp_path, monkeypatch, capsys):
    (tmp_path / ".env").write_text(f"GEMINI_API_KEY={KEY}\n", encoding="utf-8")
    monkeypatch.setattr(run_server, "ROOT", tmp_path)
    monkeypatch.setattr(run_server, "DATABASE", tmp_path / ".state" / "agent.sqlite")
    monkeypatch.setattr(os, "environ", {})
    app = FakeApp()
    monkeypatch.setattr(run_server, "create_app", lambda service: app)
    monkeypatch.setattr(sys, "argv", ["run_server.py", "--port", "7870"])
    assert run_server.main() == 0
    assert app.launched == {"server_name": "127.0.0.1", "server_port": 7870, "share": False}
    assert (tmp_path / ".state").is_dir() and KEY not in capsys.readouterr().out
    monkeypatch.setattr(run_server, "ROOT", tmp_path / "empty")
    monkeypatch.setattr(os, "environ", {})
    assert run_server.main() == 2


def recipe_replies(*first: object) -> dict:
    specs = [json.dumps({"spec": golden_spec(name)}) for name in RECIPES]
    return {"SPEC": [*first, *specs], "CODE": [coder] * len(RECIPES)}


def test_a_busy_model_is_waited_out_and_asked_again():
    waits, lines = [], []
    busy = ModelError("model_unavailable", "Gemini is temporarily unavailable (HTTP 503).")
    trial = run(
        ScriptedModel(recipe_replies(busy, busy)), "recipes", lines.append, executor=executor, sleep=waits.append
    )
    assert waits == [30, 60]
    assert "    Gemini is busy (model_unavailable); waiting 60 s and sending the same request again" in lines
    assert [name for name, passed in trial.checks if not passed] == [] and len(trial.checks) == len(RECIPES)


def test_a_model_that_stays_busy_is_reported_as_not_measured():
    waits, lines = [], []
    busy = ModelError("model_unavailable", "Gemini is temporarily unavailable (HTTP 503).")
    replies = recipe_replies(busy, busy, busy, busy)
    trial = run(ScriptedModel(replies), "recipes", lines.append, executor=executor, sleep=waits.append)
    assert waits == [30, 60, 120]
    assert "    check: P1 describes the same part as the golden spec: not measured (model_unavailable)" in lines
    assert trial.skipped == ["P1 describes the same part as the golden spec"] and len(trial.checks) == len(RECIPES) - 1
    assert "  not measured because of model errors: 1" in lines


def test_ctrl_c_stops_the_trial_even_while_a_model_call_is_stuck(tmp_path, monkeypatch, capsys):
    (tmp_path / ".env").write_text(f"GEMINI_API_KEY={KEY}\n", encoding="utf-8")
    monkeypatch.setattr(try_agent, "ROOT", tmp_path)
    monkeypatch.setattr(os, "environ", {})
    stuck = threading.Event()
    monkeypatch.setattr(try_agent, "run", lambda *arguments, **options: stuck.wait(30))
    monkeypatch.setattr(sys, "argv", ["try_agent.py"])
    threading.Timer(0.5, _thread.interrupt_main).start()
    started = time.perf_counter()
    assert try_agent.main() == 130
    assert time.perf_counter() - started < 5
    stuck.set()
    assert capsys.readouterr().out.endswith("stopped by the user\n")


def test_a_crash_inside_the_trial_still_reaches_the_user(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(f"GEMINI_API_KEY={KEY}\n", encoding="utf-8")
    monkeypatch.setattr(try_agent, "ROOT", tmp_path)
    monkeypatch.setattr(os, "environ", {})

    def crash(*arguments, **options):
        raise RuntimeError("worker broke")

    monkeypatch.setattr(try_agent, "run", crash)
    monkeypatch.setattr(sys, "argv", ["try_agent.py"])
    with pytest.raises(RuntimeError, match="worker broke"):
        try_agent.main()


def p7_variant(placement: dict | None = None, **changes) -> dict:
    spec = golden_spec("P7")
    hole = spec["holes"][0]
    if placement is not None:
        hole["placement"] = placement
    hole.update(changes)
    return spec


def test_the_same_part_written_another_way_still_matches():
    centers = [[-44, 0], [-22, 0], [0, 0], [22, 0], [44, 0]]
    single_row = {"kind": "grid", "nx": 5, "ny": 1, "pitch_x": 22, "pitch_y": 1}
    assert same_part(p7_variant({"kind": "explicit", "centers": centers}), golden_spec("P7"))
    assert same_part(p7_variant(single_row), golden_spec("P7"))
    assert not same_part(p7_variant(diameter=5), golden_spec("P7"))
    assert not same_part(p7_variant({"kind": "explicit", "centers": centers[:4]}), golden_spec("P7"))
    assert not same_part({"schema_version": "1.0"}, golden_spec("P7")) and not same_part(None, golden_spec("P7"))


def test_a_different_part_shows_both_specs():
    replies = recipe_replies()
    replies["SPEC"] = [json.dumps({"spec": p7_variant(diameter=5)})]
    lines = []
    run(ScriptedModel(replies), "recipes", lines.append, executor=executor, only=["P7"])
    assert "    check: P7 describes the same part as the golden spec: DIFFERENT" in lines
    assert any(line.startswith("      model:  ") and '"diameter": 5' in line for line in lines)
    assert any(line.startswith("      golden: ") and '"diameter": 4' in line for line in lines)


def test_a_used_up_daily_quota_stops_the_trial_instead_of_waiting():
    waits, lines = [], []
    spent = ModelError(
        "quota_exceeded", "Gemini rate limit or daily quota reached (HTTP 429). Try again in 3600 seconds.", 3600
    )
    trial = run(ScriptedModel(recipe_replies(spent)), "recipes", lines.append, executor=executor, sleep=waits.append)
    assert waits == [] and trial.checks == [] and len(trial.recorder.calls) == 1
    assert "stopped early: the daily quota is used up; try again after the quota resets" in lines


def test_only_runs_the_chosen_recipes(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(f"GEMINI_API_KEY={KEY}\n", encoding="utf-8")
    monkeypatch.setattr(try_agent, "ROOT", tmp_path)
    monkeypatch.setattr(os, "environ", {})
    calls = []
    monkeypatch.setattr(try_agent, "run", lambda model, suite, out, **options: calls.append(options["only"]))
    monkeypatch.setattr(sys, "argv", ["try_agent.py", "--suite", "recipes", "--only", "P7"])
    assert try_agent.main() == 0 and calls == [["P7"]]
    lines = []
    trial = run(ScriptedModel(recipe_replies()), "recipes", lines.append, executor=executor, only=["P3"])
    assert [name for name, _ in trial.checks] == ["P3 describes the same part as the golden spec"]
