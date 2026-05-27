#!/usr/bin/env python3
"""
cpu_monitor.py — CPU usage monitor for RHEL 8
==============================================

Metrics collected
-----------------
  total_pct   : System-wide CPU utilisation averaged across all cores.
                This is the headline number — what `top` shows in the %Cpu line.

  per_core    : Per-logical-CPU utilisation.
                A beefy 32-core box can show 5% total while one core is at 100%
                (single-threaded bottleneck).  Per-core data catches that.

  sustained   : Whether total CPU has been above warn/crit for N consecutive
                samples (default: 3 × 1-second intervals).
                A 1-second spike at 99% is normal (package install, compile).
                Sustained 90%+ for 3+ seconds means something real is wrong.

Why these thresholds?
---------------------
  WARNING  ≥ 75% : On a general-purpose Linux server, sustained usage above
                   75% starts to cause scheduling latency.  Applications begin
                   to feel slow before they actually fail.

  CRITICAL ≥ 90% : Above 90% the kernel's run queue grows faster than it drains.
                   Response times become unpredictable; OOM risk increases if
                   memory pressure is also present.

Real-world failure scenarios
-----------------------------
  1. Runaway process (fork bomb, infinite loop, stuck Java GC)
  2. Crypto-miner after a compromise
  3. Log rotation / cron spike — usually short; sustained check filters this out
  4. Kernel soft lockup — one core pinned at 100%, rest idle

Usage:
    python3 cpu_monitor.py
    python3 cpu_monitor.py --warn 70 --crit 85 --samples 5
    python3 cpu_monitor.py --smtp-host mail.corp.com --mail-to ops@corp.com
"""

import argparse
import logging
import socket
import sys
import time
from dataclasses import dataclass, field
from typing import List, Optional

try:
    import psutil
except ImportError:
    print("ERROR: psutil is required. Run: pip install psutil", file=sys.stderr)
    sys.exit(3)

# Shared primitives — same patterns as disk_monitor.py
from utils.base import (BaseSummary, BaseReporter, Colors,
                        ExitCode, Status, validate_thresholds)
from alerts.smtp_alerter import SmtpAlerter


# =============================================================================
# DATA MODELS
# =============================================================================

@dataclass
class CoreResult:
    """Per-logical-CPU sample."""
    core_id:   int
    usage_pct: float
    status:    Status = Status.OK


@dataclass
class CpuSummary(BaseSummary):
    """
    Aggregated result for one CPU monitoring run.

    sustained_breach tracks how many consecutive samples exceeded the
    threshold — this is what distinguishes a real alert from a blip.
    """
    total_pct:        float = 0.0
    per_core:         List[CoreResult] = field(default_factory=list)
    core_count:       int = 0
    sustained_breach: int = 0          # consecutive samples above threshold
    samples_taken:    int = 0
    status:           Status = Status.OK

    @property
    def overall_status(self) -> ExitCode:
        return self.status.exit_code()

    @property
    def alert_cores(self) -> List[CoreResult]:
        return [c for c in self.per_core if c.status != Status.OK]


# =============================================================================
# COLLECTOR
# =============================================================================

class CpuCollector:
    """
    Collects CPU metrics.

    Takes `samples` readings spaced `interval` seconds apart and returns
    the average.  psutil's cpu_percent() needs an interval or a prior call
    to initialise its counter — we always use interval-based sampling.

    Why average multiple samples?
      A single 1-second sample can be thrown off by the monitoring script
      itself starting up.  Three samples give a stable baseline reading
      in under 5 seconds.
    """

    def __init__(
        self,
        warn_threshold: float = 75.0,
        crit_threshold: float = 90.0,
        samples: int = 3,
        interval: float = 1.0,
    ):
        validate_thresholds(warn_threshold, crit_threshold, "CPU")
        self.warn = warn_threshold
        self.crit = crit_threshold
        self.samples  = samples
        self.interval = interval

    def _evaluate(self, pct: float) -> Status:
        if pct >= self.crit:
            return Status.CRITICAL
        if pct >= self.warn:
            return Status.WARNING
        return Status.OK

    def collect(self) -> CpuSummary:
        summary = CpuSummary(core_count=psutil.cpu_count(logical=True))

        total_samples:      List[float] = []
        per_core_samples:   List[List[float]] = []

        for i in range(self.samples):
            # interval=self.interval blocks for that many seconds per call —
            # this is the correct way to measure CPU; never use interval=0.
            total = psutil.cpu_percent(interval=self.interval)
            cores = psutil.cpu_percent(interval=None, percpu=True)  # non-blocking after first call

            total_samples.append(total)
            if not per_core_samples:
                per_core_samples = [[c] for c in cores]
            else:
                for j, c in enumerate(cores):
                    per_core_samples[j].append(c)

            # Track how many consecutive samples breach the critical threshold
            if total >= self.crit:
                summary.sustained_breach += 1

        summary.samples_taken = self.samples
        summary.total_pct     = round(sum(total_samples) / len(total_samples), 1)
        summary.status        = self._evaluate(summary.total_pct)

        # Build per-core results from averaged samples
        for core_id, samples in enumerate(per_core_samples):
            avg = round(sum(samples) / len(samples), 1)
            summary.per_core.append(CoreResult(
                core_id   = core_id,
                usage_pct = avg,
                status    = self._evaluate(avg),
            ))

        return summary


