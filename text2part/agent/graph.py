import copy
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from text2part.agent import prompts
from text2part.agent.parsing import extract_code, extract_json
from text2part.core.feedback import error_message, repair_message
from text2part.core.source import rcq_source
from text2part.core.spec import Issue, Spec, SpecReport, check_proposal, unsupported
from text2part.core.status import ERROR, FAIL, UNSUPPORTED, UNVERIFIED, VERIFIED
from text2part.rcq.compiler import compile_source
from text2part.rcq.executor import Limits, run_program
from text2part.rcq.grammar import MAX_SOURCE_BYTES
from text2part.rcq.ir import RcqError

MAX_REPAIRS = 3
SPEC_TOKENS = 1024
CODE_TOKENS = 2048
CANCELLED = "CANCELLED"
INVALID_BASE = "INVALID_BASE"
FORMAT_ERROR = "__format_error__"
RANKS = {VERIFIED: 3, FAIL: 2, UNVERIFIED: 1, ERROR: 0}


class State(TypedDict, total=False):
    request_id: str
    session_id: str
    fingerprint: str
    message: str
    edited_spec: dict | None
    base_spec: dict | None
    base_revision: int | None
    mode: str
    route: str
    base_issues: list
    instruction: str
    proposal: dict
    source: str
    spec_report: dict
    spec_status: str
    spec_retries: int
    decision: dict
    notice: str | None
    spec: dict | None
    program: str
    compiled: bool
    repairs: int
    attempts: list
    best: dict | None
    model_calls: list
    result: dict


def problems_of(report: dict) -> list:
    return [f"{issue['path']}: {issue['message']}" if issue["path"] else issue["message"] for issue in report["issues"]]


def set_path(data: dict, path: str, value: object) -> None:
    parts = path.split(".")
    target: object = data
    for part in parts[:-1]:
        target = target[int(part)] if isinstance(target, list) else target[part]
    last = parts[-1]
    if isinstance(target, list):
        target[int(last)] = value
    elif isinstance(target, dict):
        target[last] = value
    else:
        raise TypeError(f"cannot set {path}")


def apply_effects(spec: dict, question: dict, option: int) -> dict:
    patched = copy.deepcopy(spec)
    effects = [effect for effect in question.get("effects", []) if effect["option"] == option]
    if not effects:
        raise ValueError("this option has no effects")
    for effect in effects:
        set_path(patched, effect["path"], effect["value"])
    return patched


def size_checked(report: SpecReport) -> SpecReport:
    if report.spec is None or report.status not in ("VALID", "NEEDS_ANSWER"):
        return report
    size = len(rcq_source(report.spec).encode("utf-8"))
    if size <= MAX_SOURCE_BYTES:
        return report
    issue = unsupported(
        "U_SIZE",
        "spec",
        f"The part has too many separate features: its program would need {size} bytes and the limit is "
        f"{MAX_SOURCE_BYTES}. Use fewer hole sizes or regular patterns.",
    )
    return report.model_copy(update={"status": "UNSUPPORTED", "issues": (*report.issues, issue)})


def attempt_signature(attempt: dict) -> tuple:
    return (attempt["status"], attempt["code"], tuple(attempt.get("problems", ())), attempt.get("message", ""))


def rank(attempt: dict) -> tuple:
    return (RANKS.get(attempt["status"], 0), -(attempt.get("difference") or 0.0), -attempt["number"])


def default_executor(program: object, spec: Spec) -> object:
    return run_program(program, Limits(), spec=spec)


