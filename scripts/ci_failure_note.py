import sys
from pathlib import Path

LINES = 60
WIDTH = 300
SKIP = ("Extension modules:",)


def tail(path: Path) -> str:
    if not path.exists():
        return f"{path.name} was not written; an earlier step failed."
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    kept = [line[:WIDTH] for line in lines if not line.startswith(SKIP)]
    return "\n".join(kept[-LINES:])


def annotation(text: str) -> str:
    return "::error title=pytest::" + text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


if __name__ == "__main__":
    print(annotation(tail(Path(sys.argv[1]))))
