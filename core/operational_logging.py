"""Queued operational logging, separate from LLM payloads and telemetry."""

import logging
import queue
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from pathlib import Path

from core.audit_redaction import RedactingFormatter, register_secret


def configure_logging(logs_dir: Path, secrets=()) -> QueueListener:
    for secret in secrets:
        register_secret(secret)
    logs_dir.mkdir(parents=True, exist_ok=True)
    formatter = RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file_handler = RotatingFileHandler(
        logs_dir / "app.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8",
    )
    console = logging.StreamHandler()
    for handler in (file_handler, console):
        handler.setFormatter(formatter)
    messages = queue.SimpleQueue()
    queued = QueueHandler(messages)
    queued.setFormatter(RedactingFormatter("%(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[queued], force=True)
    listener = QueueListener(messages, file_handler, console, respect_handler_level=True)
    listener.start()
    return listener
