"""
log.py — Structured logging for aimandshoot.

Sets up a rotating file logger alongside the existing Rich terminal output.
Log files live in ~/.config/aimandshoot/logs/ so they persist across
project directories and survive session resets.

Usage in any module:
    from .log import get_logger
    log = get_logger(__name__)
    log.info("Turn %d starting", turn)
    log.error("Router error: %s", e)

The logger is a no-op until setup_logging() is called from cli.main().
This prevents test pollution and import-time side effects.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# Module-level logger (safe to import before setup_logging is called)
# ---------------------------------------------------------------------------

def get_logger(name: str) -> logging.Logger:
    """Return a logger namespaced under 'aimandshoot'."""
    if not name.startswith("aimandshoot"):
        name = f"aimandshoot.{name}"
    return logging.getLogger(name)


# ---------------------------------------------------------------------------
# One-time setup — called from cli.main()
# ---------------------------------------------------------------------------

_log_dir: Optional[Path] = None


def setup_logging(
    level: str = "INFO",
    log_dir: Optional[Path] = None,
    max_bytes: int = 5 * 1024 * 1024,  # 5 MB
    backup_count: int = 3,
) -> Path:
    """
    Configure the aimandshoot logger with a rotating file handler.

    Args:
        level:        Log level string (DEBUG, INFO, WARNING, ERROR).
        log_dir:      Directory for log files. Defaults to
                      ~/.config/aimandshoot/logs/.
        max_bytes:    Rotate when file exceeds this size.
        backup_count: Number of rotated files to keep.

    Returns:
        Path to the active log file.
    """
    global _log_dir

    if log_dir is None:
        log_dir = Path.home() / ".config" / "aimandshoot" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    _log_dir = log_dir

    log_file = log_dir / "aimandshoot.log"

    root_logger = logging.getLogger("aimandshoot")
    root_logger.setLevel(getattr(logging, level.upper(), logging.INFO))

    # Avoid duplicate handlers if setup_logging is called more than once
    if root_logger.handlers:
        return log_file

    fmt = logging.Formatter(
        fmt="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    # Rotating file handler
    fh = logging.handlers.RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    root_logger.addHandler(fh)

    # Stderr handler for WARNING+ so critical errors still surface even
    # when the TUI is not running (e.g. in CI or piped output)
    sh = logging.StreamHandler(sys.stderr)
    sh.setLevel(logging.WARNING)
    sh.setFormatter(fmt)
    root_logger.addHandler(sh)

    root_logger.info("Logging initialised — file: %s  level: %s", log_file, level)
    return log_file


def get_log_dir() -> Optional[Path]:
    """Return the log directory, or None if setup_logging has not been called."""
    return _log_dir
