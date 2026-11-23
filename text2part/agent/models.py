import time
from dataclasses import dataclass, field

TASKS = ("SPEC", "EDIT", "CODE", "REPAIR")


class ModelError(Exception):
    def __init__(self, code: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after = retry_after


@dataclass(frozen=True)
class Generation:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0


@dataclass
class ScriptedModel:
    replies: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)

    def generate(self, task: str, prompt: str, max_new_tokens: int) -> Generation:
        started = time.perf_counter()
        self.calls.append((task, prompt))
        queue = self.replies.get(task) or []
        if not queue:
            raise ModelError("model_error", f"no scripted reply left for {task}")
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        text = reply(prompt) if callable(reply) else reply
        return Generation(text, len(prompt.split()), len(text.split()), time.perf_counter() - started)

    def count(self, task: str | None = None) -> int:
        return sum(1 for name, _ in self.calls if task is None or name == task)
