"""Redact credentials before they reach any logging destination."""

import hashlib
import logging
import re
import threading


_secrets: set[str] = set()
_lock = threading.Lock()
_key_pattern = re.compile(r"sk-or-[A-Za-z0-9_-]+", re.IGNORECASE)
_auth_pattern = re.compile(r"(authorization[\"']?\s*[:=]\s*[\"']?)([^\r\n,}\"']+)", re.IGNORECASE)
_bearer_pattern = re.compile(r"\bBearer\s+\S+", re.IGNORECASE)
_sensitive_fields = {
    "authorization", "proxy-authorization", "api_key", "apikey", "access_token",
    "refresh_token", "cookie", "set-cookie", "discord_token", "openrouter_api_key",
}


def register_secret(secret: str | None) -> None:
    if secret:
        with _lock:
            _secrets.add(secret)


def key_fingerprint(secret: str | None) -> str | None:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16] if secret else None


def redact_text(text: str) -> str:
    with _lock:
        secrets = sorted(_secrets, key=len, reverse=True)
    for secret in secrets:
        text = text.replace(secret, "[REDACTED]")
    text = _key_pattern.sub("[REDACTED]", text)
    text = _auth_pattern.sub(r"\1[REDACTED]", text)
    return _bearer_pattern.sub("Bearer [REDACTED]", text)


def redact(value):
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {
            redact_text(str(key)): "[REDACTED]" if str(key).casefold() in _sensitive_fields else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))
