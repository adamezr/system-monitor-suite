#!/usr/bin/env python3
"""
io_monitor.py — Disk I/O monitor for RHEL 8
============================================

Metrics collected
-----------------
  read_mb_s  / write_mb_s  : Throughput per disk since last sample interval.
                              psutil's disk_io_counters() returns cumulative
                              bytes since boot — we subtract two readings
                              taken `interval` seconds apart to get a rate.

  read_iops  / write_iops  : I/O operations per second.
                              Throughput can look fine while IOPS is maxed
                              (lots of tiny random reads).  SSDs handle
                              ~100K IOPS; spinning disks ~150-300 IOPS.

  busy_pct               : Percentage of the interval the disk was busy
                           (from io_time delta).  This is the disk equivalent
                           of CPU utilisation — the real saturation metric.

Why two-sample delta approach?
-------------------------------
  psutil only gives cumulative counters (like /proc/diskstats).  To get a
  rate we must snapshot → sleep → snapshot → subtract.  The interval
  default of 2 seconds is long enough to smooth noise but short enough
  to catch a throughput spike.

Why these thresholds?
---------------------
  Throughput WARNING  ≥ 150 MB/s : Approaches the sequential read limit of
                                    many SATA SSDs (~500 MB/s) and cloud block
                                    volumes (~125–250 MB/s on gp2/gp3).
  Throughput CRITICAL ≥ 300 MB/s : Likely saturating most cloud block volumes.
  Busy WARNING        ≥ 70%      : I/O wait will become visible in load average.
  Busy CRITICAL       ≥ 90%      : Disk is a bottleneck; latency will spike.

Real-world failure scenarios
-----------------------------
  1. Backup job hammering the same disk the DB is on
  2. Log rotation with synchronous writes filling write cache
  3. Slow disk (bad sectors) causing I/O retries and high busy%
  4. NFS mount gone stale — processes block in D state, busy% climbs
  5. Container ephemeral storage (overlay2) causing I/O amplification
"""

import argparse
import logging
import socket
import sys
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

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
class DiskIoResult:
    """Per-physical-disk I/O metrics for one sample interval."""
    device:       str
    read_mb_s:    float
    write_mb_s:   float
    read_iops:    float
    write_iops:   float
    busy_pct:     float        # 0–100; derived from io_time delta
    throughput_status: Status = Status.OK
    busy_status:       Status = Status.OK

    @property
    def status(self) -> Status:
        return max(self.throughput_status, self.busy_status)


@dataclass
class IoSummary(BaseSummary):
    disks:          List[DiskIoResult] = field(default_factory=list)
    interval_secs:  float = 2.0

    @property
    def overall_status(self) -> ExitCode:
        if not self.disks:
            return ExitCode.UNKNOWN
        return ExitCode(int(max(d.status for d in self.disks)))

    def has_alerts(self) -> bool:
        return self.overall_status != ExitCode.OK

    @property
    def alert_disks(self) -> List[DiskIoResult]:
        return [d for d in self.disks if d.status != Status.OK]


# =============================================================================
# COLLECTOR
# =============================================================================

class IoCollector:

    # Exclude virtual/loop devices and partition entries — we want physical disks.
    # Adjust this set if your environment uses nvme, vd*, or xvd* naming.
    SKIP_PREFIXES = ("loop", "ram", "sr", "fd")

    def __init__(
        self,
        throughput_warn_mb: float = 150.0,
        throughput_crit_mb: float = 300.0,
        busy_warn_pct:      float = 70.0,
        busy_crit_pct:      float = 90.0,
        interval:           float = 2.0,
    ):
        validate_thresholds(throughput_warn_mb, throughput_crit_mb, "I/O throughput")
        validate_thresholds(busy_warn_pct,      busy_crit_pct,      "I/O busy")
        self.tput_warn  = throughput_warn_mb
        self.tput_crit  = throughput_crit_mb
        self.busy_warn  = busy_warn_pct
        self.busy_crit  = busy_crit_pct
        self.interval   = interval

    def _skip(self, dev: str) -> bool:
        return any(dev.startswith(p) for p in self.SKIP_PREFIXES)

    def _evaluate_tput(self, mb_s: float) -> Status:
        if mb_s >= self.tput_crit: return Status.CRITICAL
        if mb_s >= self.tput_warn: return Status.WARNING
        return Status.OK

    def _evaluate_busy(self, pct: float) -> Status:
        if pct >= self.busy_crit: return Status.CRITICAL
        if pct >= self.busy_warn: return Status.WARNING
        return Status.OK

    def collect(self) -> IoSummary:
        summary = IoSummary(interval_secs=self.interval)

        try:
            before = psutil.disk_io_counters(perdisk=True)
            time.sleep(self.interval)
            after  = psutil.disk_io_counters(perdisk=True)
        except Exception as e:
            summary.errors.append(f"disk_io_counters failed: {e}")
            return summary

        for dev, a in after.items():
            if self._skip(dev):
                continue
            b = before.get(dev)
            if b is None:
                continue   # device appeared mid-interval (unlikely but safe)

            dt = self.interval   # seconds elapsed

            read_mb_s  = round((a.read_bytes  - b.read_bytes)  / 1024**2 / dt, 2)
            write_mb_s = round((a.write_bytes - b.write_bytes) / 1024**2 / dt, 2)
            read_iops  = round((a.read_count  - b.read_count)  / dt, 1)
            write_iops = round((a.write_count - b.write_count) / dt, 1)

            # io_time is cumulative milliseconds spent doing I/O.
            # busy_pct = (delta_io_ms / (interval_s * 1000)) * 100
            io_ms      = a.read_time + a.write_time - b.read_time - b.write_time
            busy_pct   = round(min(io_ms / (dt * 1000) * 100, 100.0), 1)

            total_mb_s = read_mb_s + write_mb_s
            summary.disks.append(DiskIoResult(
                device            = dev,
                read_mb_s         = read_mb_s,
                write_mb_s        = write_mb_s,
                read_iops         = read_iops,
                write_iops        = write_iops,
                busy_pct          = busy_pct,
                throughput_status = self._evaluate_tput(total_mb_s),
                busy_status       = self._evaluate_busy(busy_pct),
            ))

        if not summary.disks:
            summary.errors.append("No physical disks found after filtering.")

        return summary


