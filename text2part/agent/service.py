import base64
import hashlib
import json
import re
import threading
import traceback
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError, distribution

from langgraph.types import Command

from text2part.agent.models import ModelError
from text2part.agent.prompts import PROMPT_VERSION

REQUEST_ID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
MAX_MESSAGE = 4000
MAX_SESSION = 64
MAX_TEXT = 1000
MAX_SPEC_BYTES = 64 * 1024
MAX_DEPTH = 12
ACTIONS = ("approve", "edit", "answer", "cancel")
RECURSION_LIMIT = 60


class BadRequest(Exception):
    pass


def installed_commit() -> str | None:
    try:
        details = json.loads(distribution("text2part").read_text("direct_url.json") or "{}")
    except (PackageNotFoundError, ValueError):
        return None
    commit = (details.get("vcs_info") or {}).get("commit_id") if isinstance(details, dict) else None
    return commit if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) else None


CODE_COMMIT = installed_commit()


def error(code: str, message: str, request_id: object = None, retry_after: int | None = None) -> dict:
    details = {"code": code, "message": message}
    if retry_after is not None:
        details["retry_after"] = retry_after
    return {
        "request_id": request_id if isinstance(request_id, str) else None,
        "phase": "error",
        "error": details,
    }


def shallow(value: object) -> bool:
    pending = [(value, 1)]
    while pending:
        item, level = pending.pop()
        if isinstance(item, (dict, list)) and level > MAX_DEPTH:
            return False
        if isinstance(item, dict):
            pending.extend((child, level + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, level + 1) for child in item)
    return True


def small_dict(value: object, name: str) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise BadRequest(f"{name} must be an object")
    if not shallow(value):
        raise BadRequest(f"{name} is nested too deeply")
    try:
        size = len(json.dumps(value, sort_keys=True))
    except (TypeError, ValueError, RecursionError):
        raise BadRequest(f"{name} must be plain JSON") from None
    if size > MAX_SPEC_BYTES:
        raise BadRequest(f"{name} is too large")
    return value


def text(value: object, name: str, limit: int, required: bool = False) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise BadRequest(f"{name} must be a non-empty string" if required else f"{name} must be a string")
    if len(value) > limit:
        raise BadRequest(f"{name} may have at most {limit} characters")
    return value


def request_id_of(payload: object) -> str:
    if not isinstance(payload, dict):
        raise BadRequest("the request must be a JSON object")
    value = payload.get("request_id")
    if not isinstance(value, str) or not re.fullmatch(REQUEST_ID, value):
        raise BadRequest("request_id must be a lowercase UUID")
    return value


def parse_message(payload: object) -> dict:
    request_id = request_id_of(payload)
    edited = small_dict(payload.get("edited_spec"), "edited_spec")
    base = small_dict(payload.get("base_spec"), "base_spec")
    revision = payload.get("base_revision")
    if revision is not None and (type(revision) is not int or revision < 0):
        raise BadRequest("base_revision must be a non-negative integer")
    if base is not None and revision is None:
        raise BadRequest("base_revision is required with base_spec")
    message = text(payload.get("message"), "message", MAX_MESSAGE, required=edited is None)
    return {
        "request_id": request_id,
        "session_id": text(payload.get("session_id"), "session_id", MAX_SESSION),
        "message": message,
        "edited_spec": edited,
        "base_spec": base,
        "base_revision": revision,
    }


def parse_decision(payload: object) -> tuple:
    request_id = request_id_of(payload)
    action = payload.get("action")
    if action not in ACTIONS:
        raise BadRequest("action must be one of " + ", ".join(ACTIONS))
    decision = {"action": action}
    if action == "edit":
        spec = small_dict(payload.get("spec"), "spec")
        if spec is None:
            raise BadRequest("an edit needs a spec")
        decision["spec"] = spec
    if action == "answer":
        decision["question_id"] = text(payload.get("question_id"), "question_id", 40, required=True)
        option = payload.get("option")
        if option is not None and (type(option) is not int or not 0 <= option <= 5):
            raise BadRequest("option must be an integer between 0 and 5")
        answer = text(payload.get("text"), "text", MAX_TEXT)
        if option is None and not answer.strip():
            raise BadRequest("an answer needs an option or a text")
        decision["option"] = option
        decision["text"] = answer
    return request_id, decision


