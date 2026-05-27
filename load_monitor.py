#!/usr/bin/env python3
"""
load_monitor.py — System load average monitor for RHEL 8
=========================================================

Metrics collected
-----------------
  load_1  : 1-minute load average.
            The most reactive metric — catches spikes instantly.
            Noisy on its own; must be read alongside load_15.

  load_5  : 5-minute load average.
            The operational heartbeat.  This is what most SRE runbooks
            reference for "is the system under load?".

  load_15 : 15-minute load average.
            Structural load trend.  If load_15 is climbing while load_1
            is already elevated, the problem is not a blip.

  cpu_saturation : load_1 / cpu_count.
            The normalised saturation ratio.  Raw load numbers are
            meaningless without knowing the core count — a load of 8.0
            is fine on a 32-core host and catastrophic on a 2-core VM.
            saturation > 1.0 means the run queue is longer than the CPU
            can drain in one scheduling cycle.

  trend   : Whether load is rising (load_1 > load_15), stable, or falling.
            Rising trend + high load = escalating problem.
            Rising trend + moderate load = worth watching.

Why normalise by CPU count?
---------------------------
  RHEL 8 systems range from 2-vCPU cloud VMs to 256-core bare metal.
  Hardcoded load thresholds would be wrong on both.  Normalising gives
  a universal rule: saturation > 0.7 = WARNING, > 1.0 = CRITICAL.

Why these thresholds?
---------------------
  Saturation WARNING  ≥ 0.70 : Run queue is 70% of capacity.  Scheduling
                                latency becomes measurable.
  Saturation CRITICAL ≥ 1.00 : More runnable tasks than CPUs.  Context
                                switching overhead increases sharply here.

Real-world failure scenarios
-----------------------------
  1. Compile job + production traffic on same box (load_1 spikes, load_15 stable)
  2. Memory thrashing → excessive kernel paging → D-state processes raise load
  3. NFS server unavailable → clients block in D-state → load climbs silently
  4. cron storm — 50 jobs fire simultaneously at :00 (load_1 spike, load_5 normal)
  5. Gradual memory leak → increasing swap → load_15 climbs over hours

The load_1 vs load_15 divergence is often more informative than the
absolute numbers — a sudden spike in load_1 with stable load_15 is a
short burst; load_1 ≈ load_5 ≈ load_15 all elevated means sustained load.
"""

import argparse
import logging
import os
import socket
import sys
from dataclasses import dataclass
from typing import Tuple

try:
    import psutil
except ImportError:
    print("ERROR: psutil required.  Run: pip install psutil", file=sys.stderr)
    sys.exit(3)

from utils.base import (BaseSummary, BaseReporter, Colors,
                        ExitCode, Status, validate_thresholds)
from alerts.smtp_alerter import SmtpAlerter


# =============================================================================
# DATA MODELS
# =============================================================================

@dataclass
class LoadSummary(BaseSummary):
    load_1:          float = 0.0
    load_5:          float = 0.0
    load_15:         float = 0.0
    cpu_count:       int   = 1
    sat_1:           float = 0.0   # load_1  / cpu_count
    sat_5:           float = 0.0   # load_5  / cpu_count
    sat_15:          float = 0.0   # load_15 / cpu_count
    trend:           str   = "stable"   # rising | falling | stable
    status_1:        Status = Status.OK
    status_5:        Status = Status.OK
    status_15:       Status = Status.OK

    @property
    def overall_status(self) -> ExitCode:
        worst = max(self.status_1, self.status_5, self.status_15)
        return ExitCode(int(worst))

    def has_alerts(self) -> bool:
        return self.overall_status != ExitCode.OK


# =============================================================================
# COLLECTOR
# =============================================================================

class LoadCollector:

    def __init__(
        self,
        sat_warn: float = 0.70,
        sat_crit: float = 1.00,
    ):
        validate_thresholds(sat_warn, sat_crit, "load saturation")
        self.sat_warn = sat_warn
        self.sat_crit = sat_crit

    def _evaluate(self, saturation: float) -> Status:
        if saturation >= self.sat_crit: return Status.CRITICAL
        if saturation >= self.sat_warn: return Status.WARNING
        return Status.OK

    def _trend(self, load_1: float, load_15: float) -> str:
        """
        Compare the 1-minute and 15-minute averages to determine direction.
        A 10% difference threshold avoids flipping on minor noise.
        """
        if load_15 == 0:
            return "stable"
        ratio = load_1 / load_15
        if ratio > 1.10:
            return "rising"
        if ratio < 0.90:
            return "falling"
        return "stable"

    def collect(self) -> LoadSummary:
        summary = LoadSummary()

        try:
            # os.getloadavg() reads /proc/loadavg — always available on Linux
            load_1, load_5, load_15 = os.getloadavg()
        except OSError as e:
            summary.errors.append(f"getloadavg failed: {e}")
            return summary

        cpu_count = psutil.cpu_count(logical=True) or 1

        summary.load_1    = round(load_1,  2)
        summary.load_5    = round(load_5,  2)
        summary.load_15   = round(load_15, 2)
        summary.cpu_count = cpu_count
        summary.sat_1     = round(load_1  / cpu_count, 3)
        summary.sat_5     = round(load_5  / cpu_count, 3)
        summary.sat_15    = round(load_15 / cpu_count, 3)
        summary.trend     = self._trend(load_1, load_15)
        summary.status_1  = self._evaluate(summary.sat_1)
        summary.status_5  = self._evaluate(summary.sat_5)
        summary.status_15 = self._evaluate(summary.sat_15)

        return summary