class Agent:
    def __init__(self, model: object, executor: object = default_executor, max_repairs: int = MAX_REPAIRS):
        self.model = model
        self.executor = executor
        self.max_repairs = max_repairs

    def call(self, state: State, task: str, prompt: str, tokens: int) -> tuple:
        generation = self.model.generate(task, prompt, tokens)
        record = {
            "task": task,
            "input_tokens": generation.input_tokens,
            "output_tokens": generation.output_tokens,
            "seconds": round(generation.seconds, 4),
        }
        return generation.text, list(state.get("model_calls", [])) + [record]

    def route_input(self, state: State) -> dict:
        if state.get("edited_spec") is not None:
            return {"route": "validate", "proposal": {"spec": state["edited_spec"]}, "source": "user", "mode": "edit"}
        if state.get("base_spec") is not None:
            report = check_proposal({"spec": state["base_spec"]})
            if report.status != "VALID":
                issues = problems_of(report.model_dump(mode="json")) or [f"The base specification is {report.status}."]
                return {"route": "invalid_base", "base_issues": issues}
            return {"route": "edit", "mode": "edit", "instruction": state.get("message", "")}
        return {"route": "extract", "mode": "extract"}

    def current_spec(self, state: State) -> dict | None:
        report = state.get("spec_report")
        if report and report.get("spec") is not None:
            return report["spec"]
        return state.get("base_spec")

    def retry_problems(self, state: State) -> list | None:
        report = state.get("spec_report")
        if state.get("spec_retries", 0) and report and state.get("spec_status") == "INVALID":
            return problems_of(report)
        return None

    def extract_spec(self, state: State) -> dict:
        prompt = prompts.spec_prompt(state.get("message", ""), self.retry_problems(state))
        text, calls = self.call(state, "SPEC", prompt, SPEC_TOKENS)
        return {"proposal": extract_json(text) or {FORMAT_ERROR: True}, "source": "model", "model_calls": calls}

    def edit_spec(self, state: State) -> dict:
        prompt = prompts.edit_prompt(
            self.current_spec(state), state.get("instruction", ""), state.get("message", ""), self.retry_problems(state)
        )
        text, calls = self.call(state, "EDIT", prompt, SPEC_TOKENS)
        return {"proposal": extract_json(text) or {FORMAT_ERROR: True}, "source": "model", "model_calls": calls}

    def validate_spec(self, state: State) -> dict:
        proposal = state.get("proposal") or {}
        if FORMAT_ERROR in proposal:
            issue = Issue(
                code="SCHEMA", severity="invalid", path="", message="The answer was not a single JSON object."
            )
            report = SpecReport(status="INVALID", issues=(issue,))
        else:
            report = size_checked(check_proposal(proposal))
        retries = state.get("spec_retries", 0)
        if report.status == "INVALID" and state.get("source") == "model":
            retries += 1
        return {
            "spec_report": report.model_dump(mode="json"),
            "spec_status": report.status,
            "spec_retries": retries,
        }

    def confirm_spec(self, state: State) -> dict:
        return {"decision": interrupt({"kind": "confirm"})}

    def apply_decision(self, state: State) -> dict:
        decision = state.get("decision") or {}
        action = decision.get("action")
        if action == "cancel":
            return {"route": "cancel"}
        if action == "approve":
            if state.get("spec_status") == "VALID":
                return {"route": "generate", "spec": state["spec_report"]["spec"], "notice": None}
            reasons = problems_of(state["spec_report"])
            if state.get("spec_status") == "NEEDS_ANSWER":
                reasons = ["Answer the open question(s) first."] + reasons
            notice = "The specification cannot be approved yet. " + " ".join(reasons[:5])
            return {"route": "confirm", "notice": notice.strip()}
        if action == "edit":
            return {"route": "validate", "proposal": {"spec": decision.get("spec")}, "source": "user", "notice": None}
        if action == "answer":
            report = state.get("spec_report") or {}
            questions = report.get("questions", [])
            question = next((item for item in questions if item["id"] == decision.get("question_id")), None)
            if question is None:
                return {"route": "confirm", "notice": "That question is not open any more."}
            option = decision.get("option")
            spec = self.current_spec(state)
            if isinstance(option, int) and spec is not None:
                try:
                    patched = apply_effects(spec, question, option)
                except (ValueError, KeyError, IndexError, TypeError):
                    patched = None
                if patched is not None:
                    remaining = [item for item in questions if item["id"] != question["id"]]
                    proposal = {"spec": patched, "questions": remaining, "unsupported": report.get("unsupported", [])}
                    if check_proposal(proposal).status != "INVALID":
                        return {"route": "validate", "proposal": proposal, "source": "user", "notice": None}
            if isinstance(option, int) and 0 <= option < len(question.get("options", [])):
                answer = question["options"][option]
            else:
                answer = str(decision.get("text", ""))
            instruction = f"Question: {question['text']}\nAnswer: {answer}"
            return {"route": "edit", "mode": "edit", "instruction": instruction, "spec_retries": 0, "notice": None}
        return {"route": "confirm", "notice": "Unknown action."}

    def generate_code(self, state: State) -> dict:
        text, calls = self.call(state, "CODE", prompts.code_prompt(state["spec"]), CODE_TOKENS)
        return {"program": extract_code(text), "repairs": 0, "attempts": [], "best": None, "model_calls": calls}

    def record(self, state: State, attempt: dict) -> dict:
        attempts = list(state.get("attempts", [])) + [attempt]
        best = state.get("best")
        if best is None or rank(attempt) > rank(best):
            best = attempt
        return {"attempts": attempts, "best": best}

    def failed_compile(self, state: State, error: RcqError) -> dict:
        details = error.as_dict()
        attempt = {
            "number": len(state.get("attempts", [])) + 1,
            "status": ERROR,
            "code": error.code,
            "stage": error.stage,
            "message": error.message,
            "feedback": error_message(details),
            "program": state["program"],
        }
        return {"compiled": False, **self.record(state, attempt)}

    def compile_program(self, state: State) -> dict:
        try:
            compile_source(state["program"])
        except RcqError as error:
            return self.failed_compile(state, error)
        return {"compiled": True}

    def run_candidate(self, state: State) -> dict:
        number = len(state.get("attempts", [])) + 1
        execution = self.executor(compile_source(state["program"]), Spec.model_validate(state["spec"]))
        if not execution.ok:
            details = execution.error.as_dict()
            attempt = {
                "number": number,
                "status": ERROR,
                "code": execution.error.code,
                "stage": "execute",
                "message": execution.error.message,
                "feedback": error_message(details),
                "program": state["program"],
            }
            return self.record(state, attempt)
        report = execution.report or {"status": UNVERIFIED, "code": "missing_report", "checks": []}
        difference = None
        problems = []
        for check in report.get("checks", []):
            if check["name"] == "symmetric_difference":
                difference = check.get("data", {}).get("difference")
            problems.extend(check.get("problems", []))
        attempt = {
            "number": number,
            "status": report["status"],
            "code": report.get("code", ""),
            "stage": "verify",
            "problems": problems,
            "difference": difference,
            "feedback": repair_message(report),
            "report": report,
            "step": execution.step,
            "program": state["program"],
        }
        return self.record(state, attempt)

    def next_after_attempt(self, state: State) -> str:
        attempts = state.get("attempts", [])
        last = attempts[-1]
        if last["status"] in (VERIFIED, UNVERIFIED, UNSUPPORTED):
            return "finalize"
        if state.get("repairs", 0) >= self.max_repairs or not last.get("feedback"):
            return "finalize"
        if len(attempts) >= 2 and attempt_signature(attempts[-1]) == attempt_signature(attempts[-2]):
            return "finalize"
        return "repair"

    def repair(self, state: State) -> dict:
        last = state["attempts"][-1]
        prompt = prompts.repair_prompt(state["spec"], state["program"], last["feedback"])
        text, calls = self.call(state, "REPAIR", prompt, CODE_TOKENS)
        return {"program": extract_code(text), "repairs": state.get("repairs", 0) + 1, "model_calls": calls}

    def finalize(self, state: State) -> dict:
        base_revision = state.get("base_revision")
        result = {
            "outcome": None,
            "code": "",
            "spec": state.get("spec"),
            "program": None,
            "step": None,
            "report": None,
            "feedback": None,
            "issues": [],
            "base_revision": base_revision,
            "revision": base_revision,
            "attempts": [],
        }
        route = state.get("route")
        if route == "invalid_base":
            result.update(outcome=INVALID_BASE, code="invalid_base", issues=state.get("base_issues", []))
        elif route == "cancel":
            result.update(outcome=CANCELLED, code="cancelled")
        elif state.get("spec_status") == UNSUPPORTED and not state.get("attempts"):
            report = state.get("spec_report") or {}
            result.update(outcome=UNSUPPORTED, code="unsupported_spec", issues=problems_of(report))
        else:
            best = state.get("best") or {}
            outcome = best.get("status", FAIL)
            result.update(
                outcome=outcome if outcome in (VERIFIED, FAIL, UNVERIFIED) else FAIL,
                code=best.get("code", ""),
                program=best.get("program"),
                step=best.get("step"),
                report=best.get("report"),
                feedback=best.get("feedback"),
            )
            if outcome == VERIFIED:
                result["revision"] = (base_revision or 0) + 1
        result["attempts"] = [
            {key: attempt.get(key) for key in ("number", "status", "code", "stage", "message", "difference")}
            for attempt in state.get("attempts", [])
        ]
        return {"result": result}