def fingerprint(request: dict) -> str:
    return hashlib.sha256(json.dumps(request, sort_keys=True).encode("utf-8")).hexdigest()


def encode_result(result: dict) -> dict:
    encoded = dict(result)
    step = encoded.pop("step", None)
    encoded["step_base64"] = base64.b64encode(step).decode("ascii") if step else None
    return encoded


class Locks:
    def __init__(self):
        self.guard = threading.Lock()
        self.entries: dict = {}

    @contextmanager
    def hold(self, key: str):
        with self.guard:
            entry = self.entries.setdefault(key, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self.guard:
                entry[1] -= 1
                if entry[1] == 0:
                    del self.entries[key]


class Service:
    def __init__(self, graph: object):
        self.graph = graph
        self.locks = Locks()

    def config(self, request_id: str) -> dict:
        return {"configurable": {"thread_id": request_id}, "recursion_limit": RECURSION_LIMIT}

    def describe(self, request_id: str) -> dict:
        snapshot = self.graph.get_state(self.config(request_id))
        values = snapshot.values
        response = {
            "request_id": request_id,
            "session_id": values.get("session_id"),
            "base_revision": values.get("base_revision"),
            "model_calls": len(values.get("model_calls", [])),
            "prompt_version": PROMPT_VERSION,
            "code_commit": CODE_COMMIT,
        }
        report = values.get("spec_report") or {}
        if values.get("result") is not None:
            checked = {
                "status": values.get("spec_status"),
                "issues": report.get("issues", []),
                "unsupported": report.get("unsupported", []),
            }
            return {**response, "phase": "done", "result": encode_result(values["result"]), "spec_report": checked}
        if "confirm_spec" in snapshot.next:
            return {
                **response,
                "phase": "confirm",
                "spec_status": values.get("spec_status"),
                "spec": report.get("spec"),
                "issues": report.get("issues", []),
                "questions": report.get("questions", []),
                "unsupported": report.get("unsupported", []),
                "notice": values.get("notice"),
            }
        return {**response, "phase": "incomplete"}

    def run(self, request_id: str, value: object) -> dict:
        self.graph.invoke(value, self.config(request_id))
        return self.describe(request_id)

    def safely(self, request_id: str, work: object) -> dict:
        try:
            with self.locks.hold(request_id):
                return work()
        except ModelError as failure:
            return error(failure.code, failure.message, request_id, failure.retry_after)
        except Exception:
            traceback.print_exc()
            return error("internal_error", "The server failed while handling this request; send it again.", request_id)

    def message(self, payload: dict) -> dict:
        try:
            request = parse_message(payload)
        except BadRequest as failure:
            return error("bad_request", str(failure), payload.get("request_id") if isinstance(payload, dict) else None)
        request_id = request["request_id"]
        stamp = fingerprint(request)

        def work() -> dict:
            snapshot = self.graph.get_state(self.config(request_id))
            if not snapshot.values:
                return self.run(request_id, {**request, "fingerprint": stamp})
            if snapshot.values.get("fingerprint") != stamp:
                return error("request_conflict", "This request_id was already used with different content.", request_id)
            if snapshot.next and not snapshot.interrupts:
                return self.run(request_id, None)
            return self.describe(request_id)

        return self.safely(request_id, work)

    def approve(self, payload: dict) -> dict:
        try:
            request_id, decision = parse_decision(payload)
        except BadRequest as failure:
            return error("bad_request", str(failure), payload.get("request_id") if isinstance(payload, dict) else None)

        def work() -> dict:
            snapshot = self.graph.get_state(self.config(request_id))
            if not snapshot.values:
                return error("unknown_request", "The server has no record of this request; send it again.", request_id)
            if snapshot.values.get("result") is not None:
                return self.describe(request_id)
            if "confirm_spec" in snapshot.next and snapshot.interrupts:
                return self.run(request_id, Command(resume=decision))
            if snapshot.next:
                return self.run(request_id, None)
            return self.describe(request_id)

        return self.safely(request_id, work)
