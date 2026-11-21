import json
import re

FENCE = r"```[a-zA-Z0-9_-]*[ \t]*\r?\n(.*?)```"
MAX_TEXT = 64 * 1024


def fenced_blocks(text: str) -> list:
    return re.findall(FENCE, text[:MAX_TEXT], re.S)


def extract_json(text: str) -> dict | None:
    text = text[:MAX_TEXT]
    candidates = fenced_blocks(text) + [text]
    for candidate in candidates:
        candidate = candidate.strip()
        start, end = candidate.find("{"), candidate.rfind("}")
        if start < 0 or end <= start:
            continue
        try:
            value = json.loads(candidate[start : end + 1])
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            return value
    return None


def extract_code(text: str) -> str:
    blocks = fenced_blocks(text)
    code = blocks[-1] if blocks else text[:MAX_TEXT]
    return code.strip("\n") + "\n"
