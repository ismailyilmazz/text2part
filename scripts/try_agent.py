import argparse
import json
import os
import platform
import tempfile
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from text2part.agent.models import ModelError
from text2part.core.spec import check_proposal, expand_holes
from text2part.server import build_service

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "tests" / "golden" / "specs"
MAX_WAITS = 3
MAX_WAIT_SECONDS = 120
BUSY_WAIT_SECONDS = 30
BUSY = ("model_unavailable", "model_timeout")
NEW_PART = "An 80 x 80 x 8 mm plate with 5 mm rounded corners and a 3 by 2 grid of 5 mm through holes at 20 mm pitch."
AMBIGUOUS = "A 60 x 40 x 5 mm plate with four M6 bolt holes, 8 mm in from each corner."
TAPPED = "A 40 x 40 x 10 mm block with an M5 tapped hole in the middle."
RECIPES = {
    "P1": "A 60 x 40 x 5 mm plate with four 6 mm through holes, 6 mm in from each corner.",
    "P2": "A plain 100 x 50 x 3 mm plate.",
    "P3": NEW_PART,
    "P4": "A 50 x 30 x 20 mm block with one 8 mm blind hole, 10 mm deep, in the middle of the top face.",
    "P5": "A 60 x 40 x 15 mm block with a 30 x 20 mm pocket in the centre, 5 mm deep, with 3 mm corner radius.",
    "P6": (
        "A 60 x 40 x 15 mm block with a centred 30 x 20 mm pocket, 5 mm deep with 3 mm corner radius, "
        "and four 5 mm through holes 6 mm in from each corner."
    ),
    "P7": "A 120 x 20 x 4 mm plate with a row of five 4 mm through holes along its length at 22 mm pitch.",
    "P8": "A 60 x 40 x 5 mm plate with one 20 mm through hole in the centre.",
}


def new_id() -> str:
    return str(uuid.uuid4())


def golden_spec(name: str) -> dict:
    return json.loads((GOLDEN / f"{name}.json").read_text(encoding="utf-8"))["proposal"]["spec"]


def rounded(*values: float | None) -> tuple:
    return tuple(None if value is None else round(value, 6) for value in values)


def geometry(spec: object) -> tuple | None:
    if not isinstance(spec, dict):
        return None
    part = check_proposal({"spec": spec}).spec
    if part is None:
        return None
    body = (part.family, *rounded(part.body.length, part.body.width, part.body.height, part.corner_radius))
    holes = sorted(rounded(hole.x, hole.y, hole.diameter, hole.depth) for hole in expand_holes(part))
    pockets = sorted(
        rounded(*pocket.center, pocket.length, pocket.width, pocket.depth, pocket.corner_radius)
        for pocket in part.pockets
    )
    return body, part.manufacturing_tolerance, tuple(holes), tuple(pockets)


def same_part(first: object, second: object) -> bool:
    found = geometry(first)
    return found is not None and found == geometry(second)


class QuotaSpent(Exception):
    pass


class Recorder:
    def __init__(self, model: object, pause: float, sleep: object):
        self.model = model
        self.pause = pause
        self.sleep = sleep
        self.calls = []

    def generate(self, task: str, prompt: str, max_new_tokens: int) -> object:
        if self.pause and self.calls:
            self.sleep(self.pause)
        started = time.perf_counter()
        try:
            generation = self.model.generate(task, prompt, max_new_tokens)
        except ModelError as failure:
            seconds = time.perf_counter() - started
            self.calls.append({"task": task, "error": failure.code, "seconds": seconds, "input": 0, "output": 0})
            raise
        self.calls.append(
            {
                "task": task,
                "error": None,
                "seconds": generation.seconds,
                "input": generation.input_tokens,
                "output": generation.output_tokens,
            }
        )
        return generation


def describe(action: str, response: dict, calls: list, seconds: float) -> str:
    phase = response.get("phase")
    if phase == "confirm":
        state = f"confirm {response.get('spec_status')}"
    elif phase == "done":
        result = response.get("result") or {}
        attempts = ", ".join(str(item.get("status")) for item in result.get("attempts") or [])
        state = f"done {result.get('outcome')} revision {result.get('revision')}"
        state += f" (attempts: {attempts})" if attempts else ""
    elif phase == "error":
        failure = response.get("error") or {}
        state = f"error {failure.get('code')}: {failure.get('message')}"
    else:
        state = str(phase)
    tasks = {}
    for call in calls:
        tasks[call["task"]] = tasks.get(call["task"], 0) + 1
    used = ", ".join(f"{task} {count}" for task, count in tasks.items()) or "no model call"
    tokens = f"{sum(call['input'] for call in calls)}/{sum(call['output'] for call in calls)} tokens"
    return f"{action} -> {state} | {used} | {tokens} | {seconds:.1f} s"


