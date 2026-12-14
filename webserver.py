"""Servidor de estado para Render y UptimeRobot."""
import os
from contextlib import contextmanager
from threading import Thread

from flask import Flask, Response
from waitress import create_server


def create_app(bot):
    app = Flask(__name__)

    @app.get("/")
    def index():
        return Response("Miku", mimetype="text/plain")

    @app.get("/health")
    def health():
        online = bot.is_ready() and not bot.is_closed()
        return Response(
            "online" if online else "offline",
            status=200 if online else 503,
            mimetype="text/plain",
            headers={"Cache-Control": "no-store"},
        )

    return app


@contextmanager
def keep_alive(bot):
    port = int(os.getenv("PORT", "10000"))
    host = "0.0.0.0" if os.getenv("RENDER") else "127.0.0.1"
    server = create_server(create_app(bot), host=host, port=port, threads=2)
    worker = Thread(target=server.run, name="miku-web", daemon=True)
    worker.start()
    try:
        yield server
    finally:
        server.task_dispatcher.shutdown()
        server.close()
        worker.join(timeout=3)