# =============================================================================
# REPORTER
# =============================================================================

class CpuReporter(BaseReporter):
    """Formats and logs CPU results to terminal and log file."""

    def report(self, summary: CpuSummary) -> None:
        self.section(f"CPU Monitor — {summary.hostname}")

        # Headline metric
        color = self._color_for_status(summary.status)
        label = summary.status.name
        line  = (
            f"  Total CPU : {summary.total_pct:>5.1f}%  [{label}]"
            f"  ({summary.samples_taken} samples, "
            f"{summary.core_count} logical CPUs)"
        )
        logging.log(self._log_level(summary.status), line)

        # Per-core breakdown — only print non-OK cores at INFO; all at DEBUG
        if summary.per_core:
            logging.info("  Per-core  :")
            for core in summary.per_core:
                bar   = self._usage_bar(core.usage_pct)
                clabel = core.status.name if core.status != Status.OK else "ok"
                msg   = f"    Core {core.core_id:>2} : {core.usage_pct:>5.1f}%  {bar}  [{clabel}]"
                logging.log(self._log_level(core.status), msg)

        # Sustained breach warning
        if summary.sustained_breach >= summary.samples_taken:
            logging.warning(
                "  Sustained : CPU above critical threshold for all %d samples",
                summary.sustained_breach,
            )

        if summary.errors:
            for err in summary.errors:
                logging.error("  Error     : %s", err)

        self.summary_footer(summary)

    @staticmethod
    def _usage_bar(pct: float, width: int = 20) -> str:
        """ASCII progress bar — purely cosmetic but very scannable."""
        filled = int(pct / 100 * width)
        return "[" + "█" * filled + "░" * (width - filled) + "]"

    def build_alert_body(self, summary: CpuSummary,
                         warn: float, crit: float) -> str:
        rows = "\n".join(
            f"  Core {c.core_id:>2}  {c.usage_pct:>5.1f}%  [{c.status.name}]"
            for c in summary.alert_cores
        )
        return (
            f"CPU Monitor Alert\n"
            f"Host      : {summary.hostname}\n"
            f"Time      : {summary.timestamp}\n"
            f"Overall   : {summary.overall_status.name}\n"
            f"Total CPU : {summary.total_pct}%\n"
            f"Thresholds: WARNING>={warn}%  CRITICAL>={crit}%\n"
            f"Samples   : {summary.samples_taken}\n"
            f"Sustained : {summary.sustained_breach} sample(s) above critical\n"
            f"\nAffected cores:\n{rows if rows else '  (none — total threshold breached)'}\n"
        )


# =============================================================================
# CLI
# =============================================================================

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="CPU usage monitor for RHEL 8.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--warn",      type=float, default=75.0, help="Warning threshold %%")
    p.add_argument("--crit",      type=float, default=90.0, help="Critical threshold %%")
    p.add_argument("--samples",   type=int,   default=3,    help="Number of samples to average")
    p.add_argument("--interval",  type=float, default=1.0,  help="Seconds between samples")
    p.add_argument("--log",       default="/var/log/cpu_monitor.log", help="Log file")
    p.add_argument("--no-color",  action="store_true")
    p.add_argument("--smtp-host", default="localhost")
    p.add_argument("--smtp-port", type=int, default=25)
    p.add_argument("--mail-from", default=f"cpu-monitor@{socket.getfqdn()}")
    p.add_argument("--mail-to",   nargs="+", default=[])
    p.add_argument("--no-email",  action="store_true")
    return p.parse_args()


def main() -> int:
    args     = parse_args()
    colors   = Colors(enabled=not args.no_color)
    reporter = CpuReporter(log_file=args.log, colors=colors)

    try:
        collector = CpuCollector(args.warn, args.crit, args.samples, args.interval)
        summary   = collector.collect()
    except (ValueError, RuntimeError) as e:
        logging.error("Fatal: %s", e)
        return ExitCode.UNKNOWN

    reporter.report(summary)

    if not args.no_email and args.mail_to and summary.has_alerts():
        prefix  = "[CRITICAL]" if summary.overall_status == ExitCode.CRITICAL else "[WARNING]"
        subject = f"{prefix} CPU alert on {summary.hostname} — {summary.total_pct}% usage"
        SmtpAlerter(args.smtp_host, args.smtp_port,
                    args.mail_from, args.mail_to).send(
            subject, reporter.build_alert_body(summary, args.warn, args.crit)
        )

    return int(summary.overall_status)


if __name__ == "__main__":
    sys.exit(main())
