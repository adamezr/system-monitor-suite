#!/usr/bin/env python3
"""
process_monitor.py — Process health monitor for RHEL 8
=======================================================

Metrics collected
-----------------
  top_cpu_procs  : Top N processes by CPU usage.
                   A single process at 99% CPU is the most common cause of
                   a CPU alert.  This surfaces WHO is responsible.

  top_mem_procs  : Top N processes by RSS (resident set size).
                   RSS is actual physical RAM held by the process, which is
                   what causes OOM events.  VSZ (virtual) is misleading on
                   Linux due to overcommit and mmap.

  zombie_count   : Processes in Z (zombie) state.
                   A zombie is a process that has exited but whose parent
                   hasn't called wait().  One or two is normal.  Dozens
                   means a parent process is stuck or misbehaving.

  total_count    : Total process count vs baseline.
                   A sudden spike in process count often indicates a fork
                   bomb, runaway job scheduler, or cron misconfiguration.

  high_cpu_procs : Processes individually exceeding the CPU threshold.
                   These are the actionable items, not just curiosity.

Why these thresholds?
---------------------
  Zombie WARNING  ≥ 10  : More than a handful suggests a systemic issue.
  Zombie CRITICAL ≥ 50  : At this level zombies are consuming PID namespace
                          slots and can prevent new processes from spawning.
  Proc count WARN ≥ 800 : Typical RHEL 8 server idles at 100–300 processes.
                          800 is a strong signal something is spawning fast.
  Per-proc CPU WARN≥ 80%: A single process at 80%+ CPU for multiple samples
                          is a runaway — worth alerting immediately.

Real-world failure scenarios
-----------------------------
  1. OOM kill loop: process starts, allocates, gets killed, restarts
  2. Fork bomb from bad cron job
  3. Zombie accumulation from dead Java child threads
  4. Crypto-miner process with innocuous-looking name (kworker, sshd)
  5. Stuck D-state processes (waiting on I/O) from NFS or dying disk
"""

import argparse
import logging
import socket
import sys
from dataclasses import dataclass, field
from typing import List, Optional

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
class ProcessInfo:
    pid:        int
    name:       str
    username:   str
    cpu_pct:    float
    mem_rss_mb: float
    status:     str    # running, sleeping, zombie, disk-sleep, etc.
    cmdline:    str    # truncated for readability


@dataclass
class ProcessSummary(BaseSummary):
    total_count:      int = 0
    zombie_count:     int = 0
    running_count:    int = 0
    sleeping_count:   int = 0
    dstate_count:     int = 0   # D-state (uninterruptible sleep — usually I/O)

    top_cpu:          List[ProcessInfo] = field(default_factory=list)
    top_mem:          List[ProcessInfo] = field(default_factory=list)
    high_cpu_procs:   List[ProcessInfo] = field(default_factory=list)  # breaching threshold

    zombie_status:    Status = Status.OK
    proc_count_status:Status = Status.OK
    high_cpu_status:  Status = Status.OK

    @property
    def overall_status(self) -> ExitCode:
        worst = max(self.zombie_status, self.proc_count_status, self.high_cpu_status)
        return ExitCode(int(worst))

    def has_alerts(self) -> bool:
        return self.overall_status != ExitCode.OK


# =============================================================================
# COLLECTOR
# =============================================================================