class Trial:
    def __init__(
        self, model: object, workdir: Path, out: object, executor: object = None, pause: float = 0.0, sleep=time.sleep
    ):
        self.recorder = Recorder(model, pause, sleep)
        self.workdir = workdir
        self.executor = executor
        self.out = out
        self.sleep = sleep
        self.service = self.new_service("main")
        self.checks = []
        self.skipped = []
        self.outcomes = []
        self.verbose = False
        self.base = None
        self.finished = set()

    def new_service(self, name: str) -> object:
        return build_service(self.recorder, self.workdir / f"{name}.sqlite", self.executor)

    def call(self, action: str, payload: dict, service: object = None) -> tuple[dict, list]:
        service = service or self.service
        before = len(self.recorder.calls)
        started = time.perf_counter()
        for waited in range(MAX_WAITS + 1):
            response = service.message(payload) if action == "message" else service.approve(payload)
            failure = response.get("error") or {}
            code = failure.get("code")
            if code not in ("quota_exceeded", *BUSY) or waited == MAX_WAITS:
                break
            if code == "quota_exceeded" and (failure.get("retry_after") or 0) > MAX_WAIT_SECONDS:
                self.out(f"    {failure.get('message')}")
                raise QuotaSpent
            if code == "quota_exceeded":
                wait = min(failure.get("retry_after") or 60, MAX_WAIT_SECONDS)
                self.out(f"    quota reached; waiting {wait} s and sending the same request again")
            else:
                wait = min(BUSY_WAIT_SECONDS * 2**waited, MAX_WAIT_SECONDS)
                self.out(f"    Gemini is busy ({code}); waiting {wait} s and sending the same request again")
            self.sleep(wait)
        calls = self.recorder.calls[before:]
        self.out("    " + describe(action, response, calls, time.perf_counter() - started))
        if response.get("phase") == "done" and payload["request_id"] not in self.finished:
            self.finished.add(payload["request_id"])
            self.report_result(response.get("result") or {})
        return response, calls

    def report_result(self, result: dict) -> None:
        self.outcomes.append(result.get("outcome"))
        if result.get("outcome") in ("FAIL", "UNVERIFIED") and result.get("feedback"):
            self.out("      feedback: " + result["feedback"].splitlines()[0])
        if self.verbose and result.get("outcome") not in ("VERIFIED", "CANCELLED"):
            self.out("      spec: " + json.dumps(result.get("spec")))
            for line in (result.get("program") or "").splitlines():
                self.out("      | " + line)

    def skip(self, name: str, response: dict) -> None:
        self.skipped.append(name)
        self.out(f"    check: {name}: not measured ({(response.get('error') or {}).get('code')})")

    def check(self, name: str, passed: bool) -> None:
        self.checks.append((name, passed))
        self.out(f"    check: {name}: {'ok' if passed else 'DIFFERENT'}")


def new_part(trial: Trial) -> None:
    request_id = new_id()
    payload = {"request_id": request_id, "session_id": "trial", "message": NEW_PART}
    first, _ = trial.call("message", payload)
    trial.check("stops for confirmation", first.get("phase") == "confirm")
    if first.get("spec_status") != "VALID":
        return
    done, _ = trial.call("approve", {"request_id": request_id, "action": "approve"})
    trial.check("finishes after approval", done.get("phase") == "done")
    again, calls = trial.call("approve", {"request_id": request_id, "action": "approve"})
    trial.check("a repeated approve returns the stored result without a model call", again == done and not calls)
    resent, calls = trial.call("message", payload)
    trial.check("the same message after the end returns the stored result", resent == done and not calls)
    trial.base = done.get("result")


