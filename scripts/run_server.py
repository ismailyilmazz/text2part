import argparse
import os
from pathlib import Path

from dotenv import load_dotenv

from text2part.agent.gemini import from_env
from text2part.agent.models import ModelError
from text2part.server import build_service, create_app

ROOT = Path(__file__).resolve().parent.parent
DATABASE = ROOT / ".state" / "agent.sqlite"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the text2part backend on this computer with Gemini.")
    parser.add_argument("--port", type=int, default=7860)
    args = parser.parse_args()
    load_dotenv(ROOT / ".env")
    try:
        model = from_env(os.environ)
    except ModelError as failure:
        print(failure.message)
        return 2
    DATABASE.parent.mkdir(exist_ok=True)
    print(f"model: {model.model}, state: {DATABASE}")
    create_app(build_service(model, DATABASE)).launch(server_name="127.0.0.1", server_port=args.port, share=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
