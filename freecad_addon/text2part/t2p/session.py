import base64
import binascii
import copy
import json
import uuid
from dataclasses import dataclass, field, replace

from t2p import texts
from t2p.client import ClientError, clean

ACTIONS = ("approve", "edit", "answer", "cancel")
MAX_MESSAGE = 4000
MAX_SPEC_BYTES = 64 * 1024
MAX_DEPTH = 12
MAX_PROGRAM = 64 * 1024
MAX_ITEMS = 50
UNREADABLE = "(unreadable option)"
STEP_HEADER = b"ISO-10303-21"
BUSY = "Still working on the previous request. Please wait for it to finish."
SHAPE = "The server sent an answer in an unexpected shape."
IGNORED = "An answer arrived for a request that is no longer active; it was ignored."
RETRYABLE = (
    "timeout",
    "server_down",
    "unreachable",
    "server_unavailable",
    "server_busy",
    "bad_response",
    "server_error",
)
SETTINGS = (
    "bad_address",
    "bad_token",
    "token_rejected",
    "token_needed",
    "endpoint_missing",
    "redirect_refused",
    "http_error",
)


@dataclass
class View:
    kind: str
    lines: list = field(default_factory=list)
    spec: dict | None = None
    spec_status: str | None = None
    questions: list = field(default_factory=list)
    issues: list = field(default_factory=list)
    actions: tuple = ()
    part: dict | None = None


def notice(*lines: str) -> View:
    return View("notice", list(lines))


def decode_step(value: object) -> bytes | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None
    return data if data.startswith(STEP_HEADER) else None


def dicts(value: object) -> list:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def shallow(value: object, limit: int = MAX_DEPTH) -> bool:
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > limit:
            return False
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
    return True


def small(value: object, limit: int = MAX_SPEC_BYTES) -> bool:
    if not shallow(value):
        return False
    try:
        return len(json.dumps(value).encode("utf-8")) <= limit
    except (TypeError, ValueError, RecursionError):
        return False


def too_many(value: object) -> bool:
    if not isinstance(value, list):
        return False
    options = [item.get("options") for item in value if isinstance(item, dict)]
    return len(value) > MAX_ITEMS or any(isinstance(item, list) and len(item) > MAX_ITEMS for item in options)


def scrub(value: object, secret: str | None) -> object:
    if isinstance(value, str):
        return clean(value, secret)
    if isinstance(value, list):
        return [scrub(item, secret) for item in value]
    return value


def options_of(value: object, secret: str | None) -> object:
    if not isinstance(value, list):
        return value
    return [clean(item, secret) if isinstance(item, str) else UNREADABLE for item in value]


