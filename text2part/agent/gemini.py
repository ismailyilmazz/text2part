import http.client
import json
import math
import re
import time
import urllib.error
import urllib.request
from collections.abc import Mapping

from text2part.agent.models import Generation, ModelError

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_MODEL = "gemini-3.8-flash"
MODEL_NAME = r"[a-z0-9]+([.\-][a-z0-9]+)*"
MAX_MODEL_NAME = 64
API_KEY = r"[\x21-\x7e]{20,200}"
GOOGLE_WORD = r"[A-Z_]{1,40}"
TIMEOUT = 120.0
THINKING_TOKENS = 8192
THINKING = {"SPEC": "low", "EDIT": "low", "CODE": "medium", "REPAIR": "medium"}
JSON_TASKS = ("SPEC", "EDIT")
RETRY_PAUSE = 2.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
MAX_RETRY_AFTER = 3600
BLOCKED_REASONS = ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "RECITATION", "SPII")


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


OPENER = urllib.request.build_opener(RefuseRedirects)


def google_error(failure: urllib.error.HTTPError) -> tuple[str, set, int | None]:
    try:
        data = json.loads(failure.read(MAX_ERROR_BYTES))
    except (OSError, ValueError, AttributeError, RecursionError, http.client.HTTPException):
        return "", set(), None
    body = data.get("error") if isinstance(data, dict) else None
    if not isinstance(body, dict):
        return "", set(), None
    status = body.get("status") if isinstance(body.get("status"), str) else ""
    status = status if re.fullmatch(GOOGLE_WORD, status) else ""
    reasons, retry = set(), None
    for detail in body.get("details") if isinstance(body.get("details"), list) else []:
        if not isinstance(detail, dict):
            continue
        reason = detail.get("reason")
        if isinstance(reason, str) and re.fullmatch(GOOGLE_WORD, reason):
            reasons.add(reason)
        delay = detail.get("retryDelay")
        found = re.fullmatch(r"(\d{1,6})(\.\d{1,9})?s", delay) if isinstance(delay, str) else None
        if found:
            retry = min(math.ceil(float(found.group(0)[:-1])), MAX_RETRY_AFTER)
    return status, reasons, retry


def http_failure(failure: urllib.error.HTTPError, model: str) -> ModelError:
    code = failure.code
    status, reasons, retry = google_error(failure)
    label = f"HTTP {code}" + (f", {status}" if status else "")
    if code == 429:
        wait = f"Try again in {retry} seconds." if retry else "Wait a minute and send the request again."
        return ModelError("quota_exceeded", f"Gemini rate limit or daily quota reached ({label}). {wait}", retry)
    if code in (401, 403) or "API_KEY_INVALID" in reasons:
        return ModelError("model_auth", f"Gemini rejected the API key ({label}); check GEMINI_API_KEY.")
    if code == 404:
        return ModelError("model_not_found", f"Gemini does not offer the model {model} ({label}); check GEMINI_MODEL.")
    if 300 <= code < 400:
        return ModelError("model_unreachable", f"Gemini answered with a redirect ({label}); it was not followed.")
    if code >= 500:
        return ModelError("model_unavailable", f"Gemini is temporarily unavailable ({label}); send the request again.")
    return ModelError("model_request", f"Gemini rejected the request ({label}).")


def number(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def read_reply(data: object) -> tuple[str, int, int]:
    if not isinstance(data, dict):
        raise ModelError("model_response", "Gemini sent a response in an unexpected shape.")
    feedback = data.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason"):
        raise ModelError("model_blocked", "Gemini refused to answer this prompt.")
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        raise ModelError("model_empty", "Gemini returned no answer.")
    candidate = candidates[0]
    content = candidate.get("content") if isinstance(candidate.get("content"), dict) else {}
    parts = content.get("parts") if isinstance(content.get("parts"), list) else []
    text = "".join(
        part["text"]
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str) and not part.get("thought")
    )
    reason = candidate.get("finishReason")
    if not text.strip():
        if reason == "MAX_TOKENS":
            raise ModelError("model_truncated", "Gemini used up its token budget before it answered.")
        if reason in BLOCKED_REASONS:
            raise ModelError("model_blocked", "Gemini refused to answer this prompt.")
        raise ModelError("model_empty", "Gemini returned an empty answer.")
    usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
    output_tokens = number(usage.get("candidatesTokenCount")) + number(usage.get("thoughtsTokenCount"))
    return text, number(usage.get("promptTokenCount")), output_tokens


class GeminiModel:
    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        opener: object = OPENER,
        timeout: float = TIMEOUT,
        sleep: object = time.sleep,
    ):
        if not isinstance(api_key, str) or not re.fullmatch(API_KEY, api_key):
            raise ModelError("model_config", "GEMINI_API_KEY is missing or malformed.")
        if not isinstance(model, str) or len(model) > MAX_MODEL_NAME or not re.fullmatch(MODEL_NAME, model):
            raise ModelError("model_config", "GEMINI_MODEL is not a valid model name.")
        self.model = model
        self.url = ENDPOINT.format(model=model)
        self.headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
        self.opener = opener
        self.timeout = timeout
        self.sleep = sleep

    def __repr__(self) -> str:
        return f"GeminiModel(model={self.model!r})"

    def body(self, task: str, prompt: str, max_new_tokens: int) -> bytes:
        config = {
            "maxOutputTokens": max_new_tokens + THINKING_TOKENS,
            "thinkingConfig": {"thinkingLevel": THINKING.get(task, "low")},
        }
        if task in JSON_TASKS:
            config["responseMimeType"] = "application/json"
        request = {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": config}
        return json.dumps(request).encode("utf-8")

    def post(self, body: bytes) -> object:
        request = urllib.request.Request(self.url, data=body, headers=self.headers, method="POST")
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as failure:
            raise http_failure(failure, self.model) from None
        except TimeoutError:
            raise ModelError("model_timeout", f"Gemini did not answer within {self.timeout:.0f} seconds.") from None
        except urllib.error.URLError as failure:
            if isinstance(failure.reason, TimeoutError):
                raise ModelError("model_timeout", f"Gemini did not answer within {self.timeout:.0f} seconds.") from None
            raise ModelError("model_unreachable", "Gemini could not be reached; check the connection.") from None
        except (OSError, http.client.HTTPException):
            raise ModelError("model_unreachable", "Gemini could not be reached; check the connection.") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ModelError("model_response", "Gemini sent a response that is too large.")
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            raise ModelError("model_response", "Gemini sent a response that is not JSON.") from None

    def generate(self, task: str, prompt: str, max_new_tokens: int) -> Generation:
        body = self.body(task, prompt, max_new_tokens)
        started = time.perf_counter()
        for attempt in range(2):
            try:
                data = self.post(body)
                break
            except ModelError as failure:
                if failure.code != "model_unavailable" or attempt == 1:
                    raise
                self.sleep(RETRY_PAUSE)
        text, input_tokens, output_tokens = read_reply(data)
        return Generation(text, input_tokens, output_tokens, time.perf_counter() - started)


def from_env(environ: Mapping) -> GeminiModel:
    return GeminiModel(environ.get("GEMINI_API_KEY", ""), environ.get("GEMINI_MODEL") or DEFAULT_MODEL)
