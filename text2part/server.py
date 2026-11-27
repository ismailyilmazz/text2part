import sqlite3
from collections.abc import Mapping
from pathlib import Path

import gradio as gr
from langgraph.checkpoint.sqlite import SqliteSaver

from text2part.agent.gemini import from_env
from text2part.agent.graph import Agent, build_graph
from text2part.agent.models import ModelError
from text2part.agent.service import Service

WORKERS = 2
QUEUE = 16


class MissingModel:
    def __init__(self, failure: ModelError):
        self.code = failure.code
        self.message = failure.message

    def __repr__(self) -> str:
        return "MissingModel()"

    def generate(self, task: str, prompt: str, max_new_tokens: int) -> object:
        raise ModelError(self.code, self.message)


def model_from_env(environ: Mapping) -> object:
    try:
        return from_env(environ)
    except ModelError as failure:
        return MissingModel(failure)


def build_service(model: object, database: Path, executor: object = None) -> Service:
    connection = sqlite3.connect(str(database), check_same_thread=False)
    agent = Agent(model) if executor is None else Agent(model, executor)
    return Service(build_graph(agent, SqliteSaver(connection)))


def add_endpoints(service: Service) -> None:
    def message(payload: dict) -> dict:
        return service.message(payload)

    def approve(payload: dict) -> dict:
        return service.approve(payload)

    gr.api(message, api_name="message", concurrency_limit=WORKERS, concurrency_id="agent")
    gr.api(approve, api_name="approve", concurrency_limit=WORKERS, concurrency_id="agent")


def create_app(service: Service) -> gr.Blocks:
    with gr.Blocks(title="text2part", analytics_enabled=False) as app:
        gr.Markdown("text2part backend")
        add_endpoints(service)
    return app.queue(max_size=QUEUE)