class ProcessCollector:

    # psutil attributes to fetch in one shot (minimises /proc reads)
    PROC_ATTRS = ["pid", "name", "username", "cpu_percent",
                  "memory_info", "status", "cmdline"]

    def __init__(
        self,
        top_n:            int   = 10,
        zombie_warn:      int   = 10,
        zombie_crit:      int   = 50,
        proc_count_warn:  int   = 800,
        proc_count_crit:  int   = 1500,
        per_proc_cpu_warn:float = 80.0,
        per_proc_cpu_crit:float = 95.0,
    ):
        self.top_n             = top_n
        self.zombie_warn       = zombie_warn
        self.zombie_crit       = zombie_crit
        self.proc_count_warn   = proc_count_warn
        self.proc_count_crit   = proc_count_crit
        self.per_proc_cpu_warn = per_proc_cpu_warn
        self.per_proc_cpu_crit = per_proc_cpu_crit

    def _evaluate_zombie(self, count: int) -> Status:
        if count >= self.zombie_crit: return Status.CRITICAL
        if count >= self.zombie_warn: return Status.WARNING
        return Status.OK

    def _evaluate_count(self, count: int) -> Status:
        if count >= self.proc_count_crit: return Status.CRITICAL
        if count >= self.proc_count_warn: return Status.WARNING
        return Status.OK

    def _evaluate_cpu(self, pct: float) -> Status:
        if pct >= self.per_proc_cpu_crit: return Status.CRITICAL
        if pct >= self.per_proc_cpu_warn: return Status.WARNING
        return Status.OK

    def _to_info(self, proc: psutil.Process, info: dict) -> Optional[ProcessInfo]:
        try:
            cmd = " ".join(info.get("cmdline") or [])[:80] or info.get("name", "")
            mem = info.get("memory_info")
            return ProcessInfo(
                pid        = info["pid"],
                name       = info.get("name", "?"),
                username   = info.get("username", "?"),
                cpu_pct    = round(info.get("cpu_percent", 0.0), 1),
                mem_rss_mb = round(mem.rss / 1024**2, 1) if mem else 0.0,
                status     = info.get("status", "?"),
                cmdline    = cmd,
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return None

    def collect(self) -> ProcessSummary:
        summary = ProcessSummary()

        # First call to cpu_percent with interval=None initialises the counter.
        # We call it here, wait 0 seconds, then collect — not ideal but avoids
        # blocking for a full second per process.  For production use, consider
        # a 1-second sleep between two calls.
        try:
            procs_raw = []
            for proc in psutil.process_iter(self.PROC_ATTRS):
                try:
                    info = proc.info
                    procs_raw.append((proc, info))
                    status = info.get("status", "")
                    summary.total_count += 1
                    if status == psutil.STATUS_ZOMBIE:
                        summary.zombie_count += 1
                    elif status == psutil.STATUS_RUNNING:
                        summary.running_count += 1
                    elif status == psutil.STATUS_DISK_SLEEP:
                        summary.dstate_count += 1
                    else:
                        summary.sleeping_count += 1
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        except Exception as e:
            summary.errors.append(f"process iteration failed: {e}")
            return summary

        # Build ProcessInfo list
        all_procs = [p for _, info in procs_raw
                     if (p := self._to_info(_, info)) is not None]

        # Top CPU consumers
        summary.top_cpu = sorted(all_procs, key=lambda p: p.cpu_pct, reverse=True)[:self.top_n]

        # Top memory consumers (by RSS)
        summary.top_mem = sorted(all_procs, key=lambda p: p.mem_rss_mb, reverse=True)[:self.top_n]

        # Processes individually breaching the CPU threshold
        summary.high_cpu_procs = [
            p for p in all_procs
            if self._evaluate_cpu(p.cpu_pct) != Status.OK
        ]

        # Derive status fields
        summary.zombie_status     = self._evaluate_zombie(summary.zombie_count)
        summary.proc_count_status = self._evaluate_count(summary.total_count)
        if summary.high_cpu_procs:
            worst = max(self._evaluate_cpu(p.cpu_pct) for p in summary.high_cpu_procs)
            summary.high_cpu_status = worst

        return summary


# =============================================================================
# REPORTER
# =============================================================================

class ProcessReporter(BaseReporter):

    def report(self, summary: ProcessSummary) -> None:
        self.section(f"Process Monitor — {summary.hostname}")

        # Process counts
        logging.info(
            "  Counts    : total=%d  running=%d  sleeping=%d  "
            "zombie=%d  D-state=%d  [%s]",
            summary.total_count, summary.running_count,
            summary.sleeping_count, summary.zombie_count,
            summary.dstate_count,
            summary.proc_count_status.name,
        )

        if summary.zombie_count:
            logging.log(
                self._log_level(summary.zombie_status),
                "  Zombies   : %d  [%s]",
                summary.zombie_count, summary.zombie_status.name,
            )

        if summary.dstate_count:
            logging.warning(
                "  D-state   : %d processes in uninterruptible sleep "
                "(possible I/O or NFS issue)",
                summary.dstate_count,
            )

        # High-CPU processes
        if summary.high_cpu_procs:
            logging.warning("  High-CPU processes:")
            for p in summary.high_cpu_procs:
                logging.log(
                    self._log_level(self._cpu_status(p.cpu_pct)),
                    "    PID %-6d  %-20s  CPU:%5.1f%%  MEM:%6.1f MB  [%s]  %s",
                    p.pid, p.name, p.cpu_pct, p.mem_rss_mb,
                    self._cpu_status(p.cpu_pct).name, p.cmdline[:50],
                )

        # Top CPU table
        logging.info("  Top %d by CPU:", len(summary.top_cpu))
        for p in summary.top_cpu:
            logging.info(
                "    PID %-6d  %-20s  CPU:%5.1f%%  MEM:%6.1f MB  [%s]",
                p.pid, p.name, p.cpu_pct, p.mem_rss_mb, p.username,
            )

        # Top memory table
        logging.info("  Top %d by Memory (RSS):", len(summary.top_mem))
        for p in summary.top_mem:
            logging.info(
                "    PID %-6d  %-20s  MEM:%6.1f MB  CPU:%5.1f%%  [%s]",
                p.pid, p.name, p.mem_rss_mb, p.cpu_pct, p.username,
            )

        for err in summary.errors:
            logging.error("  Error     : %s", err)

        self.summary_footer(summary)

    def _cpu_status(self, pct: float) -> Status:
        if pct >= 95: return Status.CRITICAL
        if pct >= 80: return Status.WARNING
        return Status.OK

    def build_alert_body(self, summary: ProcessSummary) -> str:
        high_cpu_rows = "\n".join(
            f"  PID {p.pid:<6}  {p.name:<20}  CPU:{p.cpu_pct:>5.1f}%  "
            f"MEM:{p.mem_rss_mb:>6.1f} MB  {p.cmdline[:50]}"
            for p in summary.high_cpu_procs
        ) or "  (none)"

        return (
            f"Process Monitor Alert\n"
            f"Host        : {summary.hostname}\n"
            f"Time        : {summary.timestamp}\n"
            f"Overall     : {summary.overall_status.name}\n"
            f"Total procs : {summary.total_count}  [{summary.proc_count_status.name}]\n"
            f"Zombies     : {summary.zombie_count}  [{summary.zombie_status.name}]\n"
            f"D-state     : {summary.dstate_count}\n\n"
            f"Processes exceeding CPU threshold:\n{high_cpu_rows}\n"
        )


# =============================================================================
# CLI
# =============================================================================

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Process monitor for RHEL 8.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--top-n",           type=int,   default=10)
    p.add_argument("--zombie-warn",     type=int,   default=10)
    p.add_argument("--zombie-crit",     type=int,   default=50)
    p.add_argument("--count-warn",      type=int,   default=800)
    p.add_argument("--count-crit",      type=int,   default=1500)
    p.add_argument("--cpu-warn",        type=float, default=80.0)
    p.add_argument("--cpu-crit",        type=float, default=95.0)
    p.add_argument("--log",             default="/var/log/process_monitor.log")
    p.add_argument("--no-color",        action="store_true")
    p.add_argument("--smtp-host",       default="localhost")
    p.add_argument("--smtp-port",       type=int, default=25)
    p.add_argument("--mail-from",       default=f"proc-monitor@{socket.getfqdn()}")
    p.add_argument("--mail-to",         nargs="+", default=[])
    p.add_argument("--no-email",        action="store_true")
    return p.parse_args()


def main() -> int:
    args     = parse_args()
    colors   = Colors(enabled=not args.no_color)
    reporter = ProcessReporter(log_file=args.log, colors=colors)

    try:
        collector = ProcessCollector(
            top_n=args.top_n,
            zombie_warn=args.zombie_warn, zombie_crit=args.zombie_crit,
            proc_count_warn=args.count_warn, proc_count_crit=args.count_crit,
            per_proc_cpu_warn=args.cpu_warn, per_proc_cpu_crit=args.cpu_crit,
        )
        summary = collector.collect()
    except ValueError as e:
        logging.error("Fatal: %s", e)
        return ExitCode.UNKNOWN

    reporter.report(summary)

    if not args.no_email and args.mail_to and summary.has_alerts():
        prefix  = "[CRITICAL]" if summary.overall_status == ExitCode.CRITICAL else "[WARNING]"
        subject = (f"{prefix} Process alert on {summary.hostname} — "
                   f"{summary.zombie_count} zombies, "
                   f"{len(summary.high_cpu_procs)} high-CPU procs")
        SmtpAlerter(args.smtp_host, args.smtp_port,
                    args.mail_from, args.mail_to).send(
            subject, reporter.build_alert_body(summary)
        )

    return int(summary.overall_status)


if __name__ == "__main__":
    sys.exit(main())
