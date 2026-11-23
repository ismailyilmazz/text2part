import http.client
import io
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from text2part.agent.gemini import (
    DEFAULT_MODEL,
    MAX_RESPONSE_BYTES,
    THINKING_TOKENS,
    GeminiModel,
    RefuseRedirects,
    from_env,
)
from text2part.agent.models import ModelError

KEY = "AIzaTEST-key_0123456789abcdefghijklmn"
URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent"


def reply(text: str = '{"spec": null}', **extra) -> dict:
    return {
        "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 30, "thoughtsTokenCount": 50},
        **extra,
    }


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *details):
        self.close()


def http_error(code: int, body: object = None) -> urllib.error.HTTPError:
    raw = json.dumps(body).encode() if body is not None else b""
    return urllib.error.HTTPError(URL, code, "error", {}, io.BytesIO(raw))


class FakeOpener:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, bytes):
            return Response(outcome)
        return Response(json.dumps(outcome).encode())


def model_with(*outcomes, sleeps=None) -> tuple:
    opener = FakeOpener(*outcomes)
    model = GeminiModel(KEY, opener=opener, sleep=(sleeps.append if sleeps is not None else lambda seconds: None))
    return model, opener


def test_the_request_goes_to_the_official_address_with_the_key_in_a_header():
    model, opener = model_with(reply())
    generation = model.generate("SPEC", "describe a plate", 1024)
    [(request, timeout)] = opener.requests
    assert request.full_url == URL and request.get_method() == "POST" and timeout == 120.0
    assert request.get_header("X-goog-api-key") == KEY and KEY not in request.full_url
    body = json.loads(request.data)
    assert body["contents"] == [{"role": "user", "parts": [{"text": "describe a plate"}]}]
    assert body["generationConfig"] == {
        "maxOutputTokens": 1024 + THINKING_TOKENS,
        "thinkingConfig": {"thinkingLevel": "low"},
        "responseMimeType": "application/json",
    }
    assert (generation.text, generation.input_tokens, generation.output_tokens) == ('{"spec": null}', 120, 80)


def test_code_tasks_think_more_and_are_not_forced_to_json():
    model, opener = model_with(reply("```python\nimport cadquery as cq\n```"))
    model.generate("CODE", "write code", 2048)
    config = json.loads(opener.requests[0][0].data)["generationConfig"]
    assert config == {"maxOutputTokens": 2048 + THINKING_TOKENS, "thinkingConfig": {"thinkingLevel": "medium"}}


def test_thought_parts_are_left_out():
    parts = [{"text": "thinking...", "thought": True}, {"text": "answer"}, {"text": " two"}, {"inlineData": {}}]
    model, _ = model_with({"candidates": [{"content": {"parts": parts}, "finishReason": "STOP"}]})
    generation = model.generate("CODE", "x", 10)
    assert (generation.text, generation.input_tokens, generation.output_tokens) == ("answer two", 0, 0)


QUOTA = {
    "error": {
        "code": 429,
        "status": "RESOURCE_EXHAUSTED",
        "message": f"Quota exceeded for key {KEY}",
        "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "32.4s"}],
    }
}
BAD_KEY = {
    "error": {
        "code": 400,
        "status": "INVALID_ARGUMENT",
        "message": f"API key not valid: {KEY}",
        "details": [{"reason": "API_KEY_INVALID"}],
    }
}


FAILURES = [
    (http_error(429, QUOTA), "quota_exceeded", "Try again in 33 seconds."),
    (http_error(429), "quota_exceeded", "Wait a minute"),
    (http_error(400, BAD_KEY), "model_auth", "check GEMINI_API_KEY"),
    (http_error(403, {"error": {"status": "PERMISSION_DENIED"}}), "model_auth", "HTTP 403, PERMISSION_DENIED"),
    (http_error(401), "model_auth", "HTTP 401"),
    (http_error(404, {"error": {"status": "NOT_FOUND"}}), "model_not_found", "gemini-3.8-flash"),
    (http_error(400, {"error": {"status": "INVALID_ARGUMENT"}}), "model_request", "HTTP 400, INVALID_ARGUMENT"),
    (http_error(302), "model_unreachable", "redirect"),
    (http_error(400, {"error": {"status": "not a <word>"}}), "model_request", "(HTTP 400)."),
    (TimeoutError("timed out"), "model_timeout", "120 seconds"),
    (urllib.error.URLError(TimeoutError("timed out")), "model_timeout", "120 seconds"),
    (urllib.error.URLError("name resolution failed"), "model_unreachable", "could not be reached"),
    (ConnectionResetError("reset"), "model_unreachable", "could not be reached"),
    (b"<html>not json</html>", "model_response", "not JSON"),
    (b"x" * (MAX_RESPONSE_BYTES + 1), "model_response", "too large"),
    ([1, 2], "model_response", "unexpected shape"),
    ({"promptFeedback": {"blockReason": "SAFETY"}}, "model_blocked", "refused"),
    ({"candidates": []}, "model_empty", "no answer"),
    ({"candidates": [{"content": {"parts": []}, "finishReason": "MAX_TOKENS"}]}, "model_truncated", "token budget"),
    ({"candidates": [{"finishReason": "SAFETY"}]}, "model_blocked", "refused"),
    ({"candidates": [{"content": {"parts": [{"text": "  "}]}, "finishReason": "STOP"}]}, "model_empty", "empty"),
]


