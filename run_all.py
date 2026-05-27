#!/usr/bin/env python3
"""
run_all.py — Run all monitors in a single pass
===============================================
Executes every monitor sequentially, collects their exit codes, and
exits with the worst-case status across the suite.

This is the entry point for cron and systemd timer integration.

Usage:
    python3 run_all.py
    python3 run_all.py --smtp-host mail.corp.com --mail-to ops@corp.com
    python3 run_all.py --skip io load        # skip specific monitors
    python3 run_all.py --only cpu memory     # run only specific monitors

Cron (every 5 minutes):
    */5 * * * * cd /opt/system-monitor-suite/src && \\
                python3 run_all.py \\
                --smtp-host mail.corp.com \\
                --mail-to ops@corp.com \\
                >> /var/log/system_monitor.log 2>&1
"""

import argparse
import logging
import socket
import sys
from typing import Dict, List

# Local imports — run from src/
from utils.base import Colors, ExitCode
from alerts.smtp_alerter import SmtpAlerter

import cpu_monitor
import memory_monitor
import io_monitor
import process_monitor
import load_monitor


MONITORS = {
    "cpu":     cpu_monitor,
    "memory":  memory_monitor,
    "io":      io_monitor,
    "process": process_monitor,
    "load":    load_monitor,
}


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Run all system monitors in one pass.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--skip",      nargs="+", choices=MONITORS.keys(), default=[],
                   help="Monitors to skip")
    p.add_argument("--only",      nargs="+", choices=MONITORS.keys(), default=[],
                   help="Run only these monitors")
    p.add_argument("--log-dir",   default="/var/log", help="Directory for log files")
    p.add_argument("--no-color",  action="store_true")
    p.add_argument("--smtp-host", default="localhost")
    p.add_argument("--smtp-port", type=int, default=25)
    p.add_argument("--mail-from", default=f"sysmon@{socket.getfqdn()}")
    p.add_argument("--mail-to",   nargs="+", default=[])
    p.add_argument("--no-email",  action="store_true")
    return p.parse_args()


def build_suite_args(args: argparse.Namespace, monitor_name: str) -> List[str]:
    """
    Construct argv for each sub-monitor so they inherit the common
    SMTP / logging settings from the top-level args.
    """
    log_map = {
        "cpu":     "cpu_monitor.log",
        "memory":  "memory_monitor.log",
        "io":      "io_monitor.log",
        "process": "process_monitor.log",
        "load":    "load_monitor.log",
    }
    argv = [
        "--log",       f"{args.log_dir}/{log_map[monitor_name]}",
        "--smtp-host", args.smtp_host,
        "--smtp-port", str(args.smtp_port),
        "--mail-from", args.mail_from,
    ]
    if args.mail_to:
        argv += ["--mail-to"] + args.mail_to
    if args.no_color:
        argv.append("--no-color")
    if args.no_email:
        argv.append("--no-email")
    return argv


def main() -> int:
    args = parse_args()

    active = (
        {k: v for k, v in MONITORS.items() if k in args.only}
        if args.only
        else {k: v for k, v in MONITORS.items() if k not in args.skip}
    )

    sep = "═" * 64
    print(sep)
    print(f"  System Monitor Suite — {socket.getfqdn()}")
    print(f"  Running: {', '.join(active.keys())}")
    print(sep)

    results: Dict[str, int] = {}

    for name, module in active.items():
        print(f"\n{'─'*64}")
        try:
            # Inject shared args into each module's argparse
            sys.argv = [f"{name}_monitor.py"] + build_suite_args(args, name)
            code = module.main()
            results[name] = code
        except SystemExit as e:
            results[name] = int(e.code) if e.code is not None else ExitCode.UNKNOWN
        except Exception as e:
            logging.error("[%s] Unhandled exception: %s", name, e)
            results[name] = ExitCode.UNKNOWN

    # Final summary
    print(f"\n{sep}")
    print("  SUITE SUMMARY")
    print(sep)
    worst = ExitCode.OK
    for name, code in results.items():
        ec    = ExitCode(code) if code in ExitCode._value2member_map_ else ExitCode.UNKNOWN
        worst = max(worst, ec)
        flag  = "✓" if ec == ExitCode.OK else "✗"
        print(f"  {flag}  {name:<10}  {ec.name}")

    print(f"\n  Overall: {worst.name}")
    print(sep)

    # Send a rolled-up alert if anything is not OK
    if not args.no_email and args.mail_to and worst != ExitCode.OK:
        alert_monitors = [n for n, c in results.items() if c != ExitCode.OK]
        prefix  = "[CRITICAL]" if worst == ExitCode.CRITICAL else "[WARNING]"
        subject = (f"{prefix} System Monitor Suite — {socket.getfqdn()} — "
                   f"{len(alert_monitors)} monitor(s) alerting")
        body_rows = "\n".join(
            f"  {n:<10}  {ExitCode(c).name}"
            for n, c in results.items()
        )
        body = (
            f"System Monitor Suite\n"
            f"Host     : {socket.getfqdn()}\n"
            f"Overall  : {worst.name}\n\n"
            f"Results:\n{body_rows}\n\n"
            f"Check individual log files in {args.log_dir}/ for details.\n"
        )
        SmtpAlerter(args.smtp_host, args.smtp_port,
                    args.mail_from, args.mail_to).send(subject, body)

    return int(worst)


if __name__ == "__main__":
    sys.exit(main())
