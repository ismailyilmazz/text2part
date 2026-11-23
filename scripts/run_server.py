import argparse
import os
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

from text2part.agent.gemini import from_env
from text2part.agent.models import ModelError
from text2part.server import build_service, create_app

ROOT = Path(__file__).resolve().parent.parent
DATABASE = ROOT / ".state" / "agent.sqlite"


def load_settings(path: Path) -> str:
    in_file = bool(dotenv_values(path).get("GEMINI_MODEL"))
    load_dotenv(path, override=True)
    if in_file:
        return "from .env"
    return "from the environment" if os.environ.get("GEMINI_MODEL") else "default"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the text2part backend on this computer with Gemini.")
    parser.add_argument("--port", type=int, default=7860)
    args = parser.parse_args()
    source = load_settings(ROOT / ".env")
    try:
        model = from_env(os.environ)
    except ModelError as failure:
        print(failure.message)
        return 2
    DATABASE.parent.mkdir(exist_ok=True)
    print(f"model: {model.model} ({source}), state: {DATABASE}")
    create_app(build_service(model, DATABASE)).launch(server_name="127.0.0.1", server_port=args.port, share=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
