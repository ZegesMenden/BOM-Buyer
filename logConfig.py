"""Central logging configuration.

Goal: write *maximum verbosity* logs to a file for the whole program, including:
- Loguru logs from our modules
- stdlib `logging` logs from third-party libs (DigiKey SDK, urllib3, etc.)
- optionally stdout/stderr (captures noisy `print()` output from SDKs)

Environment variables:
- `BOM_ORDERER_LOG_FILE` (default: bom-orderer.log)
- `BOM_ORDERER_CONSOLE_LEVEL` (default: INFO)
- `BOM_ORDERER_FILE_LEVEL` (default: TRACE)
- `BOM_ORDERER_CAPTURE_STDIO` (default: 1)
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Optional

from loguru import logger


class _InterceptHandler(logging.Handler):
    """Route stdlib logging records into Loguru."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = logger.level(record.levelname).name
        except Exception:
            level = record.levelno

        frame = logging.currentframe()
        depth = 2
        while frame and frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back
            depth += 1

        logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())


class _StreamToLoguru:
    """Tee stdout/stderr: forward to original stream and also log to file."""

    def __init__(self, original_stream, level: str, prefix: str):
        self._original = original_stream
        self._level = level
        self._prefix = prefix
        self._buffer = ""

    def write(self, message: str) -> int:
        if not isinstance(message, str):
            message = str(message)

        # Always write through (so behavior stays the same)
        written = self._original.write(message)

        # Buffer and log complete lines
        self._buffer += message
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            line = line.rstrip("\r")
            if line.strip():
                logger.log(self._level, f"{self._prefix}{line}")

        return written

    def flush(self) -> None:
        if self._buffer.strip():
            logger.log(self._level, f"{self._prefix}{self._buffer.rstrip()}" )
        self._buffer = ""
        self._original.flush()

    def isatty(self) -> bool:  # pragma: no cover
        return bool(getattr(self._original, "isatty", lambda: False)())


def configure_logging(
    log_file: Optional[str] = None,
    console_level: Optional[str] = None,
    file_level: Optional[str] = None,
    capture_stdio: Optional[bool] = None,
) -> str:
    """Configure logging sinks and return the resolved log file path."""

    resolved_log_file = log_file or os.getenv("BOM_ORDERER_LOG_FILE", "bom-orderer.log")
    resolved_console_level = (console_level or os.getenv("BOM_ORDERER_CONSOLE_LEVEL", "INFO")).upper()
    resolved_file_level = (file_level or os.getenv("BOM_ORDERER_FILE_LEVEL", "TRACE")).upper()

    if capture_stdio is None:
        capture_stdio = os.getenv("BOM_ORDERER_CAPTURE_STDIO", "1").strip() not in {"0", "false", "False", "no", "NO"}

    # Keep references to original streams so Loguru sinks don't recurse.
    original_stdout = sys.stdout
    original_stderr = sys.stderr

    # Reset Loguru config and add sinks.
    logger.remove()
    logger.add(
        original_stderr,
        level=resolved_console_level,
        backtrace=True,
        diagnose=True,
        enqueue=True,
        colorize=True,
    )
    logger.add(
        resolved_log_file,
        level=resolved_file_level,
        backtrace=True,
        diagnose=True,
        enqueue=True,
        rotation="10 MB",
        retention="14 days",
        compression="zip",
        encoding="utf-8",
    )

    # Route stdlib logging into Loguru.
    logging.basicConfig(handlers=[_InterceptHandler()], level=logging.DEBUG, force=True)

    # Crank up verbosity for common noisy libraries.
    for name in [
        "digikey",
        "urllib3",
        "requests",
        "httpx",
        "charset_normalizer",
    ]:
        logging.getLogger(name).setLevel(logging.DEBUG)
        logging.getLogger(name).propagate = True

    # Optionally capture print() output from SDKs etc.
    if capture_stdio:
        sys.stdout = _StreamToLoguru(original_stdout, level="DEBUG", prefix="[STDOUT] ")
        sys.stderr = _StreamToLoguru(original_stderr, level="ERROR", prefix="[STDERR] ")

    logger.debug(
        "Logging configured (file='{}', file_level={}, console_level={}, capture_stdio={})",
        resolved_log_file,
        resolved_file_level,
        resolved_console_level,
        capture_stdio,
    )

    return resolved_log_file
