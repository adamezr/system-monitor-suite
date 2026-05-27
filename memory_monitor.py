#!/usr/bin/env python3
"""
memory_monitor.py — Memory and swap monitor for RHEL 8
=======================================================

Metrics collected
-----------------
  ram_used_pct  : Percentage of total RAM in use.
                  Uses psutil's "available" memory, not "free" — available
                  includes reclaimable page cache, which is the correct
                  measure of real memory pressure on Linux.

  swap_used_pct : Percentage of swap space in use.
                  Swap usage on its own is not alarming; what matters is
                  whether the system is ACTIVELY swapping (swap_in/out > 0).
                  We report both.

  swap_activity : Cumulative swap-in/out since boot (pages/sec requires two
                  samples; we report the raw counters and flag if non-zero).

  available_gb  : Absolute available RAM in GB.
                  A system could be at 85% RAM usage but still have 32 GB
                  free on a 256 GB host — fine.  Always report the absolute
                  number alongside the percentage.

Why these thresholds?
---------------------
  RAM WARNING  ≥ 80% : At 80%, most workloads still run fine but the kernel
                       starts aggressive page reclamation.  Worth knowing.
  RAM CRITICAL ≥ 92% : Above 92%, OOM killer becomes likely on the next
                       memory spike.  On RHEL 8 with overcommit, this can
                       kill critical processes without warning.
  SWAP WARNING ≥ 40% : Any significant swap usage on a server means RAM is
                       not sized correctly or there is a memory leak.
  SWAP CRITICAL≥ 80% : Heavy swap means the system is likely thrashing.
                       I/O wait will also be elevated; cross-check io_monitor.

Real-world failure scenarios
-----------------------------
  1. Memory leak in application (Java heap, Python cache, C++ allocator)
  2. tmpfs (/dev/shm, /run) filling from a runaway process
  3. Huge pages misconfiguration stealing RAM from the OS
  4. Container memory limits not set — process grows unbounded
  5. Kernel slab cache growth (check /proc/slabinfo if RAM looks full but
     no process claims it)
"""

import argparse
import logging
import socket
import sys
from dataclasses import dataclass, field
from typing import Optional

try:
    import psutil
except ImportError:
    print("ERROR: psutil required. Run: pip install psutil", file=sys.stderr)
    sys.exit(3)

from utils.base import (BaseSummary, BaseReporter, Colors,
                        ExitCode, Status, validate_thresholds)
from alerts.smtp_alerter import SmtpAlerter


# =============================================================================
# DATA MODELS
# =============================================================================

@dataclass
class MemorySummary(BaseSummary):
    # RAM
    ram_total_gb:   float = 0.0
    ram_used_gb:    float = 0.0
    ram_avail_gb:   float = 0.0
    ram_used_pct:   float = 0.0
    ram_status:     Status = Status.OK

    # Swap
    swap_total_gb:  float = 0.0
    swap_used_gb:   float = 0.0
    swap_used_pct:  float = 0.0
    swap_status:    Status = Status.OK

    # Swap I/O activity since boot (non-zero means the OS is swapping)
    swap_in_mb:     float = 0.0   # total MB swapped in since boot
    swap_out_mb:    float = 0.0   # total MB swapped out since boot
    swap_active:    bool  = False  # True if any swap I/O has occurred

    @property
    def overall_status(self) -> ExitCode:
        worst = max(self.ram_status, self.swap_status)
        return ExitCode(int(worst))

    def has_alerts(self) -> bool:
        return self.overall_status != ExitCode.OK


# =============================================================================
# COLLECTOR
# =============================================================================

class MemoryCollector:

    def __init__(
        self,
        ram_warn:  float = 80.0,
        ram_crit:  float = 92.0,
        swap_warn: float = 40.0,
        swap_crit: float = 80.0,
    ):
        validate_thresholds(ram_warn,  ram_crit,  "RAM")
        validate_thresholds(swap_warn, swap_crit, "swap")
        self.ram_warn  = ram_warn
        self.ram_crit  = ram_crit
        self.swap_warn = swap_warn
        self.swap_crit = swap_crit

    def _evaluate(self, pct: float, warn: float, crit: float) -> Status:
        if pct >= crit:
            return Status.CRITICAL
        if pct >= warn:
            return Status.WARNING
        return Status.OK

    def collect(self) -> MemorySummary:
        summary = MemorySummary()

        try:
            vm = psutil.virtual_memory()
            # psutil.virtual_memory().available is what the kernel reports as
            # "available without swapping" — the right number to alert on.
            summary.ram_total_gb = round(vm.total     / 1024**3, 2)
            summary.ram_used_gb  = round(vm.used      / 1024**3, 2)
            summary.ram_avail_gb = round(vm.available / 1024**3, 2)
            # Use available-based percentage, not vm.percent (which excludes cache)
            summary.ram_used_pct = round((1 - vm.available / vm.total) * 100, 1)
            summary.ram_status   = self._evaluate(
                summary.ram_used_pct, self.ram_warn, self.ram_crit
            )
        except Exception as e:
            summary.errors.append(f"RAM collection failed: {e}")

        try:
            sw = psutil.swap_memory()
            summary.swap_total_gb = round(sw.total / 1024**3, 2)
            summary.swap_used_gb  = round(sw.used  / 1024**3, 2)
            summary.swap_used_pct = round(sw.percent, 1)
            summary.swap_in_mb    = round(sw.sin  / 1024**2, 1)
            summary.swap_out_mb   = round(sw.sout / 1024**2, 1)
            summary.swap_active   = (sw.sin > 0 or sw.sout > 0)

            # Only evaluate swap if swap is configured (total > 0)
            if sw.total > 0:
                summary.swap_status = self._evaluate(
                    summary.swap_used_pct, self.swap_warn, self.swap_crit
                )
        except Exception as e:
            summary.errors.append(f"Swap collection failed: {e}")

        return summary


