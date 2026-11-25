import http.client
import io
import json
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from t2p import client
from t2p.client import SPACE_URL, ClientError, base_address, call, token_allowed

TOKEN = "hf_TESTtoken0123456789abcdefghijklmnop"
PAYLOAD = {"request_id": "11111111-1111-4111-8111-111111111111", "message": "a plate"}
ANSWER = {"request_id": PAYLOAD["request_id"], "phase": "confirm"}


class Stream(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *details):
        self.close()


def sse(*events: tuple) -> bytes:
    return b"".join(f"event: {event}\ndata: {data}\n\n".encode() for event, data in events)


class FakeOpener:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return Stream(outcome)


def ok(answer: object = ANSWER, *before: tuple) -> FakeOpener:
    return FakeOpener(b'{"event_id": "abc123"}', sse(*before, ("complete", json.dumps([answer]))))


@pytest.mark.parametrize(
    "address, expected",
    [
        ("http://127.0.0.1:7860", "http://127.0.0.1:7860"),
        ("http://127.0.0.1:7860/", "http://127.0.0.1:7860"),
        ("https://ismailylmz283-text2part.hf.space", SPACE_URL),
        ("https://ISMAILYLMZ283-text2part.hf.space/", SPACE_URL),
        ("https://ismailylmz283-text2part.hf.space:443", SPACE_URL),
        ("https://other.hf.space:8443", "https://other.hf.space:8443"),
    ],
)
def test_good_addresses_are_normalised(address, expected):
    assert base_address(address) == expected


@pytest.mark.parametrize(
    "address",
    [
        "http://example.com",
        "http://localhost:7860",
        "http://192.168.1.5:7860",
        "ftp://127.0.0.1",
        "https://user:pass@ismailylmz283-text2part.hf.space",
        "https://ismailylmz283-text2part.hf.space/path",
        "https://ismailylmz283-text2part.hf.space?x=1",
        "https://ismailylmz283-text2part.hf.space#x",
        "https://ismailylmz283-text2part.hf.space:99999",
        "https://ismailylmz283-text2part.hf.space\n",
        "https:// ismailylmz283-text2part.hf.space",
        "ismailylmz283-text2part.hf.space",
        "",
        None,
    ],
)
def test_bad_addresses_are_refused(address):
    with pytest.raises(ClientError) as caught:
        base_address(address)
    assert caught.value.code == "bad_address"


@pytest.mark.parametrize(
    "address, allowed",
    [
        (SPACE_URL, True),
        (SPACE_URL + "/", True),
        ("https://ISMAILYLMZ283-text2part.hf.space", True),
        ("https://ismailylmz283-text2part.hf.space:443", True),
        ("https://ismailylmz283-text2part.hf.space:8443", False),
        ("http://ismailylmz283-text2part.hf.space", False),
        ("http://127.0.0.1:7860", False),
        ("https://ismailylmz283-text2part.hf.space.evil.com", False),
        ("https://evil.com/ismailylmz283-text2part.hf.space", False),
        ("https://xn--ismailylmz283-text2art-obs.hf.space", False),
        ("https://other.hf.space", False),
        (None, False),
    ],
)
def test_the_token_goes_only_to_an_approved_https_address(address, allowed):
    assert token_allowed(address) is allowed


def test_a_user_approved_address_can_receive_the_token():
    assert token_allowed("https://mine.hf.space", approved=(SPACE_URL, "https://mine.hf.space"))
    assert not token_allowed("https://mine.hf.space", approved=(SPACE_URL, "http://mine.hf.space"))


def test_a_call_posts_then_reads_the_stream():
    opener = ok(ANSWER, ("generating", "null"), ("heartbeat", "null"))
    assert call("http://127.0.0.1:7860", "message", PAYLOAD, opener=opener) == ANSWER
    post, stream = opener.requests
    assert (post.full_url, post.get_method()) == ("http://127.0.0.1:7860/gradio_api/call/message", "POST")
    assert json.loads(post.data) == {"data": [PAYLOAD]}
    assert stream.full_url == "http://127.0.0.1:7860/gradio_api/call/message/abc123" and stream.get_method() == "GET"


@pytest.mark.parametrize(
    "address, sent",
    [(SPACE_URL, True), ("http://127.0.0.1:7860", False), ("https://other.hf.space", False)],
)
def test_the_token_header_is_sent_only_when_allowed(address, sent):
    opener = ok()
    call(address, "approve", PAYLOAD, token=TOKEN, opener=opener)
    for request in opener.requests:
        assert (request.get_header("Authorization") == f"Bearer {TOKEN}") is sent
        assert TOKEN not in request.full_url and TOKEN.encode() not in (request.data or b"")
        if not sent:
            assert request.get_header("Authorization") is None


def test_unknown_endpoints_are_refused():
    with pytest.raises(ValueError):
        call("http://127.0.0.1:7860", "env_report", {}, opener=FakeOpener())


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(SPACE_URL, code, f"echo {TOKEN}", {}, io.BytesIO(TOKEN.encode()))


