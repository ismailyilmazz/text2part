import json
from dataclasses import replace
from pathlib import Path

from t2p import client
from t2p.session import Session, View, notice

SERVERS = {"space": client.SPACE_URL, "local": client.LOCAL_URL}
SERVER_NAMES = {"space": "the Hugging Face Space", "local": "this computer (127.0.0.1:7860)"}
WELCOME = "Describe a part in English, for example: a 60 x 40 x 5 mm plate with four 6 mm holes at the corners."


def parse_spec(text: object) -> dict | str:
    if not isinstance(text, str) or not text.strip():
        return "The specification is empty. Describe a part first."
    try:
        spec = client.strict_json(text)
    except json.JSONDecodeError as error:
        return f"The edited specification is not valid JSON (line {error.lineno}, column {error.colno})."
    except (ValueError, RecursionError):
        return "The edited specification has values that are not allowed, such as NaN or Infinity."
    if not isinstance(spec, dict):
        return "The edited specification must be a JSON object."
    return spec


def failure_of(error: BaseException) -> client.ClientError:
    if isinstance(error, client.ClientError):
        return error
    return client.ClientError(
        "client_failed", f"text2part failed while talking to the server ({type(error).__name__})."
    )


class Controller:
    def __init__(self, session: Session, screen: object, document: object, runner: object, settings: object, call=None):
        self.session = session
        self.screen = screen
        self.document = document
        self.runner = runner
        self.settings = settings
        self.call = call or client.call
        self.actions = ()
        self.questions = []
        self.drawn = None

    def server(self) -> str:
        name = self.settings.server()
        return name if name in SERVERS else "space"

    def start_up(self) -> None:
        lines = [WELCOME, f"Server: {SERVER_NAMES[self.server()]}."]
        self.sync()
        if self.session.part:
            lines.append(
                f"Continuing from revision {self.session.part['revision']} in this document. "
                "Messages change this part; tick 'New part' to start another one."
            )
        self.screen.present(notice(*lines))

    def sync(self) -> None:
        if self.session.busy():
            return
        found = self.document.current()
        part = self.session.part
        if found is None:
            if part is not None:
                self.session.forget_part()
            return
        if part is None or part["revision"] != found["revision"] or part["spec"] != found["spec"]:
            self.session.adopt(found["spec"], found["revision"], found.get("program"))

    def choose_server(self, name: str) -> None:
        if name not in SERVERS:
            self.screen.present(notice("Unknown server choice."))
            return
        self.settings.set_server(name)
        self.screen.present(notice(f"Server: {SERVER_NAMES[name]}."))

    def send(self, text: object, new_part: bool = False) -> None:
        self.sync()
        self.start(self.session.ask(text, new_part))

    def approve(self) -> None:
        self.start(self.session.decide("approve"))

    def cancel(self) -> None:
        self.start(self.session.decide("cancel"))

    def edit(self, text: object, new_part: bool = False) -> None:
        spec = parse_spec(text)
        if isinstance(spec, str):
            self.screen.present(notice(spec))
            return
        if self.session.waiting is not None or self.session.busy():
            self.start(self.session.decide("edit", spec=spec))
            return
        self.sync()
        self.start(self.session.revise(spec, new_part))

    def answer(self, option: object = None, text: object = None) -> None:
        if not self.questions:
            self.screen.present(notice("There is no open question to answer."))
            return
        question = self.questions[0]
        options = question.get("options")
        if isinstance(options, list) and options:
            if not isinstance(option, int) or isinstance(option, bool) or not 0 <= option < len(options):
                self.screen.present(notice("Pick one of the offered answers first."))
                return
            self.start(self.session.decide("answer", question_id=question.get("id"), option=option))
            return
        if not isinstance(text, str) or not text.strip():
            self.screen.present(notice("Write an answer first."))
            return
        self.start(self.session.decide("answer", question_id=question.get("id"), text=text))

    def again(self) -> None:
        self.start(self.session.resend() if "resend" in self.actions else self.session.retry())

    def start(self, step: tuple | View) -> None:
        if isinstance(step, View):
            self.screen.present(step)
            return
        endpoint, payload = step
        sent, address = payload["request_id"], SERVERS[self.server()]
        self.screen.busy(True)

        def work() -> object:
            try:
                return self.call(address, endpoint, payload)
            except BaseException as error:
                return failure_of(error)

        self.runner(work, lambda outcome: self.finish(outcome, sent))

    def finish(self, outcome: object, sent: str) -> None:
        if isinstance(outcome, client.ClientError):
            view = self.session.failed(outcome, sent=sent)
        else:
            view = self.session.accept(outcome, sent=sent)
        if view.kind == "ignored":
            return
        self.screen.busy(False)
        self.actions = view.actions
        if view.kind == "confirm":
            self.questions = view.questions
        elif view.kind == "done" or "resend" in view.actions:
            self.questions = []
        if view.part is not None:
            added, note = self.document.insert(view.part)
            if note:
                view = replace(view, lines=[*view.lines, note])
            if added:
                self.drawn = view.part
        self.screen.present(view)

    def show_code(self) -> None:
        program = (self.drawn or {}).get("program") or (self.session.part or {}).get("program")
        if not isinstance(program, str) or not program:
            self.screen.present(notice("There is no program to show yet. Build a part first."))
            return
        self.screen.code(program)

    def save_step(self) -> None:
        if not self.drawn:
            self.screen.present(notice("There is no part from this session to save yet."))
            return
        name = self.drawn["label"].replace(" ", "_") + ".step"
        chosen = self.screen.ask_path(str(self.document.folder() / name))
        if not chosen:
            return
        target = Path(chosen)
        try:
            target.write_bytes(self.drawn["step"])
        except OSError as error:
            self.screen.present(notice(f"The STEP file could not be saved: {error.strerror or type(error).__name__}."))
            return
        self.screen.present(notice(f"Saved {target.name}."))
