"""Logs legíveis no terminal e estruturados (JSON) em arquivo com rotação."""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import UTC
from logging.handlers import RotatingFileHandler
from pathlib import Path

from rich.console import Console
from rich.text import Text

from noc_automation.clock import Clock
from noc_automation.config import Settings

DRY_RUN = 25
logging.addLevelName(DRY_RUN, "DRY-RUN")

ROOT = "noc_automation"
_CONTEXT_FIELDS = ("event", "cycle_id", "incident_id", "host", "site", "client", "decision")
_STYLES = {
    "DEBUG": "dim",
    "INFO": "green",
    "DRY-RUN": "magenta",
    "WARNING": "yellow",
    "ERROR": "bold red",
    "CRITICAL": "bold red",
}

_AUTH_HEADER = re.compile(r"(?i)\b(authorization\"?\s*[=:]\s*)[^\r\n]+")
_SECRET = re.compile(
    r"(?i)\b((?:password|passwd|senha|secret|token|api[_-]?key)\"?\s*[=:]\s*)[^\s,;]+"
)
_URL_CREDENTIALS = re.compile(r"(://[^/\s:@]+:)[^@\s/]+@")
_LONG_DIGITS = re.compile(r"\+?\d{10,}")


def mask_contact(value: str) -> str:
    """Mantém só os quatro últimos dígitos de um telefone ou identificador de grupo."""
    digits = re.sub(r"\D", "", value)
    return f"***{digits[-4:]}" if len(digits) >= 4 else "***"


def redact(text: str) -> str:
    text = _AUTH_HEADER.sub(r"\1***", text)
    text = _SECRET.sub(r"\1***", text)
    text = _URL_CREDENTIALS.sub(r"\1***@", text)
    return _LONG_DIGITS.sub(lambda m: mask_contact(m[0]), text)


class TerminalHandler(logging.Handler):
    """``[14:30:00] [INFO] mensagem``, usando a hora do relógio da aplicação."""

    def __init__(self, clock: Clock, settings: Settings, console: Console) -> None:
        super().__init__(getattr(logging, settings.log_level))
        self.clock, self.tz, self.console = clock, settings.tz, console

    def emit(self, record: logging.LogRecord) -> None:
        try:
            now = self.clock.now().astimezone(self.tz)
            line = Text(f"[{now:%H:%M:%S}] ")
            line.append(f"[{record.levelname}]", style=_STYLES.get(record.levelname, ""))
            line.append(" " + redact(record.getMessage()))
            if record.exc_info:
                line.append("\n" + redact(logging.Formatter().formatException(record.exc_info)))
            self.console.print(line, soft_wrap=True)
        except Exception:
            self.handleError(record)


class JsonFormatter(logging.Formatter):
    def __init__(self, clock: Clock, *, simulated: bool = True) -> None:
        super().__init__()
        self.clock, self.simulated = clock, simulated

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.clock.now().astimezone(UTC).isoformat(timespec="seconds"),
            "level": record.levelname,
            "message": redact(record.getMessage()),
            "simulated": self.simulated,
        }
        for field in _CONTEXT_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info:
            payload["exception"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def make_console(**kwargs) -> Console:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    return Console(highlight=False, **kwargs)


def setup_logging(
    settings: Settings,
    clock: Clock,
    *,
    console: Console | None,
    filename: str | None,
    simulated: bool = True,
) -> None:
    """Configura os handlers. ``console=None`` silencia o terminal."""
    logger = logging.getLogger(ROOT)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    if console is not None:
        logger.addHandler(TerminalHandler(clock, settings, console))
    if filename is not None:
        Path(settings.log_dir).mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            Path(settings.log_dir) / filename,
            maxBytes=settings.log_max_bytes,
            backupCount=settings.log_backup_count,
            encoding="utf-8",
            delay=True,
        )
        # O arquivo recebe tudo, inclusive as decisões repetidas a cada ciclo (DEBUG).
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(JsonFormatter(clock, simulated=simulated))
        logger.addHandler(file_handler)
