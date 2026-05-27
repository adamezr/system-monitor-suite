"""
utils/base.py — Shared primitives for the system-monitor-suite
==============================================================
Every monitor in this suite inherits from these base classes and uses
these enums/helpers. Centralising them here means a threshold change,
a new exit code, or a color tweak propagates everywhere automatically.

Engineering rationale:
  - BaseMonitor enforces a common run() → CheckSummary contract so the
    top-level runner (run_all.py) can treat every monitor identically.
  - BaseSummary carries the hostname/timestamp stamped once at collection
    time, not at report time, which matters when a run takes several seconds.
  - BaseReporter owns the logging setup; duplicating that in five files
    would guarantee divergence.
"""

import logging
import os
import socket
import sys
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum
from typing import List, Optional


# =============================================================================
# EXIT CODES  (Nagios/monitoring-system compatible)
# =============================================================================
class ExitCode(IntEnum):
    OK      = 0
    WARNING = 1
    CRITICAL= 2
    UNKNOWN = 3


# =============================================================================
# ANSI TERMINAL COLORS
# Disabled automatically when stdout is not a TTY (cron, pipes, CI).
# =============================================================================
class Colors:
    RESET  = "\033[0m"
    GREEN  = "\033[0;32m"
    YELLOW = "\033[1;33m"
    RED    = "\033[0;31m"
    CYAN   = "\033[0;36m"
    BOLD   = "\033[1m"
    DIM    = "\033[2m"

    def __init__(self, enabled: bool = True):
        self.enabled = enabled and sys.stdout.isatty()

    def colorize(self, text: str, *codes: str) -> str:
        if not self.enabled:
            return text
        return "".join(codes) + text + self.RESET

    def ok(self, t: str)       -> str: return self.colorize(t, self.GREEN)
    def warn(self, t: str)     -> str: return self.colorize(t, self.YELLOW)
    def critical(self, t: str) -> str: return self.colorize(t, self.RED, self.BOLD)
    def info(self, t: str)     -> str: return self.colorize(t, self.CYAN)
    def dim(self, t: str)      -> str: return self.colorize(t, self.DIM)


# =============================================================================
# STATUS ENUM  — per-metric health state
# Using IntEnum lets max(statuses) give the worst-case in one expression.
# =============================================================================
class Status(IntEnum):
    OK       = 0
    WARNING  = 1
    CRITICAL = 2

    def exit_code(self) -> ExitCode:
        return ExitCode(int(self))


# =============================================================================
# BASE SUMMARY DATACLASS
# All per-monitor summaries extend this so the runner can handle them
# generically (log hostname, timestamp, overall status).
# =============================================================================
@dataclass
class BaseSummary:
    hostname:  str = field(default_factory=socket.getfqdn)
    timestamp: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    errors:    List[str] = field(default_factory=list)

    @property
    def overall_status(self) -> ExitCode:
        raise NotImplementedError

    def has_alerts(self) -> bool:
        return self.overall_status != ExitCode.OK


# =============================================================================
# THRESHOLD VALIDATOR
# Shared helper so every monitor can reuse the same guard logic and
# produce the same error message format.
# =============================================================================
def validate_thresholds(warn: float, crit: float, name: str = "threshold") -> None:
    if not (0 < warn < crit):
        raise ValueError(
            f"Invalid {name} thresholds: warn={warn}, crit={crit}. "
            "warn must be > 0 and < crit."
        )


# =============================================================================
# BASE REPORTER
# Sets up dual-handler logging (file + stdout) once.
# Each monitor's Reporter subclass calls super().__init__() and then
# only needs to implement report_result() and report_summary().
# =============================================================================
class BaseReporter:

    def __init__(self, log_file: str, colors: Colors):
        self.colors   = colors
        self.log_file = log_file
        self._setup_logging(log_file)

    def _setup_logging(self, log_file: str) -> None:
        log_dir = os.path.dirname(log_file)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)

        fmt = logging.Formatter(
            "[%(asctime)s] [%(levelname)-8s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        # Avoid adding duplicate handlers if multiple monitors share a process
        root = logging.getLogger()
        if root.handlers:
            root.handlers.clear()

        fh = logging.FileHandler(log_file)
        sh = logging.StreamHandler(sys.stdout)
        fh.setFormatter(fmt)
        sh.setFormatter(fmt)
        root.setLevel(logging.INFO)
        root.addHandler(fh)
        root.addHandler(sh)

    def _log_level(self, status: Status) -> int:
        return {
            Status.OK:       logging.INFO,
            Status.WARNING:  logging.WARNING,
            Status.CRITICAL: logging.CRITICAL,
        }[status]

    def _color_for_status(self, status: Status) -> str:
        return {
            Status.OK:       Colors.GREEN,
            Status.WARNING:  Colors.YELLOW,
            Status.CRITICAL: Colors.RED + Colors.BOLD,
        }[status]

    def section(self, title: str) -> None:
        sep = "─" * 60
        logging.info(sep)
        logging.info("  %s", title.upper())
        logging.info(sep)

    def summary_footer(self, summary: BaseSummary) -> None:
        sep = "─" * 60
        logging.info(sep)
        logging.info(
            "Overall: %-8s | Host: %s | %s",
            summary.overall_status.name,
            summary.hostname,
            summary.timestamp,
        )
        logging.info(sep)
