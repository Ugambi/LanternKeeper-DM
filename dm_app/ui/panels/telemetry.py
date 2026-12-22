"""Per-request model usage."""

from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget


class TelemetryPanel(QWidget):
    def __init__(self):
        super().__init__()
        self.label = QLabel("No model requests yet.")
        self.label.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.addWidget(self.label)

    def refresh(self, telemetry):
        def display(value):
            return str(value) if value is not None else "unavailable"
        self.label.setText(
            f"Last request: {telemetry.calls} call(s)\n"
            f"Prompt: {display(telemetry.prompt_tokens)}\n"
            f"Completion: {display(telemetry.completion_tokens)}\n"
            f"Total: {display(telemetry.total_tokens)}"
        )
