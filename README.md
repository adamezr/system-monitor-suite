# system-monitor-suite

A lightweight, production-grade infrastructure monitoring suite for RHEL 8
Linux servers, written in Python 3.11 with no dependencies beyond `psutil`.

Built for platform and infrastructure engineering teams who want
monitoring tooling they can own, modify, and integrate without
standing up a full observability stack.

---

## Monitors

| Module | What it checks | Key metrics |
|---|---|---|
| `cpu_monitor.py` | CPU utilisation | Total %, per-core %, sustained breach |
| `memory_monitor.py` | RAM & swap | Available RAM, swap %, swap I/O activity |
| `io_monitor.py` | Disk I/O | Read/write MB/s, IOPS, disk busy % |
| `process_monitor.py` | Process health | Top CPU/mem procs, zombies, D-state |
| `load_monitor.py` | System load | Load averages, saturation ratio, trend |

All five follow the same architecture: **Collector → Summary → Reporter → Alerter**.

---

## Project structure

```
system-monitor-suite/
├── src/
│   ├── cpu_monitor.py        # CPU usage and per-core analysis
│   ├── memory_monitor.py     # RAM and swap monitoring
│   ├── io_monitor.py         # Disk I/O throughput and saturation
│   ├── process_monitor.py    # Process health, zombies, top consumers
│   ├── load_monitor.py       # Load averages and CPU saturation ratio
│   ├── run_all.py            # Suite runner — executes all monitors
│   ├── alerts/
│   │   └── smtp_alerter.py   # Shared plain-text SMTP alerter
│   └── utils/
│       └── base.py           # Shared enums, base classes, Colors
├── examples/
│   ├── sample_output.txt     # Example terminal output
│   └── cron_example.sh       # Ready-to-use cron entries
├── tests/
│   └── (unit tests — see Testing section)
├── requirements.txt
└── README.md
```

---

## Requirements

- Python 3.6+ (tested on 3.11)
- RHEL 8 / CentOS Stream 8 / Rocky Linux 8
- `psutil >= 5.9.0`
- Root or sufficient privilege to read `/proc` and process info

```bash
pip install -r requirements.txt
# or
dnf install python3-psutil   # via EPEL
```

---

## Quick start

```bash
cd src/

# Run a single monitor
python3 cpu_monitor.py
python3 memory_monitor.py
python3 load_monitor.py

# Run the full suite
python3 run_all.py

# Run with custom thresholds
python3 cpu_monitor.py --warn 70 --crit 85

# Run with email alerting
python3 run_all.py \
    --smtp-host mail.company.com \
    --mail-from sysmon@company.com \
    --mail-to ops@company.com sre@company.com

# Skip specific monitors
python3 run_all.py --skip io process

# Run only CPU and memory
python3 run_all.py --only cpu memory
```

---

## Recommended thresholds

### CPU
| Metric | WARNING | CRITICAL | Rationale |
|---|---|---|---|
| Total usage | 75% | 90% | Scheduling latency begins at 75%; OOM risk above 90% |
| Per-core | 80% | 95% | Single-threaded bottleneck detection |
| Sustained samples | 3 | 3 | Filter out momentary spikes |

### Memory
| Metric | WARNING | CRITICAL | Rationale |
|---|---|---|---|
| RAM used | 80% | 92% | OOM killer risk above 92% |
| Swap used | 40% | 80% | Any swap on a server signals undersizing |

### Disk I/O
| Metric | WARNING | CRITICAL | Rationale |
|---|---|---|---|
| Throughput | 150 MB/s | 300 MB/s | Approaches cloud block volume limits |
| Busy % | 70% | 90% | I/O wait becomes visible in load avg at 70% |

### Process
| Metric | WARNING | CRITICAL | Rationale |
|---|---|---|---|
| Zombie count | 10 | 50 | Zombies at 50+ consume PID namespace |
| Process count | 800 | 1500 | Typical idle RHEL 8 server: 100–300 |
| Per-proc CPU | 80% | 95% | Runaway process threshold |

