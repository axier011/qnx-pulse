# qnx-pulse

**A real-time analyzer for QNX 8.0 message passing.** A tiny native agent measures the true round-trip time of
`MsgSend()`/`MsgReply()` with `ClockCycles()` inside a QNX VM, and a Windows-side CLI + web dashboard lets you
*poke the kernel live*: flip the scheduling policy, saturate the CPU, and run a priority-inheritance experiment
while watching the latency distribution react.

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

## Quick start

```bash
pip install -r requirements.txt
python cli/qnx_pulse.py doctor          # toolchain / image / QEMU check
python cli/qnx_pulse.py up              # qcc build + boot QNX in QEMU + deploy (agent runs as root via sudo)
python cli/qnx_pulse.py dashboard       # http://127.0.0.1:8765
```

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

```
  baseline: inheritance on, no medium load                       mean   316.4  max   321.2 us   server prio 25
  QNX default: inheritance on, medium hog running                mean   318.5  max   350.3 us   server prio 25
  inheritance OFF (_NTO_CHF_FIXED_PRIORITY), medium hog running  mean 13459.8  max 30408.2 us   server prio 10
  inversion avoided: True  (max latency x86.8 without inheritance)
```

(Absolute numbers depend on your host; the *shape* is the point.)

## Layout

* `agent/pulse_agent.c` – native agent. TCP commands: `STATS`, `STREAM [ms]`, `POLICY FIFO|OTHER`, `STRESS_CPU`, `PRIORITY_TEST`, `BURST [ms] [bytes]`.
* `cli/qnx_pulse.py` – `doctor build boot deploy up down stop stats watch policy stress priority-test burst dashboard`.
* `dashboard/` – Flask API (`/api/stats|stream|policy|stress|priority-test|burst|report|up|down`) and a dependency-free HTML/canvas UI.
* `codelab/README.md` – step-by-step tutorial (English).

Full walkthrough: **[codelab/README.md](codelab/README.md)**. MIT licensed.
