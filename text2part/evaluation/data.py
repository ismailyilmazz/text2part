import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

STATUS = {"complete": "VALID", "needs_question": "NEEDS_ANSWER", "invalid": "INVALID", "unsupported": "UNSUPPORTED"}


@dataclass(frozen=True)
class Case:
    id: str
    category: str
    persona: str
    text: str
    gold: dict
    follow_up: str = ""
    follow_up_gold: dict | None = None


def normalized(path: Path) -> bytes:
    return path.read_bytes().replace(b"\r\n", b"\n")


def data_version(folder: Path) -> str:
    digest = hashlib.sha256(normalized(folder / "inputs.jsonl") + b"\0" + normalized(folder / "gold.json"))
    return f"{folder.name}:{digest.hexdigest()[:12]}"


def load_cases(folder: Path) -> list:
    rows = [json.loads(line) for line in normalized(folder / "inputs.jsonl").decode("utf-8").splitlines() if line]
    gold = json.loads(normalized(folder / "gold.json").decode("utf-8"))
    if [row["id"] for row in rows] != sorted(gold):
        raise ValueError("inputs.jsonl and gold.json do not list the same cases")
    cases = []
    for row in rows:
        answer = gold[row["id"]]
        if answer["status"] != STATUS[row["category"]]:
            raise ValueError(f"{row['id']}: the answer status does not match the category")
        cases.append(
            Case(
                id=row["id"],
                category=row["category"],
                persona=row["persona"],
                text=row["text"],
                gold=answer,
                follow_up=row["follow_up"],
                follow_up_gold=answer.get("follow_up"),
            )
        )
    return cases