class Session:
    def __init__(self, session_id: str | None = None, new_id: object = None, secret: str | None = None):
        self.new_id = new_id or (lambda: str(uuid.uuid4()))
        self.session_id = session_id or self.new_id()
        self.secret = secret
        self.part = None
        self.version = 0
        self.pending = None
        self.waiting = None
        self.last = None
        self.origin = None

    def busy(self) -> bool:
        return self.pending is not None

    def use_token(self, secret: str | None) -> None:
        self.secret = secret

    def replace_part(self, part: dict | None) -> None:
        self.part = part
        self.version += 1

    def adopt(self, spec: object, revision: object, program: object = None) -> bool:
        if not isinstance(spec, dict) or type(revision) is not int or revision < 1:
            return False
        self.replace_part({"spec": copy.deepcopy(spec), "revision": revision, "program": program})
        return True

    def forget_part(self) -> None:
        self.replace_part(None)

    def send(self, endpoint: str, payload: dict, context: dict) -> tuple:
        self.pending = {"endpoint": endpoint, "payload": payload, "context": context}
        self.last = self.pending
        return endpoint, payload

    def ask(self, text: object, new_part: bool = False) -> tuple | View:
        if self.pending:
            return notice(BUSY)
        text = text.strip() if isinstance(text, str) else ""
        if not text:
            return notice("Describe the part first.")
        if len(text) > MAX_MESSAGE:
            return notice(f"The message is too long; keep it under {MAX_MESSAGE} characters.")
        return self.start({"message": text}, new_part)

    def revise(self, spec: object, new_part: bool = False) -> tuple | View:
        if self.pending:
            return notice(BUSY)
        if not isinstance(spec, dict):
            return notice("The edited specification is not valid JSON.")
        return self.start({"message": "", "edited_spec": spec}, new_part)

    def start(self, content: dict, new_part: bool) -> tuple:
        payload = {"request_id": self.new_id(), "session_id": self.session_id, **content}
        base = None
        if self.part and not new_part:
            payload["base_spec"] = copy.deepcopy(self.part["spec"])
            payload["base_revision"] = self.part["revision"]
            base = self.part["revision"]
        context = {"base_revision": base, "version": self.version}
        self.waiting = None
        self.origin = (payload, context)
        return self.send("message", payload, context)

    def decide(
        self, action: str, spec: object = None, question_id: object = None, option: object = None, text: object = None
    ) -> tuple | View:
        if action not in ACTIONS:
            raise ValueError(f"unknown action {action}")
        if self.pending:
            return notice(BUSY)
        if self.waiting is None:
            if self.part:
                return notice(
                    "Nothing is waiting for approval. Write the change below and press Send, "
                    "or edit the specification and press 'Send edits'."
                )
            return notice("There is no specification waiting for a decision. Describe a part first.")
        payload = {"request_id": self.waiting["request_id"], "action": action}
        if action == "edit":
            if not isinstance(spec, dict):
                return notice("The edited specification is not valid JSON.")
            payload["spec"] = spec
        if action == "answer":
            payload["question_id"] = question_id
            if option is not None:
                payload["option"] = option
            else:
                payload["text"] = text.strip() if isinstance(text, str) else ""
        return self.send("approve", payload, self.waiting["context"])

    def retry(self) -> tuple | View:
        if self.pending:
            return notice(BUSY)
        if self.last is None:
            return notice("There is nothing to send again.")
        return self.send(self.last["endpoint"], self.last["payload"], self.last["context"])

    def resend(self) -> tuple | View:
        if self.pending:
            return notice(BUSY)
        if self.origin is None:
            return notice("There is nothing to send again.")
        payload, context = self.origin
        payload = {**payload, "request_id": self.new_id()}
        self.waiting = None
        self.origin = (payload, context)
        return self.send("message", payload, context)

    def answers_pending(self, sent: object) -> bool:
        return self.pending is not None and (sent is None or sent == self.pending["payload"]["request_id"])

    def tidy(self, view: View) -> View:
        return replace(view, lines=[clean(line, self.secret) for line in view.lines])

    def failed(self, error: ClientError, sent: object = None) -> View:
        if not self.answers_pending(sent):
            return View("ignored", [IGNORED])
        self.pending = None
        if error.code in SETTINGS:
            return self.tidy(View("error", [error.message], actions=("settings",)))
        return self.tidy(View("error", [error.message], actions=("retry",) if error.code in RETRYABLE else ()))

    def accept(self, response: object, sent: object = None) -> View:
        if not self.answers_pending(sent):
            return View("ignored", [IGNORED])
        pending, self.pending = self.pending, None
        try:
            view = self.read(response, pending)
        except Exception:
            view = View("error", [SHAPE], actions=("retry",))
        return self.tidy(view)

    def read(self, response: object, pending: dict) -> View:
        if not isinstance(response, dict):
            return View("error", [SHAPE], actions=("retry",))
        expected = pending["payload"]["request_id"]
        phase = response.get("phase")
        answered = response.get("request_id")
        if answered != expected and not (phase == "error" and answered is None):
            return View("error", ["The server answered a different request. Send it again."], actions=("retry",))
        if phase == "confirm":
            parts = (response.get("spec"), response.get("questions"), response.get("issues"))
            if not all(small(part) for part in parts) or any(too_many(part) for part in parts[1:]):
                return View("error", [SHAPE], actions=("retry",))
            return self.confirm(response, expected, pending["context"])
        if phase == "done":
            self.waiting = None
            result = response.get("result")
            if isinstance(result, dict):
                parts = [result.get(name) for name in ("spec", "report", "issues", "attempts")]
                if not all(small(part) for part in parts) or too_many(result.get("issues")):
                    return View("error", [SHAPE], actions=("retry",))
            return self.finish(result if isinstance(result, dict) else {}, pending["context"])
        if phase == "error":
            failure = response.get("error")
            return self.server_failure(failure if isinstance(failure, dict) else {})
        if phase == "incomplete":
            return View(
                "error", ["The server stopped in the middle of this request. Send it again."], actions=("retry",)
            )
        return View("error", [SHAPE], actions=("retry",))

    def confirm(self, response: dict, request_id: str, context: dict) -> View:
        status = response.get("spec_status")
        status = status if isinstance(status, str) else None
        spec = response.get("spec")
        questions = [
            {key: value if key == "id" else self.question_field(key, value) for key, value in item.items()}
            for item in dicts(response.get("questions"))
        ]
        issues = [
            {key: scrub(value, self.secret) for key, value in item.items()} for item in dicts(response.get("issues"))
        ]
        lines = {
            "VALID": ["Check the specification. Approve it to build the part, or edit it first."],
            "NEEDS_ANSWER": ["Answer the open question before the part can be built."],
            "INVALID": ["The specification has problems. Edit it before the part can be built."],
        }.get(status, ["The server sent a specification to check."])
        lines += [
            f"- {texts.first_line(item.get('message'))}" for item in issues if texts.first_line(item.get("message"))
        ]
        message = texts.first_line(response.get("notice"))
        if message:
            lines.insert(0, message)
        actions = ("approve", "edit", "cancel") + (("answer",) if questions else ())
        self.waiting = {"request_id": request_id, "context": context}
        return View("confirm", lines, spec if isinstance(spec, dict) else None, status, questions, issues, actions)

    def question_field(self, key: str, value: object) -> object:
        return options_of(value, self.secret) if key == "options" else scrub(value, self.secret)

    def server_failure(self, failure: dict) -> View:
        code = failure.get("code")
        line = texts.server_error(code, failure.get("message"), failure.get("retry_after"))
        if code == "unknown_request":
            self.waiting = None
            return View("error", [line], actions=("resend",))
        return View("error", [line], actions=("retry",) if code in texts.RETRY else ())

    def finish(self, result: dict, context: dict) -> View:
        outcome = result.get("outcome")
        step = decode_step(result.get("step_base64"))
        spec = result.get("spec") if isinstance(result.get("spec"), dict) else None
        program = result.get("program")
        program = program if isinstance(program, str) and len(program.encode("utf-8")) <= MAX_PROGRAM else None
        base = context["base_revision"]
        part = None
        if outcome == "VERIFIED":
            revision = result.get("revision")
            fresh = context["version"] == self.version
            expected = type(revision) is int and revision == (base or 0) + 1 and spec is not None
            if fresh and expected and step:
                lines = [f"The part is verified and added as revision {revision}."]
                part = self.draw(step, spec, program, revision, outcome, False, f"text2part r{revision}")
                self.replace_part({"spec": copy.deepcopy(spec), "revision": revision, "program": program})
            elif step:
                reason = (
                    "the server sent an unexpected revision number"
                    if fresh
                    else "the current part changed while it was being built"
                )
                lines = [f"The part is verified, but {reason}.", "It is shown as a draft; the current part is kept."]
                label = f"text2part draft from r{base}" if base else "text2part draft"
                part = self.draw(step, spec, program, None, outcome, True, label)
            else:
                lines = ["The part is verified, but its STEP file could not be read."]
        elif outcome == "UNVERIFIED":
            lines = texts.unverified_lines(result)
            if step:
                part = self.draw(step, spec, program, None, outcome, True, "text2part unverified draft")
        elif outcome == "FAIL":
            lines = texts.failed_lines(result)
            if step:
                part = self.draw(step, spec, program, None, outcome, True, "text2part failed draft")
        elif outcome == "UNSUPPORTED":
            lines = ["This part needs features text2part does not support yet:", *texts.issue_lines(result)]
        elif outcome == "CANCELLED":
            lines = ["Cancelled. The current part is unchanged."]
        elif outcome == "INVALID_BASE":
            lines = [
                "The current part's specification is not valid any more, so it cannot be edited:",
                *texts.issue_lines(result),
                "Start a new part instead.",
            ]
        else:
            lines = [f"The server finished with an outcome text2part does not know: {outcome}."]
        summary = texts.attempt_summary(result)
        if summary and outcome in ("VERIFIED", "UNVERIFIED", "FAIL"):
            lines.append(summary)
        note = texts.thread_note(spec)
        if note and outcome in ("VERIFIED", "UNVERIFIED", "FAIL"):
            lines.append(note)
        return View("done", lines, spec, part=part)

    def draw(self, step, spec, program, revision, status, draft, label) -> dict:
        return {
            "step": step,
            "spec": spec,
            "program": program,
            "revision": revision,
            "status": status,
            "draft": draft,
            "label": label,
            "session_id": self.session_id,
        }
