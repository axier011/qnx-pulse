# qnx-pulse

**A real-time analyzer for QNX 8.0 message passing.** A tiny native agent measures the true round-trip time of
`MsgSend()`/`MsgReply()` with `ClockCycles()` inside a QNX VM, and a Windows-side CLI + web dashboard lets you
*poke the kernel live*: flip the scheduling policy, saturate the CPU, and run a priority-inheritance experiment
while watching the latency distribution react.

> **🔴 Live demo:** <https://qnx-pulse.axiergonzalez.es/> — the deployed dashboard, viewable straight from your
> browser without setting up the local environment (subject to service availability).

## See it without a QNX license

| WCRT certification: `[PASS] CERTIFIED DETERMINISTIC` | `SCHED_FIFO` vs `SCHED_OTHER` on the live dashboard | Native priority inheritance |
|:---:|:---:|:---:|
| ![WCRT certification report: PASS](docs/images/01_wcrt_certification_pass.png) | ![Dashboard comparing SCHED_FIFO and SCHED_OTHER latency under stress](docs/images/02_policy_comparison_dashboard.png) | ![Priority inheritance proof: max 341 us with inheritance vs 36.92 ms without, 108.2x](docs/images/03_priority_inheritance_proof.png) |

```
 Windows host                                     QEMU guest: QNX SDP 8.0 (x86_64)
 ┌──────────────────────────────┐   9090 → 9090   ┌─────────────────────────────────────┐
 │ dashboard/app.py  (Flask)    │◄───────────────►│ pulse_agent  (native C, qcc)        │
 │ cli/qnx_pulse.py             │   2222 → 22     │  server thread   MsgReceive/Reply   │
 │  build · boot · deploy · lab │◄──── SSH ──────►│  prober thread   MsgSend+ClockCycles│
 └──────────────────────────────┘                 │  TCP :9090 JSON · /proc telemetry   │
                                                  └─────────────────────────────────────┘
```

## Native QNX technology on display

| QNX feature | Where it is used |
|---|---|
| `ChannelCreate` / `ConnectAttach` / `MsgSend` / `MsgReceive` / `MsgReply` | the agent's own IPC channel (`pulse_agent.c`) |
| `ClockCycles()` + `SYSPAGE_ENTRY(qtime)->cycles_per_sec` | nanosecond RTT with no syscall |
| `pthread_setschedparam()` `SCHED_FIFO` ⇄ `SCHED_OTHER` | hot-switch the measuring threads (`POLICY`) |
| **Priority inheritance** on message passing, `_NTO_CHF_FIXED_PRIORITY` | `PRIORITY_TEST`: inheritance on vs. off |
| `ThreadCtl(_NTO_TCTL_RUNMASK)` | pin the 3 test threads to one CPU so inversion can really happen |
| `/proc`, `devctl(DCMD_PROC_INFO / _TIDSTATUS / _MAPDEBUG_BASE)`, `/proc/vm/stats` | live process table and memory |
| Syspage (`asinfo`) | total RAM |
| **Resource manager**: `dispatch_create` / `iofunc_func_init` / `resmgr_attach` / `io_read` / `io_write` | the native device node `/dev/qnxpulse` |

## Prerequisites

* Windows 10/11 x86_64 host (the CLI drives the Windows QNX host tools in `host/win64/x86_64`). QNX SDP 8.0.4 supports Windows 10/11; SDP 8.0.5 requires Windows 11.
* A free **QNX Everywhere** non-commercial license: <https://www.qnx.com/products/everywhere/>.
* **QNX SDP 8.0** plus the package **QNX SDP 8.0 Quick Start Target Image for QEMU** (`com.qnx.qnx800.quickstart.qemu`, provides the x86_64 `disk-qemu` image), installed with QNX Software Center (default `C:\qnx800`, or set `QNX_BASE_DIR`).
* **QEMU 10+** (recommended by QNX): `winget install SoftwareFreedomConservancy.QEMU`.
* **Python 3.10+**.

## Quick start

```bash
python -m pip install -r requirements.txt
python cli/qnx_pulse.py doctor          # toolchain / image / QEMU check
python cli/qnx_pulse.py up              # qcc build + boot QNX in QEMU + deploy (agent runs as root via sudo)
python cli/qnx_pulse.py dashboard       # http://127.0.0.1:8765
```

Local dashboard: <http://127.0.0.1:8765> · Public live demo: <https://qnx-pulse.axiergonzalez.es>