# =============================================================================
# REPORTER
# =============================================================================

class IoReporter(BaseReporter):

    def report(self, summary: IoSummary) -> None:
        self.section(f"Disk I/O Monitor — {summary.hostname}")
        logging.info(
            "  Interval  : %.1fs  |  Devices: %d",
            summary.interval_secs, len(summary.disks),
        )

        header = (
            f"  {'DEVICE':<10}  {'READ MB/s':>10}  {'WRITE MB/s':>11}  "
            f"{'R IOPS':>7}  {'W IOPS':>7}  {'BUSY%':>6}  STATUS"
        )
        logging.info(header)
        logging.info("  " + "-" * 68)

        for d in summary.disks:
            msg = (
                f"  {d.device:<10}  {d.read_mb_s:>10.2f}  {d.write_mb_s:>11.2f}  "
                f"{d.read_iops:>7.1f}  {d.write_iops:>7.1f}  "
                f"{d.busy_pct:>5.1f}%  [{d.status.name}]"
            )
            logging.log(self._log_level(d.status), msg)

        for err in summary.errors:
            logging.error("  Error     : %s", err)

        self.summary_footer(summary)

    def build_alert_body(self, summary: IoSummary,
                         tput_warn: float, tput_crit: float,
                         busy_warn: float, busy_crit: float) -> str:
        rows = "\n".join(
            f"  {d.device:<10}  R:{d.read_mb_s:>7.2f} MB/s  "
            f"W:{d.write_mb_s:>7.2f} MB/s  "
            f"Busy:{d.busy_pct:>5.1f}%  [{d.status.name}]"
            for d in summary.alert_disks
        )
        return (
            f"Disk I/O Alert\n"
            f"Host        : {summary.hostname}\n"
            f"Time        : {summary.timestamp}\n"
            f"Overall     : {summary.overall_status.name}\n"
            f"Interval    : {summary.interval_secs}s\n"
            f"Thresholds  : Throughput WARNING>={tput_warn} MB/s  "
            f"CRITICAL>={tput_crit} MB/s\n"
            f"              Busy WARNING>={busy_warn}%  "
            f"CRITICAL>={busy_crit}%\n\n"
            f"Affected disks:\n{rows}\n"
        )


# =============================================================================
# CLI
# =============================================================================

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Disk I/O monitor for RHEL 8.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--tput-warn",  type=float, default=150.0, help="Throughput warning MB/s")
    p.add_argument("--tput-crit",  type=float, default=300.0, help="Throughput critical MB/s")
    p.add_argument("--busy-warn",  type=float, default=70.0,  help="Busy%% warning")
    p.add_argument("--busy-crit",  type=float, default=90.0,  help="Busy%% critical")
    p.add_argument("--interval",   type=float, default=2.0,   help="Sample interval seconds")
    p.add_argument("--log",        default="/var/log/io_monitor.log")
    p.add_argument("--no-color",   action="store_true")
    p.add_argument("--smtp-host",  default="localhost")
    p.add_argument("--smtp-port",  type=int, default=25)
    p.add_argument("--mail-from",  default=f"io-monitor@{socket.getfqdn()}")
    p.add_argument("--mail-to",    nargs="+", default=[])
    p.add_argument("--no-email",   action="store_true")
    return p.parse_args()


def main() -> int:
    args     = parse_args()
    colors   = Colors(enabled=not args.no_color)
    reporter = IoReporter(log_file=args.log, colors=colors)

    try:
        collector = IoCollector(args.tput_warn, args.tput_crit,
                                args.busy_warn, args.busy_crit,
                                args.interval)
        summary   = collector.collect()
    except ValueError as e:
        logging.error("Fatal: %s", e)
        return ExitCode.UNKNOWN

    reporter.report(summary)

    if not args.no_email and args.mail_to and summary.has_alerts():
        prefix  = "[CRITICAL]" if summary.overall_status == ExitCode.CRITICAL else "[WARNING]"
        subject = f"{prefix} Disk I/O alert on {summary.hostname}"
        SmtpAlerter(args.smtp_host, args.smtp_port,
                    args.mail_from, args.mail_to).send(
            subject,
            reporter.build_alert_body(summary, args.tput_warn, args.tput_crit,
                                      args.busy_warn, args.busy_crit)
        )

    return int(summary.overall_status)


if __name__ == "__main__":
    sys.exit(main())