def after_route(state: State) -> str:
    return {"validate": "validate_spec", "invalid_base": "finalize", "edit": "edit_spec"}.get(
        state.get("route"), "extract_spec"
    )


def after_validate(state: State) -> str:
    status = state.get("spec_status")
    if status == UNSUPPORTED:
        return "finalize"
    if status == "INVALID" and state.get("source") == "model" and state.get("spec_retries", 0) == 1:
        return "edit_spec" if state.get("mode") == "edit" else "extract_spec"
    return "confirm_spec"


def after_decision(state: State) -> str:
    return {
        "generate": "generate_code",
        "confirm": "confirm_spec",
        "validate": "validate_spec",
        "edit": "edit_spec",
        "cancel": "finalize",
    }[state["route"]]


def after_compile(agent: Agent) -> object:
    def decide(state: State) -> str:
        return "run_candidate" if state.get("compiled") else agent.next_after_attempt(state)

    return decide


def build_graph(agent: Agent, checkpointer: object) -> object:
    builder = StateGraph(State)
    nodes = {
        "route_input": agent.route_input,
        "extract_spec": agent.extract_spec,
        "edit_spec": agent.edit_spec,
        "validate_spec": agent.validate_spec,
        "confirm_spec": agent.confirm_spec,
        "apply_decision": agent.apply_decision,
        "generate_code": agent.generate_code,
        "compile_program": agent.compile_program,
        "run_candidate": agent.run_candidate,
        "repair": agent.repair,
        "finalize": agent.finalize,
    }
    for name, node in nodes.items():
        builder.add_node(name, node)
    builder.add_edge(START, "route_input")
    builder.add_conditional_edges(
        "route_input", after_route, ["validate_spec", "finalize", "edit_spec", "extract_spec"]
    )
    builder.add_edge("extract_spec", "validate_spec")
    builder.add_edge("edit_spec", "validate_spec")
    builder.add_conditional_edges(
        "validate_spec", after_validate, ["finalize", "edit_spec", "extract_spec", "confirm_spec"]
    )
    builder.add_edge("confirm_spec", "apply_decision")
    builder.add_conditional_edges(
        "apply_decision", after_decision, ["generate_code", "confirm_spec", "validate_spec", "edit_spec", "finalize"]
    )
    builder.add_edge("generate_code", "compile_program")
    builder.add_conditional_edges("compile_program", after_compile(agent), ["run_candidate", "repair", "finalize"])
    builder.add_conditional_edges("run_candidate", agent.next_after_attempt, ["repair", "finalize"])
    builder.add_edge("repair", "compile_program")
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=checkpointer)