def edit(trial: Trial) -> None:
    base = trial.base
    spec = base["spec"] if base and base.get("outcome") == "VERIFIED" else golden_spec("P3")
    revision = base["revision"] if base and base.get("outcome") == "VERIFIED" else 1
    request_id = new_id()
    payload = {
        "request_id": request_id,
        "message": "Make the holes 6 mm.",
        "base_spec": spec,
        "base_revision": revision,
    }
    first, calls = trial.call("message", payload)
    holes = ((first.get("spec") or {}).get("holes")) or [{}]
    trial.check("uses the edit task, not a new extraction", [call["task"] for call in calls] == ["EDIT"])
    trial.check("the holes became 6 mm", first.get("spec_status") == "VALID" and holes[0].get("diameter") == 6)
    if first.get("spec_status") == "VALID":
        done, _ = trial.call("approve", {"request_id": request_id, "action": "approve"})
        result = done.get("result") or {}
        if result.get("outcome") == "VERIFIED":
            trial.check("the revision goes up by one", result.get("revision") == revision + 1)


def lost_state(trial: Trial) -> None:
    fresh = trial.new_service("lost")
    response, calls = trial.call("approve", {"request_id": new_id(), "action": "approve"}, fresh)
    trial.check(
        "an unknown request is reported without a model call",
        (response.get("error") or {}).get("code") == "unknown_request" and not calls,
    )


def repeat(trial: Trial) -> None:
    payload = {"request_id": new_id(), "message": RECIPES["P2"]}
    first, _ = trial.call("message", payload)
    second, calls = trial.call("message", payload)
    trial.check("the same message twice runs the model once", second == first and not calls)
    trial.call("approve", {"request_id": payload["request_id"], "action": "cancel"})


def two_edits(trial: Trial) -> None:
    spec = golden_spec("P3")
    results = []
    for instruction in ("Make the holes 4 mm.", "Make the plate 10 mm thick."):
        request_id = new_id()
        payload = {"request_id": request_id, "message": instruction, "base_spec": spec, "base_revision": 1}
        first, _ = trial.call("message", payload)
        if first.get("spec_status") == "VALID":
            done, _ = trial.call("approve", {"request_id": request_id, "action": "approve"})
            results.append(done.get("result") or {})
    trial.check(
        "both edits start from the same base revision", [item.get("base_revision") for item in results] == [1, 1]
    )


def ambiguous(trial: Trial) -> None:
    request_id = new_id()
    first, _ = trial.call("message", {"request_id": request_id, "message": AMBIGUOUS})
    questions = first.get("questions") or []
    fastener = next((item for item in questions if item.get("fastener")), None)
    trial.check("asks for the M6 clearance fit", first.get("spec_status") == "NEEDS_ANSWER" and fastener is not None)
    if fastener is None:
        trial.call("approve", {"request_id": request_id, "action": "cancel"})
        return
    answer = {"request_id": request_id, "action": "answer", "question_id": fastener["id"], "option": 1}
    answered, calls = trial.call("approve", answer)
    diameters = [hole.get("diameter") for hole in (answered.get("spec") or {}).get("holes") or []]
    trial.check("the medium fit sets 6.6 mm without a model call", 6.6 in diameters and not calls)
    if answered.get("spec_status") == "VALID":
        trial.call("approve", {"request_id": request_id, "action": "approve"})
    else:
        trial.call("approve", {"request_id": request_id, "action": "cancel"})


def tapped(trial: Trial) -> None:
    response, calls = trial.call("message", {"request_id": new_id(), "message": TAPPED})
    result = response.get("result") or {}
    trial.check(
        "a tapped hole is unsupported and no code is written",
        result.get("outcome") == "UNSUPPORTED" and all(call["task"] == "SPEC" for call in calls),
    )


SCENARIOS = {
    "new part, approval, repeated calls": new_part,
    "edit on the new part": edit,
    "lost state": lost_state,
    "repeated message": repeat,
    "two edits on one base": two_edits,
    "ambiguous M6 holes": ambiguous,
    "tapped hole": tapped,
}


def run_scenarios(trial: Trial) -> None:
    for name, scenario in SCENARIOS.items():
        trial.out(f"scenario: {name}")
        scenario(trial)