### Public demo mode and API protection

Both settings are optional environment variables read by `dashboard/app.py`; with neither set, behaviour is
unchanged for local use.

| Variable | Effect |
|---|---|
| `QNX_PULSE_PUBLIC_DEMO=1` | `POST /api/up` and `POST /api/down` answer `403` `{"error": "disabled in public demo mode"}`. Read endpoints and the experiments (`policy`, `stress`, `burst`, `priority-test`) stay open. |
| `QNX_PULSE_ADMIN_TOKEN=<secret>` | The mutating routes `/api/down`, `/api/up`, `/api/policy`, `/api/stress`, `/api/burst` and `/api/priority-test` require the token in `X-QNX-Pulse-Token` or `Authorization: Bearer <secret>`: `401` if missing, `403` if wrong (JSON `{"error": ...}`). When a token is set it applies to every one of these routes and takes precedence over the demo-mode block. |

`/api/up` and `/api/down` return `409 Conflict` if another job is already running. The bundled web UI does not send a
token, so with `QNX_PULSE_ADMIN_TOKEN` set its protected buttons will get `401`; use the token from scripts/curl or
put the UI behind a reverse proxy that injects it.

### Live experiments (dashboard buttons, or CLI)

```bash
python cli/qnx_pulse.py policy other      # → SCHED_OTHER (prio 10)
python cli/qnx_pulse.py stress            # 4 CPU hogs + IPC burst for 5 s
python cli/qnx_pulse.py policy fifo       # → SCHED_FIFO (prio 20)
python cli/qnx_pulse.py stress
python cli/qnx_pulse.py priority-test     # priority-inheritance experiment
```

Measured on QNX 8.0 in QEMU (WHPX, 4 vCPUs): the periodic 50 ms probe during 5 s of stress each (tail ratio 54×, max-latency ratio 70×):

| Policy | p50 | p99 | max |
|---|---|---|---|
| `SCHED_FIFO` prio 20 | 12.6 µs | **129.8 µs** | 149 µs |
| `SCHED_OTHER` prio 10 | 950 µs | **7039 µs** | 10 395 µs |

*The dashboard capture (02) shows tail ratio 81.3x / max ratio 200.5x, while this table shows 54x / 70x: they are different runs under stress. As with `PRIORITY_TEST`, every run draws its own samples, so the ratios vary between runs while the shape (SCHED_FIFO tight, SCHED_OTHER long-tailed) stays the same.*

```
  baseline: inheritance on, no medium load                       mean   316.4  max   321.2 us   server prio 25
  QNX default: inheritance on, medium hog running                mean   318.5  max   350.3 us   server prio 25
  inheritance OFF (_NTO_CHF_FIXED_PRIORITY), medium hog running  mean 13459.8  max 30408.2 us   server prio 10
  inversion avoided: True  (max latency x86.8 without inheritance)
```

(Absolute numbers depend on your host; the *shape* is the point.)

## Dual interface: native `/dev/qnxpulse` + TCP `:9090`

The agent is also a **QNX resource manager** (`<sys/dispatch.h>`, `<sys/iofunc.h>`): a dedicated thread calls
`dispatch_create()`, `iofunc_func_init()`, `iofunc_attr_init()` and `resmgr_attach(... "/dev/qnxpulse" ...)` and serves
`io_read` / `io_write`. Any QNX program (or a shell) can use it with plain POSIX I/O, no sockets:

```sh
# inside the QNX VM
cat /dev/qnxpulse                      # the full STATS JSON (RTT percentiles, policy, load, /proc telemetry)
echo "policy other" > /dev/qnxpulse    # hot-switch scheduling: policy fifo | policy other
echo "stress 1"     > /dev/qnxpulse    # CPU + IPC stress (5 s);  "stress 0" stops it
echo "burst"        > /dev/qnxpulse    # IPC burst [ms] [bytes]
```

| Interface | For | Notes |
|---|---|---|
| `/dev/qnxpulse` (resource manager) | local integration inside QNX | needs root to register the name; if it fails the agent prints a warning and keeps serving TCP |
| TCP `:9090` (forwarded by QEMU) | CLI, dashboard, CI | unchanged protocol |

Each `cat` takes a consistent JSON snapshot per open file (kept in an extended OCB), so partial `read()`s and `lseek()` work.
From the host: `python cli/qnx_pulse.py dev [--write "policy other"]` (also run automatically at the end of `deploy`).