FAILURES = [
    ([http_error(302)], "redirect_refused", "not followed"),
    ([http_error(401)], "token_rejected", "rejected the access token"),
    ([http_error(403)], "token_rejected", "HTTP 403"),
    ([http_error(404)], "endpoint_missing", "Check the address"),
    ([http_error(429)], "server_busy", "too many requests"),
    ([http_error(503)], "server_unavailable", "HTTP 503"),
    ([http_error(418)], "http_error", "HTTP 418"),
    ([ConnectionRefusedError()], "server_down", "Is the server running"),
    ([urllib.error.URLError(ConnectionRefusedError())], "server_down", "Is the server running"),
    ([TimeoutError()], "timeout", "did not answer in time"),
    ([urllib.error.URLError(TimeoutError())], "timeout", "did not answer in time"),
    ([urllib.error.URLError("name lookup failed")], "unreachable", "could not be reached"),
    ([http.client.RemoteDisconnected("gone")], "unreachable", "could not be reached"),
    ([http.client.IncompleteRead(b"x")], "unreachable", "broke off"),
    ([b"not json"], "bad_response", "unexpected shape"),
    ([b'{"event_id": "../../x"}'], "bad_response", "unexpected shape"),
    ([json.dumps({"event_id": "\u00e9\u00b2"}).encode()], "bad_response", "unexpected shape"),
    ([b'{"event_id": ""}'], "bad_response", "unexpected shape"),
    ([b'{"event_id": NaN}'], "bad_response", "unexpected shape"),
    ([b'{"event_id": "a1"}', sse(("complete", '[{"a": Infinity}]'))], "bad_response", "unexpected shape"),
    ([b'{"event_id": "a1"}', sse(("complete", '[{"a": 1e999999999}]'))], "bad_response", "unexpected shape"),
    ([b'{"no_id": 1}'], "bad_response", "unexpected shape"),
    ([b"[" * 100000], "bad_response", "unexpected shape"),
    ([b'{"event_id": "a1"}', sse(("complete", "[]"))], "bad_response", "unexpected shape"),
    ([b'{"event_id": "a1"}', sse(("complete", "not json"))], "bad_response", "unexpected shape"),
    ([b'{"event_id": "a1"}', sse(("heartbeat", "null"))], "bad_response", "closed the answer"),
    ([b'{"event_id": "a1"}', sse(("error", json.dumps(f"failed for {TOKEN}")))], "server_error", "***"),
    ([b'{"event_id": "a1"}', ConnectionResetError()], "unreachable", "could not be reached"),
]


@pytest.mark.parametrize(
    "outcomes, code, text", FAILURES, ids=[f"{index}-{case[1]}" for index, case in enumerate(FAILURES)]
)
def test_failures_become_client_errors_without_the_token(outcomes, code, text):
    with pytest.raises(ClientError) as caught:
        call(SPACE_URL, "message", PAYLOAD, token=TOKEN, opener=FakeOpener(*outcomes))
    failure = caught.value
    assert failure.code == code and text in failure.message
    assert TOKEN not in failure.message and TOKEN not in str(failure)
    assert failure.__cause__ is None and (failure.__context__ is None or failure.__suppress_context__)


def test_without_a_token_an_auth_error_asks_for_one():
    with pytest.raises(ClientError) as caught:
        call(SPACE_URL, "message", PAYLOAD, opener=FakeOpener(http_error(401)))
    assert caught.value.code == "token_needed"


def test_huge_answers_are_refused(monkeypatch):
    monkeypatch.setattr(client, "MAX_RESPONSE_BYTES", 1000)
    with pytest.raises(ClientError) as caught:
        call(SPACE_URL, "message", PAYLOAD, opener=FakeOpener(b'{"event_id": "a1"}', b"data: x\n" * 500))
    assert caught.value.code == "bad_response" and "too large" in caught.value.message
    with pytest.raises(ClientError):
        call(SPACE_URL, "message", PAYLOAD, opener=FakeOpener(b" " * 2000))


class Gradio(BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Gradio.seen.append(("POST", self.path, self.headers.get("Authorization"), body))
        self.reply(b'{"event_id": "e1"}', "application/json")

    def do_GET(self):
        Gradio.seen.append(("GET", self.path, self.headers.get("Authorization"), None))
        self.reply(sse(("heartbeat", "null"), ("complete", json.dumps([ANSWER]))), "text/event-stream")

    def reply(self, data: bytes, kind: str):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *details):
        pass


class Redirect(Gradio):
    target = ""

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(307)
        self.send_header("Location", Redirect.target)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()