# =============================================================================
# REPORTER
# =============================================================================

class MemoryReporter(BaseReporter):

    def report(self, summary: MemorySummary) -> None:
        self.section(f"Memory Monitor — {summary.hostname}")

        # RAM row
        ram_label = summary.ram_status.name
        logging.log(
            self._log_level(summary.ram_status),
            "  RAM       : %5.1f%% used  [%s]  "
            "%s GB used / %s GB total / %s GB available",
            summary.ram_used_pct, ram_label,
            summary.ram_used_gb, summary.ram_total_gb, summary.ram_avail_gb,
        )

        # Swap row
        if summary.swap_total_gb > 0:
            sw_label = summary.swap_status.name
            logging.log(
                self._log_level(summary.swap_status),
                "  Swap      : %5.1f%% used  [%s]  "
                "%s GB used / %s GB total",
                summary.swap_used_pct, sw_label,
                summary.swap_used_gb, summary.swap_total_gb,
            )
            if summary.swap_active:
                logging.warning(
                    "  Swap I/O  : ACTIVE  in=%s MB  out=%s MB  "
                    "(system is swapping — investigate memory pressure)",
                    summary.swap_in_mb, summary.swap_out_mb,
                )
            else:
                logging.info(
                    "  Swap I/O  : idle  (no swap activity since boot)"
                )
        else:
            logging.info("  Swap      : not configured")

        for err in summary.errors:
            logging.error("  Error     : %s", err)

        self.summary_footer(summary)

    def build_alert_body(self, summary: MemorySummary,
                         ram_warn: float, ram_crit: float,
                         swap_warn: float, swap_crit: float) -> str:
        swap_line = (
            f"Swap Used : {summary.swap_used_pct}%  "
            f"({summary.swap_used_gb}/{summary.swap_total_gb} GB)  "
            f"[{summary.swap_status.name}]\n"
            f"Swap I/O  : {'ACTIVE' if summary.swap_active else 'idle'}  "
            f"in={summary.swap_in_mb} MB  out={summary.swap_out_mb} MB\n"
        ) if summary.swap_total_gb > 0 else "Swap      : not configured\n"

        return (
            f"Memory Monitor Alert\n"
            f"Host      : {summary.hostname}\n"
            f"Time      : {summary.timestamp}\n"
            f"Overall   : {summary.overall_status.name}\n"
            f"RAM Used  : {summary.ram_used_pct}%  "
            f"({summary.ram_used_gb}/{summary.ram_total_gb} GB)  "
            f"[{summary.ram_status.name}]\n"
            f"RAM Avail : {summary.ram_avail_gb} GB\n"
            f"{swap_line}"
            f"Thresholds: RAM WARNING>={ram_warn}%  CRITICAL>={ram_crit}%  "
            f"Swap WARNING>={swap_warn}%  CRITICAL>={swap_crit}%\n"
        )


# =============================================================================
# CLI
# =============================================================================

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Memory and swap monitor for RHEL 8.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--ram-warn",  type=float, default=80.0)
    p.add_argument("--ram-crit",  type=float, default=92.0)
    p.add_argument("--swap-warn", type=float, default=40.0)
    p.add_argument("--swap-crit", type=float, default=80.0)
    p.add_argument("--log",       default="/var/log/memory_monitor.log")
    p.add_argument("--no-color",  action="store_true")
    p.add_argument("--smtp-host", default="localhost")
    p.add_argument("--smtp-port", type=int, default=25)
    p.add_argument("--mail-from", default=f"memory-monitor@{socket.getfqdn()}")
    p.add_argument("--mail-to",   nargs="+", default=[])
    p.add_argument("--no-email",  action="store_true")
    return p.parse_args()


def main() -> int:
    args     = parse_args()
    colors   = Colors(enabled=not args.no_color)
    reporter = MemoryReporter(log_file=args.log, colors=colors)

    try:
        collector = MemoryCollector(args.ram_warn, args.ram_crit,
                                    args.swap_warn, args.swap_crit)
        summary   = collector.collect()
    except ValueError as e:
        logging.error("Fatal: %s", e)
        return ExitCode.UNKNOWN

    reporter.report(summary)

    if not args.no_email and args.mail_to and summary.has_alerts():
        prefix  = "[CRITICAL]" if summary.overall_status == ExitCode.CRITICAL else "[WARNING]"
        subject = (f"{prefix} Memory alert on {summary.hostname} — "
                   f"RAM {summary.ram_used_pct}%  Swap {summary.swap_used_pct}%")
        SmtpAlerter(args.smtp_host, args.smtp_port,
                    args.mail_from, args.mail_to).send(
            subject,
            reporter.build_alert_body(summary, args.ram_warn, args.ram_crit,
                                      args.swap_warn, args.swap_crit)
        )

    return int(summary.overall_status)


if __name__ == "__main__":
    sys.exit(main())