## Determinism audit (CI gate)

```bash
python cli/qnx_pulse.py wakeup-test                         # kernel timer -> pulse wake-up jitter
python cli/qnx_pulse.py audit --with-stress --json-out audit_report.json
python cli/qnx_pulse.py audit --profile hardware            # strict budget for a physical board
```

`audit` switches to `SCHED_FIFO`, optionally saturates the CPU for 5 s, runs `WAKEUP_TEST` and `PRIORITY_TEST` and
computes a formal worst-case response time:

```
R_wcrt = J_wakeup(p99) + C_ipc(p99) + B_service
Safety Slack = deadline - R_wcrt
```

* `J_wakeup(p99)` - latency from a kernel timer expiry (`timer_create` + `SIGEV_PULSE_INIT`) to `MsgReceivePulse()` returning.
* `C_ipc(p99)` - `MsgSend()` round trip (SCHED_FIFO samples only, so old SCHED_OTHER data never pollutes the percentile).
* `B_service` - worst round trip of a high-priority client whose low-priority server is starved by a medium hog, with priority inheritance on.

Exit code `0` = `[PASS] CERTIFIED DETERMINISTIC`, `1` = `[FAIL]` (usable as a CI/CD determinism gate). Budgets:

| Profile | deadline | wake-up p99 | IPC p99 |
|---|---|---|---|
| `qemu` (default, QEMU/WHPX virtualized CI) | 4500 us | 3500 us | 350 us |
| `hardware` (physical board) | 1000 us | 250 us | 150 us |

`--deadline-us`, `--max-wakeup-p99` and `--max-ipc-p99` override the profile.

![WCRT certification report](docs/images/01_wcrt_certification_pass.png)

![Priority inheritance proof: max 341 us with inheritance vs 36.92 ms without, 108.2x](docs/images/03_priority_inheritance_proof.png)

*Dashboard capture of one `PRIORITY_TEST`: max 341 us with inheritance vs 36.92 ms without = **108.2x**. The 400.9 us / 39.6 ms / 98.8x and 368.2 us / 40.9 ms / 111.0x figures in the table below come from two other audit runs (215 and 1,000 FIFO IPC samples respectively); every run measures its own 20-message trials, so the ratio varies (~99-111x) while the shape does not.*

Measured on QNX 8.0 in QEMU (WHPX, 4 vCPUs, `SCHED_FIFO` prio 20, 5 s CPU+IPC stress):

| Metric | Run A (first audit) | Run B (`--profile qemu`) |
|---|---|---|
| IPC p50 | 14.0 us | 14.8 us |
| IPC p99 under load | **122.5 us** | 176.4 us |
| `J_wakeup` p99 | 2703.1 us | 2715.8 us |
| `B_service`, inheritance ON | 400.9 us | 368.2 us |
| `B_service`, inheritance OFF | 39 603.7 us | 40 885.4 us |
| Inheritance gain | 39603.7 / 400.9 = **98.8x** | 111.0x |
| `R_wcrt` / slack (4500 us deadline) | 3226.4 / 1273.6 us | 3260.3 / 1239.7 us |

**Why `J_wakeup` is ~2.7 ms here and sub-millisecond on hardware.** The QNX scheduler is not the bottleneck (IPC p99 is
~120-180 us in the same VM). The timer is: in QEMU/WHPX the guest's timer interrupt is emulated and delivered through the
Windows host, whose clock granularity and scheduling add hundreds of microseconds to milliseconds of latency to every
expiry. On a physical board the interrupt comes straight from the local APIC/timer, so the same test is expected to stay
well under a millisecond. Use `--profile hardware` there.

## Layout

* `agent/pulse_agent.c` – native agent. TCP commands: `STATS`, `STREAM [ms]`, `POLICY FIFO|OTHER`, `STRESS_CPU`, `PRIORITY_TEST`, `WAKEUP_TEST [period_us] [samples]`, `BURST [ms] [bytes]`.
* `cli/qnx_pulse.py` – `doctor build boot deploy up down stop stats watch policy stress priority-test wakeup-test audit dev burst dashboard`.
* `dashboard/` – Flask API (`/api/stats|stream|policy|stress|priority-test|burst|report|up|down`) and a dependency-free HTML/canvas UI.
* `codelab/README.md` – step-by-step tutorial (English).

Full walkthrough: **[codelab/README.md](codelab/README.md)**. MIT licensed.