def run_recipes(trial: Trial, only: list | None = None) -> None:
    for name, message in RECIPES.items():
        if only and name not in only:
            continue
        trial.out(f"recipe {name}: {message}")
        request_id = new_id()
        first, _ = trial.call("message", {"request_id": request_id, "message": message})
        label = f"{name} describes the same part as the golden spec"
        if first.get("phase") == "error":
            trial.skip(label, first)
            continue
        matched = same_part(first.get("spec"), golden_spec(name))
        trial.check(label, matched)
        if not matched:
            trial.out("      model:  " + json.dumps(first.get("spec"), sort_keys=True))
            trial.out("      golden: " + json.dumps(golden_spec(name), sort_keys=True))
        if first.get("spec_status") == "VALID":
            trial.call("approve", {"request_id": request_id, "action": "approve"})


def summary(trial: Trial, seconds: float) -> list[str]:
    lines = ["summary:"]
    tasks = {}
    for call in trial.recorder.calls:
        entry = tasks.setdefault(call["task"], {"calls": 0, "errors": 0, "seconds": 0.0, "input": 0, "output": 0})
        entry["calls"] += 1
        entry["errors"] += call["error"] is not None
        entry["seconds"] += call["seconds"]
        entry["input"] += call["input"]
        entry["output"] += call["output"]
    for task, entry in tasks.items():
        mean = entry["seconds"] / entry["calls"]
        lines.append(
            f"  {task}: {entry['calls']} calls, {entry['errors']} errors, {mean:.1f} s per call, "
            f"{entry['input']} input and {entry['output']} output tokens"
        )
    errors = sorted({call["error"] for call in trial.recorder.calls if call["error"]})
    if errors:
        lines.append("  model errors: " + ", ".join(errors))
    counts = {}
    for outcome in trial.outcomes:
        counts[outcome] = counts.get(outcome, 0) + 1
    lines.append("  outcomes: " + (", ".join(f"{key} {value}" for key, value in counts.items()) or "none"))
    passed = sum(1 for _, ok in trial.checks if ok)
    lines.append(f"  checks: {passed} of {len(trial.checks)} as expected")
    if trial.skipped:
        lines.append(f"  not measured because of model errors: {len(trial.skipped)}")
    lines.append(f"  model calls: {len(trial.recorder.calls)}, wall time: {seconds:.0f} s")
    return lines


def run(
    model: object,
    suite: str,
    out: object,
    executor: object = None,
    pause: float = 0.0,
    sleep=time.sleep,
    verbose=False,
    only: list | None = None,
) -> Trial:
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        trial = Trial(model, Path(folder), out, executor, pause, sleep)
        trial.verbose = verbose
        try:
            if suite in ("scenarios", "all"):
                run_scenarios(trial)
            if suite in ("recipes", "all"):
                run_recipes(trial, only)
        except QuotaSpent:
            out("stopped early: the daily quota is used up; try again after the quota resets")
    for line in summary(trial, time.perf_counter() - started):
        out(line)
    return trial


def load_settings(path: Path) -> str:
    from dotenv import dotenv_values, load_dotenv

    in_file = bool(dotenv_values(path).get("GEMINI_MODEL"))
    load_dotenv(path, override=True)
    if in_file:
        return "from .env"
    return "from the environment" if os.environ.get("GEMINI_MODEL") else "default"


def main() -> int:
    from text2part.agent.gemini import from_env

    parser = argparse.ArgumentParser(description="Run the text2part agent against Gemini and report what happened.")
    parser.add_argument("--suite", choices=("scenarios", "recipes", "all"), default="scenarios")
    parser.add_argument("--pause", type=float, default=0.0, help="seconds to wait between model calls")
    parser.add_argument("--verbose", action="store_true", help="print the spec and program of parts that failed")
    parser.add_argument("--only", nargs="+", choices=sorted(RECIPES), help="run only these recipes, for example P7")
    args = parser.parse_args()
    source = load_settings(ROOT / ".env")
    try:
        model = from_env(os.environ)
    except ModelError as failure:
        print(failure.message)
        return 2
    print("text2part agent trial")
    print(f"model: {model.model} ({source}), suite: {args.suite}, pause: {args.pause} s")
    print(f"python {platform.python_version()} on {platform.system()}, {datetime.now(UTC):%Y-%m-%d %H:%M} UTC")
    failures = []

    def work() -> None:
        try:
            run(model, args.suite, print, pause=args.pause, verbose=args.verbose, only=args.only)
        except BaseException as failure:
            failures.append(failure)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    try:
        while worker.is_alive():
            worker.join(0.2)
    except KeyboardInterrupt:
        print("stopped by the user")
        return 130
    if failures:
        raise failures[0]
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