@pytest.mark.parametrize(
    "outcome, code, text", FAILURES, ids=[f"{index}-{case[1]}" for index, case in enumerate(FAILURES)]
)
def test_failures_have_their_own_codes_and_never_show_the_key(outcome, code, text):
    model, _ = model_with(outcome)
    with pytest.raises(ModelError) as caught:
        model.generate("SPEC", "x", 10)
    failure = caught.value
    assert failure.code == code and text in failure.message
    assert KEY not in failure.message and KEY not in str(failure) and KEY not in repr(model)
    assert failure.__cause__ is None and (failure.__context__ is None or failure.__suppress_context__)


def test_quota_errors_carry_the_wait_in_seconds():
    model, _ = model_with(http_error(429, QUOTA))
    with pytest.raises(ModelError) as caught:
        model.generate("SPEC", "x", 10)
    assert caught.value.retry_after == 33


def test_an_unavailable_service_is_tried_once_more():
    sleeps = []
    model, opener = model_with(http_error(503), reply("ok"), sleeps=sleeps)
    assert model.generate("CODE", "x", 10).text == "ok"
    assert len(opener.requests) == 2 and sleeps == [2.0]
    model, opener = model_with(http_error(500), http_error(503), sleeps=sleeps)
    with pytest.raises(ModelError) as caught:
        model.generate("CODE", "x", 10)
    assert caught.value.code == "model_unavailable" and len(opener.requests) == 2


def test_other_errors_are_not_retried():
    model, opener = model_with(http_error(429), reply())
    with pytest.raises(ModelError):
        model.generate("SPEC", "x", 10)
    assert len(opener.requests) == 1


@pytest.mark.parametrize(
    "key, name",
    [
        ("", DEFAULT_MODEL),
        ("short", DEFAULT_MODEL),
        (KEY + " x", DEFAULT_MODEL),
        (KEY + "\r\nX-Other: 1", DEFAULT_MODEL),
        (None, DEFAULT_MODEL),
        (KEY, "../models/other"),
        (KEY, "gemini?key=1"),
        (KEY, "Gemini-3.8-Flash"),
        (KEY, ""),
        (KEY, "a" * 65),
        (KEY, "gemini..flash"),
        (KEY, "gemini-"),
        (KEY, ".gemini"),
        (KEY, "a" * 30 + "-" + "b" * 34),
    ],
)
def test_bad_settings_are_refused_before_any_request(key, name):
    with pytest.raises(ModelError) as caught:
        GeminiModel(key, name, opener=FakeOpener())
    assert caught.value.code == "model_config"
    assert KEY not in caught.value.message


def test_settings_come_from_the_environment():
    assert from_env({"GEMINI_API_KEY": KEY}).model == DEFAULT_MODEL
    assert from_env({"GEMINI_API_KEY": KEY, "GEMINI_MODEL": ""}).model == DEFAULT_MODEL
    model = from_env({"GEMINI_API_KEY": KEY, "GEMINI_MODEL": "gemini-3.6-flash"})
    assert model.url == URL.replace("gemini-3.8-flash", "gemini-3.6-flash")
    assert repr(model) == "GeminiModel(model='gemini-3.6-flash')"
    with pytest.raises(ModelError) as caught:
        from_env({})
    assert caught.value.code == "model_config"


class Redirect(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(302)
        self.send_header("Location", "http://example.com/elsewhere")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def log_message(self, *details):
        pass


def test_the_default_opener_does_not_follow_redirects():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        opener = urllib.request.build_opener(RefuseRedirects)
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as caught:
            opener.open(request, timeout=10)
        assert caught.value.code == 302
    finally:
        server.shutdown()
        server.server_close()


class BrokenBody(io.BytesIO):
    def read(self, size=-1):
        raise http.client.IncompleteRead(b"partial")


@pytest.mark.parametrize("status", [302, 400, 403, 404, 429, 500])
@pytest.mark.parametrize(
    "body", [b"[" * 100000, b"\xff\xfe not utf-8", "broken"], ids=["nested", "not-utf-8", "broken"]
)
def test_odd_error_bodies_still_become_model_errors(status, body):
    raw = BrokenBody() if body == "broken" else io.BytesIO(body)
    model, _ = model_with(urllib.error.HTTPError(URL, status, f"echo {KEY}", {}, raw), reply("ok"))
    try:
        model.generate("SPEC", "x", 10)
    except ModelError as failure:
        assert KEY not in failure.message
        assert failure.__cause__ is None and failure.__suppress_context__


def test_gemini_model_names_have_the_published_shape():
    for name in ("gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3-flash-preview", "gemini-3.1-pro-preview"):
        assert GeminiModel(KEY, name, opener=FakeOpener()).model == name
