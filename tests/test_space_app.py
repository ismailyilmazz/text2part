import runpy
import socket
import sys
import tempfile
import types
from pathlib import Path

import pytest
from t2p import client
from t2p.session import Session

from text2part.agent.gemini import GeminiModel
from text2part.agent.models import ModelError
from text2part.server import MissingModel, model_from_env

APP = Path(__file__).parent.parent / "deploy" / "huggingface" / "app.py"
KEY = "A" * 39


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def load_space(monkeypatch, tmp_path, **environ):
    monkeypatch.setitem(sys.modules, "spaces", types.SimpleNamespace(GPU=lambda **options: lambda function: function))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    for name in ("GEMINI_API_KEY", "GEMINI_MODEL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    return runpy.run_path(str(APP), run_name="space_app")


def test_the_space_offers_the_agent_and_the_probes(monkeypatch, tmp_path):
    space = load_space(monkeypatch, tmp_path)
    names = {function.api_name for function in space["demo"].fns.values()}
    assert {"message", "approve", "env_report", "gpu_probe"} <= names
    assert (tmp_path / "text2part" / "state.sqlite").exists()


def test_a_space_without_a_key_explains_itself_to_the_panel(monkeypatch, tmp_path):
    demo = load_space(monkeypatch, tmp_path)["demo"]
    port = free_port()
    demo.launch(server_name="127.0.0.1", server_port=port, prevent_thread_lock=True, quiet=True)
    try:
        state = Session()
        endpoint, payload = state.ask("a plate")
        answer = client.call(f"http://127.0.0.1:{port}", endpoint, payload, timeout=60)
        assert answer["phase"] == "error" and answer["error"]["code"] == "model_config"
        view = state.accept(answer, sent=payload["request_id"])
        assert view.lines == ["The server's model is not set up. The server needs fixing."]
    finally:
        demo.close()


def test_the_model_comes_from_the_environment():
    model = model_from_env({"GEMINI_API_KEY": KEY, "GEMINI_MODEL": "gemini-3-flash-preview"})
    assert isinstance(model, GeminiModel) and model.model == "gemini-3-flash-preview" and KEY not in repr(model)
    for environ, text in (({}, "GEMINI_API_KEY"), ({"GEMINI_API_KEY": KEY, "GEMINI_MODEL": "../x"}, "GEMINI_MODEL")):
        missing = model_from_env(environ)
        assert isinstance(missing, MissingModel) and repr(missing) == "MissingModel()"
        with pytest.raises(ModelError) as caught:
            missing.generate("SPEC", "prompt", 10)
        assert caught.value.code == "model_config" and text in caught.value.message
