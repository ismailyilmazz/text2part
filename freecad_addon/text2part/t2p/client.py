import http.client
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request

LOCAL_URL = "http://127.0.0.1:7860"
SPACE_URL = "https://ismailylmz283-text2part.hf.space"
ENDPOINTS = ("message", "approve")
TIMEOUT = 600.0
TOTAL_TIMEOUT = 900.0
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_SERVER_TEXT = 300
TOKEN = r"[\x21-\x7e]{20,200}"
CHUNK = 65536
EVENT_ID = r"[A-Za-z0-9-]{1,100}"


class ClientError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


OPENER = urllib.request.build_opener(RefuseRedirects)
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), RefuseRedirects)


def origin(url: object) -> tuple | None:
    if not isinstance(url, str) or any(character.isspace() or ord(character) < 32 for character in url):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.netloc.endswith(":") or port == 0:
        return None
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        return None
    if parts.path not in ("", "/"):
        return None
    default = 443 if parts.scheme == "https" else 80
    return parts.scheme, parts.hostname, port or default


def base_address(url: object) -> str:
    found = origin(url)
    if found is None:
        raise ClientError(
            "bad_address", "The server address must look like https://name.hf.space or http://127.0.0.1:7860."
        )
    scheme, host, port = found
    if scheme == "http" and host != "127.0.0.1":
        raise ClientError("bad_address", "Plain http is only allowed for a server on this computer (127.0.0.1).")
    default = 443 if scheme == "https" else 80
    return f"{scheme}://{host}" if port == default else f"{scheme}://{host}:{port}"


def token_allowed(url: object, approved: tuple | list = (SPACE_URL,)) -> bool:
    found = origin(url)
    if found is None or found[0] != "https":
        return False
    return found in {origin(address) for address in approved} - {None}


def clean(text: object, secret: str | None) -> str:
    text = text if isinstance(text, str) else json.dumps(text, default=str)
    if isinstance(secret, str) and secret:
        for form in (secret, json.dumps(secret)[1:-1]):
            text = text.replace(form, "***")
    text = "".join(character if character.isprintable() else " " for character in text)
    return text if len(text) <= MAX_SERVER_TEXT else text[: MAX_SERVER_TEXT - 3] + "..."


def refuse(text: str) -> None:
    raise ValueError(f"{text} is not allowed")


def finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} is too large")
    return value


def strict_json(text: str | bytes) -> object:
    return json.loads(text, parse_constant=refuse, parse_float=finite)


def chunks(response: object, deadline: float):
    total = 0
    while True:
        if time.monotonic() > deadline:
            raise ClientError("timeout", "The server did not finish in time. Send the request again.")
        chunk = response.read1(CHUNK)
        if not chunk:
            return
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise ClientError("bad_response", "The server sent an answer that is too large.")
        yield chunk


def read_limited(response: object, deadline: float) -> bytes:
    return b"".join(chunks(response, deadline))


def lines_of(response: object, deadline: float):
    rest = bytearray()
    for chunk in chunks(response, deadline):
        parts = chunk.split(b"\n")
        rest += parts[0]
        if len(parts) == 1:
            continue
        yield bytes(rest)
        yield from parts[1:-1]
        rest = bytearray(parts[-1])
    if rest:
        yield bytes(rest)


def server_events(response: object, deadline: float):
    event = None
    for raw in lines_of(response, deadline):
        line = raw.decode("utf-8", errors="replace").rstrip("\r")
        if line.startswith("event:"):
            event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            yield event, line[len("data:") :].strip()


def http_failure(failure: urllib.error.HTTPError, sent_token: bool) -> ClientError:
    code = failure.code
    if 300 <= code < 400:
        return ClientError(
            "redirect_refused", f"The server tried to redirect the request (HTTP {code}); it was not followed."
        )
    if code in (401, 403):
        if sent_token:
            return ClientError(
                "token_rejected",
                f"The server rejected the access token (HTTP {code}). Check the token in the settings.",
            )
        return ClientError("token_needed", f"The server needs an access token (HTTP {code}). Add one in the settings.")
    if code == 404:
        return ClientError(
            "endpoint_missing", "The server does not offer the text2part endpoints (HTTP 404). Check the address."
        )
    if code == 429:
        return ClientError(
            "server_busy", "The server is handling too many requests (HTTP 429). Send the request again."
        )
    if code >= 500:
        return ClientError(
            "server_unavailable", f"The server is not available right now (HTTP {code}). Send the request again."
        )
    return ClientError("http_error", f"The server refused the request (HTTP {code}).")


def network_failure(failure: BaseException) -> ClientError:
    reason = failure.reason if isinstance(failure, urllib.error.URLError) else failure
    if isinstance(reason, TimeoutError):
        return ClientError("timeout", "The server did not answer in time. Send the request again.")
    if isinstance(reason, ConnectionRefusedError):
        return ClientError("server_down", "Nothing is listening at the server address. Is the server running?")
    return ClientError("unreachable", "The server could not be reached. Check the address and the connection.")


def call(
    base_url: str,
    endpoint: str,
    payload: dict,
    token: str | None = None,
    approved: tuple | list = (SPACE_URL,),
    opener: object = None,
    timeout: float = TIMEOUT,
    total: float = TOTAL_TIMEOUT,
) -> dict:
    if endpoint not in ENDPOINTS:
        raise ValueError(f"unknown endpoint {endpoint}")
    base = base_address(base_url)
    if opener is None:
        opener = DIRECT if origin(base)[1] == "127.0.0.1" else OPENER
    sent_token = bool(token) and token_allowed(base, approved)
    if sent_token and not (isinstance(token, str) and re.fullmatch(TOKEN, token)):
        raise ClientError(
            "bad_token",
            "The access token in the settings does not look right: it is too short or has spaces or unusual characters.",
        )
    headers = {"Content-Type": "application/json"}
    if sent_token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{base}/gradio_api/call/{endpoint}"
    try:
        body = json.dumps({"data": [payload]}, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise ClientError(
            "bad_payload", "The request could not be written as JSON. This is a bug in text2part."
        ) from None
    deadline = time.monotonic() + total
    try:
        with opener.open(
            urllib.request.Request(url, data=body, headers=headers, method="POST"), timeout=timeout
        ) as answer:
            event_id = strict_json(read_limited(answer, deadline))["event_id"]
        if not isinstance(event_id, str) or not re.fullmatch(EVENT_ID, event_id):
            raise ClientError("bad_response", "The server sent an answer in an unexpected shape.")
        with opener.open(urllib.request.Request(f"{url}/{event_id}", headers=headers), timeout=timeout) as stream:
            for event, data in server_events(stream, deadline):
                if event == "complete":
                    outputs = strict_json(data)
                    if isinstance(outputs, list) and outputs and isinstance(outputs[0], dict):
                        return outputs[0]
                    raise ClientError("bad_response", "The server sent an answer in an unexpected shape.")
                if event == "error":
                    raise ClientError("server_error", f"The server reported an error: {clean(data, token)}")
    except ClientError:
        raise
    except urllib.error.HTTPError as failure:
        raise http_failure(failure, sent_token) from None
    except (urllib.error.URLError, OSError) as failure:
        raise network_failure(failure) from None
    except http.client.HTTPException:
        raise ClientError("unreachable", "The connection to the server broke off. Send the request again.") from None
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ClientError("bad_response", "The server sent an answer in an unexpected shape.") from None
    raise ClientError("bad_response", "The server closed the answer before it was complete. Send the request again.")
