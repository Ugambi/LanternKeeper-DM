"""Desktop session models."""

from dataclasses import dataclass

from core.gamestate import Entity, Scene

__all__ = ["Entity", "Scene", "TokenTelemetry"]


@dataclass
class TokenTelemetry:
    calls: int = 0
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
