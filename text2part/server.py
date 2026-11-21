import sqlite3
from pathlib import Path

import gradio as gr
from langgraph.checkpoint.sqlite import SqliteSaver

from text2part.agent.graph import Agent, build_graph
from text2part.agent.service import Service

WORKERS = 2
QUEUE = 16


def build_service(model: object, database: Path, executor: object = None) -> Service:
    connection = sqlite3.connect(str(database), check_same_thread=False)
    agent = Agent(model) if executor is None else Agent(model, executor)
    return Service(build_graph(agent, SqliteSaver(connection)))


def create_app(service: Service) -> gr.Blocks:
    def message(payload: dict) -> dict:
        return service.message(payload)

    def approve(payload: dict) -> dict:
        return service.approve(payload)

    with gr.Blocks(title="text2part", analytics_enabled=False) as app:
        gr.Markdown("text2part backend")
        gr.api(message, api_name="message", concurrency_limit=WORKERS, concurrency_id="agent")
        gr.api(approve, api_name="approve", concurrency_limit=WORKERS, concurrency_id="agent")
    return app.queue(max_size=QUEUE)
