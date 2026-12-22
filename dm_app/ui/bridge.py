"""Run model requests away from the Qt event loop."""

from PySide6.QtCore import QObject, QThread, Signal, Slot
from openai import OpenAI


class StoryWorker(QObject):
    chunk = Signal(str)
    completed = Signal(str)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, engine, action: str, api_key: str, *, command: bool = False):
        super().__init__()
        self.engine = engine
        self.action = action
        self.api_key = api_key
        self.command = command

    @Slot()
    def run(self):
        try:
            with OpenAI(
                api_key=self.api_key, base_url="https://openrouter.ai/api/v1",
                max_retries=0, timeout=60.0,
            ) as client:
                result = (self.engine.model_command(self.action, client, self.chunk.emit) if self.command
                          else self.engine.story(self.action, client, self.chunk.emit))
            self.completed.emit(result)
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        finally:
            self.finished.emit()


class Bridge(QObject):
    chunk = Signal(str)
    completed = Signal(str)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.thread = None
        self.worker = None

    def start(self, engine, action: str, api_key: str, *, command: bool = False):
        if self.thread is not None:
            raise RuntimeError("A story request is already running.")
        self.thread = QThread(self)
        self.worker = StoryWorker(engine, action, api_key, command=command)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.chunk.connect(self.chunk)
        self.worker.completed.connect(self.completed)
        self.worker.failed.connect(self.failed)
        self.worker.finished.connect(self.thread.quit)
        self.thread.finished.connect(self.worker.deleteLater)
        self.thread.finished.connect(self._finish)
        self.thread.finished.connect(self.thread.deleteLater)
        self.thread.start()

    @Slot()
    def _finish(self):
        self.thread.wait()
        self.worker = None
        self.thread = None
        self.finished.emit()