### Load
| Metric | WARNING | CRITICAL | Rationale |
|---|---|---|---|
| Saturation (load/cpu) | 0.70 | 1.00 | >1.0 = more tasks than CPUs |

---

## Exit codes

All monitors return Nagios-compatible exit codes, making them usable
with Nagios, Icinga, Zabbix external checks, and systemd `OnFailure=`.

| Code | Meaning |
|---|---|
| 0 | OK — all metrics within thresholds |
| 1 | WARNING — at least one metric above warning threshold |
| 2 | CRITICAL — at least one metric above critical threshold |
| 3 | UNKNOWN — collection error or script failure |

---

## Email alerting

All monitors use a shared plain-text SMTP alerter (`alerts/smtp_alerter.py`).
Email fires once per run, only when there is at least one alert — never per metric.

```bash
python3 cpu_monitor.py \
    --smtp-host mail.company.com \
    --smtp-port 25 \
    --mail-from disk-alerts@company.com \
    --mail-to ops@company.com

# Disable email for a specific run (useful in testing)
python3 cpu_monitor.py --no-email
```

Email failures are non-fatal — a dead relay never aborts a monitoring run.

---

## Cron integration

```cron
# Run the full suite every 5 minutes
*/5 * * * * cd /opt/system-monitor-suite/src && \
            /usr/bin/python3 run_all.py \
            --smtp-host mail.company.com \
            --mail-to ops@company.com \
            >> /var/log/system_monitor.log 2>&1

# Or run monitors individually with different schedules:
# CPU and load — every minute
* * * * * cd /opt/system-monitor-suite/src && \
          /usr/bin/python3 cpu_monitor.py --no-email >> /var/log/cpu_monitor.log 2>&1

# Disk I/O — every 2 minutes (interval=2s adds sampling time)
*/2 * * * * cd /opt/system-monitor-suite/src && \
            /usr/bin/python3 io_monitor.py >> /var/log/io_monitor.log 2>&1
```

---

## Architecture

Each monitor follows the same three-layer pattern:

```
Collector  →  collects raw metrics from psutil / /proc
    ↓
Summary    →  typed dataclass holding results + overall_status property
    ↓
Reporter   →  formats output to terminal (colored) and log file (plain)
    ↓
Alerter    →  sends plain-text email if summary.has_alerts()
```

Shared primitives (`utils/base.py`):
- `Status(IntEnum)` — OK / WARNING / CRITICAL; `max()` gives worst-case
- `ExitCode(IntEnum)` — Nagios-compatible exit codes
- `Colors` — ANSI helpers; auto-disabled when stdout is not a TTY
- `BaseReporter` — sets up dual-handler logging (file + stdout) once
- `BaseSummary` — hostname, timestamp, errors list
- `validate_thresholds()` — shared threshold guard

---

## Testing

```bash
# Force a WARNING on every filesystem (threshold 1%)
python3 cpu_monitor.py --warn 1 --crit 2 --no-email

# Test SMTP without a real server
python3 -m smtpd -n -c DebuggingServer localhost:1025 &
python3 run_all.py --smtp-host localhost --smtp-port 1025 \
                   --mail-from test@test.com --mail-to you@test.com \
                   --warn 1
```

---

## Future improvements

- **Time-series output** — emit metrics in Prometheus text format for scraping
- **Structured JSON logging** — add `--json` flag for log aggregation pipelines (ELK, Splunk)
- **Baseline learning** — record rolling averages and alert on deviation rather than fixed thresholds
- **systemd integration** — `OnCalendar=` timer unit + `OnFailure=` alert handler
- **Alert deduplication** — state file to suppress repeat alerts until the condition clears
- **Parallel collection** — `concurrent.futures.ThreadPoolExecutor` for faster multi-monitor runs
- **Config file support** — YAML/TOML config instead of CLI args for fleet-wide deployment
- **Slack / PagerDuty webhook** — additional alerter backends alongside SMTP

---

## Acknowledgements

Built as a practical learning project to demonstrate production-grade
Python infrastructure tooling patterns: class-based architecture,
dataclasses, IntEnum, dual-handler logging, argparse, and clean
separation of collection, evaluation, and reporting concerns.