# =============================================================================
# REPORTER
# =============================================================================

class LoadReporter(BaseReporter):

    TREND_SYMBOLS = {"rising": "↑", "falling": "↓", "stable": "→"}

    def report(self, summary: LoadSummary) -> None:
        self.section(f"Load Monitor — {summary.hostname}")

        logging.info("  CPUs      : %d logical", summary.cpu_count)
        logging.info(
            "  Load avg  : 1m=%.2f  5m=%.2f  15m=%.2f  trend=%s %s",
            summary.load_1, summary.load_5, summary.load_15,
            summary.trend, self.TREND_SYMBOLS.get(summary.trend, ""),
        )

        # Saturation rows — the normalised, actionable numbers
        for label, sat, status in [
            ("Sat  1m", summary.sat_1,  summary.status_1),
            ("Sat  5m", summary.sat_5,  summary.status_5),
            ("Sat 15m", summary.sat_15, summary.status_15),
        ]:
            logging.log(
                self._log_level(status),
                "  %-9s : %.3f  (%.0f%% of capacity)  [%s]",
                label, sat, sat * 100, status.name,
            )

        # Contextual guidance for the on-call engineer
        if summary.trend == "rising" and summary.overall_status != ExitCode.OK:
            logging.warning(
                "  Trend     : load is RISING — check cpu_monitor and process_monitor"
            )
        if summary.status_15 == Status.CRITICAL:
            logging.critical(
                "  Sustained : 15-minute saturation is CRITICAL — "
                "this is not a transient spike"
            )

        for err in summary.errors:
            logging.error("  Error     : %s", err)

        self.summary_footer(summary)

    def build_alert_body(self, summary: LoadSummary,
                         sat_warn: float, sat_crit: float) -> str:
        return (
            f"System Load Alert\n"
            f"Host        : {summary.hostname}\n"
            f"Time        : {summary.timestamp}\n"
            f"Overall     : {summary.overall_status.name}\n"
            f"Load avg    : 1m={summary.load_1}  5m={summary.load_5}  "
            f"15m={summary.load_15}\n"
            f"CPU count   : {summary.cpu_count}\n"
            f"Saturation  : 1m={summary.sat_1:.3f}  5m={summary.sat_5:.3f}  "
            f"15m={summary.sat_15:.3f}\n"
            f"Trend       : {summary.trend}\n"
            f"Thresholds  : WARNING>={sat_warn}  CRITICAL>={sat_crit}\n\n"
            f"Saturation > 1.0 means more runnable tasks than CPUs.\n"
            f"Cross-check: cpu_monitor.py  process_monitor.py  io_monitor.py\n"
        )


# =============================================================================
# CLI
# =============================================================================

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="System load average monitor for RHEL 8.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--sat-warn",  type=float, default=0.70, help="Saturation warning  (load/cpu)")
    p.add_argument("--sat-crit",  type=float, default=1.00, help="Saturation critical (load/cpu)")
    p.add_argument("--log",       default="/var/log/load_monitor.log")
    p.add_argument("--no-color",  action="store_true")
    p.add_argument("--smtp-host", default="localhost")
    p.add_argument("--smtp-port", type=int, default=25)
    p.add_argument("--mail-from", default=f"load-monitor@{socket.getfqdn()}")
    p.add_argument("--mail-to",   nargs="+", default=[])
    p.add_argument("--no-email",  action="store_true")
    return p.parse_args()


def main() -> int:
    args     = parse_args()
    colors   = Colors(enabled=not args.no_color)
    reporter = LoadReporter(log_file=args.log, colors=colors)

    try:
        collector = LoadCollector(args.sat_warn, args.sat_crit)
        summary   = collector.collect()
    except ValueError as e:
        logging.error("Fatal: %s", e)
        return ExitCode.UNKNOWN

    reporter.report(summary)

    if not args.no_email and args.mail_to and summary.has_alerts():
        prefix  = "[CRITICAL]" if summary.overall_status == ExitCode.CRITICAL else "[WARNING]"
        subject = (f"{prefix} Load alert on {summary.hostname} — "
                   f"1m={summary.load_1} 5m={summary.load_5} "
                   f"15m={summary.load_15} trend={summary.trend}")
        SmtpAlerter(args.smtp_host, args.smtp_port,
                    args.mail_from, args.mail_to).send(
            subject, reporter.build_alert_body(summary, args.sat_warn, args.sat_crit)
        )

    return int(summary.overall_status)


if __name__ == "__main__":
    sys.exit(main())