@contextmanager
def serving(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def test_a_real_local_server_is_called_without_a_token():
    Gradio.seen = []
    with serving(Gradio) as address:
        assert call(address, "message", PAYLOAD, token=TOKEN, timeout=10) == ANSWER
    assert [entry[:3] for entry in Gradio.seen] == [
        ("POST", "/gradio_api/call/message", None),
        ("GET", "/gradio_api/call/message/e1", None),
    ]
    assert Gradio.seen[0][3] == {"data": [PAYLOAD]}


def test_a_real_redirect_is_not_followed():
    Gradio.seen = []
    with serving(Gradio) as target, serving(Redirect) as address:
        Redirect.target = target + "/gradio_api/call/message"
        with pytest.raises(ClientError) as caught:
            call(address, "message", PAYLOAD, timeout=10)
    assert caught.value.code == "redirect_refused" and Gradio.seen == []


def test_the_default_openers_refuse_redirects():
    for opener in (client.OPENER, client.DIRECT):
        assert any(isinstance(handler, client.RefuseRedirects) for handler in opener.handlers)
        assert not any(type(handler) is urllib.request.HTTPRedirectHandler for handler in opener.handlers)


@pytest.mark.parametrize(
    "token", ["hf_abc def0123456", "hf_abc0123456\r\nX-Evil: 1", "short", "hf_\u00e7" * 5, 12345678]
)
def test_a_broken_token_is_refused_before_anything_is_sent(token):
    opener = FakeOpener()
    with pytest.raises(ClientError) as caught:
        call(SPACE_URL, "message", PAYLOAD, token=token, opener=opener)
    assert caught.value.code == "bad_token" and opener.requests == []
    assert call("http://127.0.0.1:7860", "message", PAYLOAD, token=token, opener=ok()) == ANSWER


def test_a_local_server_is_reached_without_the_system_proxy(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    Gradio.seen = []
    with serving(Gradio) as address:
        assert call(address, "message", PAYLOAD, timeout=10) == ANSWER
    assert len(Gradio.seen) == 2
    assert not any(
        isinstance(handler, urllib.request.ProxyHandler) and handler.proxies for handler in client.DIRECT.handlers
    )


@pytest.mark.parametrize(
    "address",
    [
        "https://ismailylmz283-text2part.hf.space:",
        "https://ismailylmz283-text2part.hf.space:0",
        "http://127.0.0.1:",
        "http://127.0.0.1:0",
    ],
)
def test_an_empty_or_zero_port_is_a_bad_address(address):
    with pytest.raises(ClientError) as caught:
        base_address(address)
    assert caught.value.code == "bad_address" and not token_allowed(address)


def test_a_token_echoed_with_json_escapes_is_still_hidden():
    token = 'hf_te"st\\tok1234abcd'
    escaped = json.dumps(f"bad {token}")
    assert token not in client.clean(escaped, token) and json.dumps(token)[1:-1] not in client.clean(escaped, token)
    with pytest.raises(ClientError) as caught:
        call(
            SPACE_URL,
            "message",
            PAYLOAD,
            token=token,
            opener=FakeOpener(b'{"event_id": "a1"}', sse(("error", escaped))),
        )
    assert "***" in caught.value.message and "st\\" not in caught.value.message


def test_a_call_that_runs_past_the_total_time_stops():
    opener = FakeOpener(b'{"event_id": "a1"}', sse(("heartbeat", "null"), ("complete", json.dumps([ANSWER]))))
    with pytest.raises(ClientError) as caught:
        call(SPACE_URL, "message", PAYLOAD, opener=opener, total=-1)
    assert caught.value.code == "timeout"


def test_a_request_that_cannot_be_written_is_not_sent():
    opener = FakeOpener()
    with pytest.raises(ClientError) as caught:
        call(SPACE_URL, "message", {**PAYLOAD, "x": float("nan")}, opener=opener)
    assert caught.value.code == "bad_payload" and opener.requests == []


class Drip(BaseHTTPRequestHandler):
    def log_message(self, *details):
        pass

    def drip(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            for _ in range(40):
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.2)
        except OSError:
            pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if Drip.stage == "post":
            self.drip()
            return
        body = b'{"event_id": "e1"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.drip()


@pytest.mark.parametrize("stage", ["post", "get"])
def test_a_server_that_drips_bytes_without_new_lines_is_stopped_in_time(stage):
    Drip.stage = stage
    with serving(Drip) as address:
        started = time.monotonic()
        with pytest.raises(ClientError) as caught:
            call(address, "message", PAYLOAD, timeout=5, total=1)
        elapsed = time.monotonic() - started
    assert caught.value.code == "timeout" and elapsed < 3


def test_lines_are_split_across_chunks(monkeypatch):
    monkeypatch.setattr(client, "CHUNK", 3)
    events = sse(("heartbeat", "null"), ("complete", json.dumps([ANSWER])))
    assert call(SPACE_URL, "message", PAYLOAD, opener=FakeOpener(b'{"event_id": "abc123"}', events)) == ANSWER
    stream = Stream(b"event: complete\r\ndata: [1]")
    assert list(client.server_events(stream, time.monotonic() + 5)) == [("complete", "[1]")]


def test_a_request_too_deep_to_write_is_not_sent():
    deep = []
    for _ in range(100000):
        deep = [deep]
    opener = FakeOpener()
    with pytest.raises(ClientError) as caught:
        call(SPACE_URL, "message", {**PAYLOAD, "spec": deep}, opener=opener)
    assert caught.value.code == "bad_payload" and opener.requests == []
