# Codelab: measure QNX message-passing latency with qnx-pulse

In this codelab you will boot **QNX SDP 8.0** in **QEMU** on a Windows host, build and deploy a
native C micro-agent (`pulse_agent`) that measures the real round-trip time of QNX
`MsgSend()` / `MsgReply()` with `ClockCycles()`, watch the results live in a web dashboard, and run two kernel experiments:
`SCHED_FIFO` vs `SCHED_OTHER` under CPU stress, and priority inheritance in message passing.

**Time:** ~45–60 minutes (including QNX SDP 8.0 image setup).
**You will learn:** how QNX channels and connections work, how to cross-compile with `qcc`,
how to run the QNX quickstart image in QEMU with port forwarding, and how to read latency
percentiles/jitter as a measure of determinism.

```
 Windows host                                   QEMU guest: QNX 8.0 (x86_64)
 ┌───────────────────────────┐   9090 -> 9090   ┌──────────────────────────────┐
 │ dashboard (Flask, :8765)  │◄────────────────►│ pulse_agent                  │
 │ cli/qnx_pulse.py          │   2222 -> 22     │  ├ server thread  MsgReceive │
 │  build / boot / deploy    │◄────────────────►│  ├ prober thread  MsgSend    │
 └───────────────────────────┘      (SSH)       │  └ TCP :9090  JSON           │
                                                └──────────────────────────────┘
```

## 1. Prerequisites

| Item | Notes |
|------|-------|
| Windows 10/11 x64 | QNX SDP 8.0.4 supports Windows 10/11; SDP 8.0.5 requires Windows 11. The Windows Hypervisor Platform (WHPX) is optional but makes QEMU much faster |
| QNX Software Center + a QNX SDP 8.0 license | Free non-commercial license: <https://www.qnx.com/products/everywhere/> |
| Python 3.10+ | `python --version` |
| QEMU 10+ | Recommended by QNX; `winget install SoftwareFreedomConservancy.QEMU` |
| Git | for cloning this repo |

## 2. Install QNX SDP 8.0 and the QEMU image

1. In **QNX Software Center** install *QNX Software Development Platform 8.0* to `C:\qnx800`.
2. Also install the package **QNX SDP 8.0 Quick Start Target Image for QEMU** (`com.qnx.qnx800.quickstart.qemu`). It lands in
   `C:\qnx800\images\qemu\` as split archives (`qnx_sdp8.0_qemu_quickstart_*.tar.gz.0`, `.1`, `.2`) plus
   `unpack_qemu_image.sh`.
3. Unpack it (Git Bash, from that folder):

   ```bash
   cd /c/qnx800/images/qemu
   sh unpack_qemu_image.sh
   ```

   This creates `qemu/output/` containing `disk-qemu` (a sparse ~50 GB raw disk), `ifs.bin`, etc.
   Check the result:

   ```bash
   ls -la /c/qnx800/images/qemu/qemu/output/disk-qemu
   ```

## 3. Install QEMU

```powershell
winget install -e --id SoftwareFreedomConservancy.QEMU --accept-package-agreements --accept-source-agreements
$env:Path += ";C:\Program Files\qemu"      # current session only
qemu-system-x86_64 --version
```

## 4. Get the project

```bash
git clone https://github.com/axier011/qnx-pulse.git
cd qnx-pulse
python -m pip install -r requirements.txt   # flask + paramiko
python cli/qnx_pulse.py doctor              # every line should say [ok]
```

If your paths differ from the defaults, set `QNX_BASE_DIR`, `QEMU_DIR` or `QNX_PULSE_IMAGE`.

## 5. The native QNX architecture (10 min)

`pulse_agent` is one process with four kinds of threads. Read [`agent/pulse_agent.c`](../agent/pulse_agent.c) side by side with this:

```
            ChannelCreate(0) ──► chid
 prober thread ── MsgSend ───────────────────► server thread
 (ConnectAttach)  ◄────────── MsgReply ─────── (MsgReceive loop)
   t0=ClockCycles()  ...  t1=ClockCycles()  → RTT ring buffer (4096 samples + the policy in force)
 listener thread ─► one client thread per TCP connection ─► JSON (STATS / STREAM / POLICY / ...)
```

The IPC core is only a few lines:

```c
g_chid = ChannelCreate(0);                                   // our own channel

rcvid = MsgReceive(g_chid, &msg, sizeof(msg), &info);        // server thread
MsgReply(rcvid, EOK, &rep, sizeof(rep));

coid = ConnectAttach(0, 0, g_chid, _NTO_SIDE_CHANNEL, 0);    // prober thread
t0 = ClockCycles();
MsgSend(coid, &msg, len, &rep, sizeof(rep));                 // blocks until MsgReply
t1 = ClockCycles();
rtt_ns = (t1 - t0) * 1e9 / SYSPAGE_ENTRY(qtime)->cycles_per_sec;
```

`ClockCycles()` reads the CPU time-stamp counter, so there is no system-call overhead in the measurement.

**Hot-switching the scheduler.** The `POLICY` command calls `pthread_setschedparam()` on the prober and server threads:
`SCHED_FIFO` priority 20 (real-time: runs until it blocks or a higher priority preempts it) or `SCHED_OTHER` priority 10
(the standard time-sharing class). Every sample is stored together with the policy active when it was taken, and every JSON
document reports the policy the kernel says is active (`pthread_getschedparam`).

**Telemetry.** The top-8 processes (by CPU time) come from `/proc/<pid>/as` through `devctl()`:
`DCMD_PROC_INFO` (threads, CPU time), `DCMD_PROC_MAPDEBUG_BASE` (name) and `DCMD_PROC_TIDSTATUS` (thread priorities).
Reading other users' processes requires root, which is why `deploy` starts the agent with `sudo` (use `--no-root` to opt out).

Build manually if you like (the CLI does the same). `python cli/qnx_pulse.py build` creates `build/` automatically; the manual `qcc` command does not, and `build/` is not versioned, so in a clean clone run `mkdir -p build` first:

```bash
source /c/qnx800/qnxsdp-env.sh
mkdir -p build
qcc -Vgcc_ntox86_64 -O2 -Wall -o build/pulse_agent agent/pulse_agent.c -lm -lsocket
```

## 6. Boot QNX in QEMU

```bash
python cli/qnx_pulse.py boot
```

What it runs (simplified):

```
qemu-system-x86_64 -snapshot -m 2G -smp 4 -machine pc -cpu max \
  -accel whpx,kernel-irqchip=off -accel tcg \
  -drive file=disk-qemu,format=raw,if=ide \
  -netdev user,id=n0,hostfwd=tcp::2222-:22,hostfwd=tcp::9090-:9090 \
  -device virtio-net-pci,netdev=n0 \
  -display none -serial file:.qnx-pulse/serial.log
```

Why these options matter:

* `-machine pc` + `if=ide`: the quickstart boot image mounts its disk with `devb-eide`. On a `q35`
  machine (AHCI) you get `xpt_configure: No eide interfaces found` and the system never finishes booting.
* `hostfwd`: host `2222` → guest SSH `22`; host `9090` → the agent.
* `-snapshot`: guest writes go to a temp file, so the 50 GB image stays pristine. Use `--persist` to keep changes.
* `-accel whpx ... -accel tcg`: use the Windows hypervisor if available, fall back to emulation.

The command returns when SSH answers (usually 20–60 s). Messages like `/dev/screen check failed` in
`.qnx-pulse/serial.log` are harmless: this headless setup has no GPU. The image ships with the account
`qnxuser` / `qnxuser` (member of `sudo`); the CLI uses it over SSH (`QNX_PULSE_USER`, `QNX_PULSE_PASSWORD` override it).

## 7. Deploy and run the agent

```bash
python cli/qnx_pulse.py build
python cli/qnx_pulse.py deploy          # SFTP upload, start as root, SCHED_FIFO 20
python cli/qnx_pulse.py stats           # one JSON sample from the guest
```

or everything at once: `python cli/qnx_pulse.py up`. Expected output of `deploy`:

```
[qnx-pulse] uploading pulse_agent -> /data/home/qnxuser
[qnx-pulse] starting agent as root (sudo: full /proc view, free RT priorities)
[qnx-pulse] agent is answering on 127.0.0.1:9090
```

Trimmed `stats` output:

```json
{ "agent": "pulse_agent", "version": "0.3.0", "policy": "SCHED_FIFO", "priority": 20, "uid": 0,
  "rtt": { "samples_total": 215, "p50_ns": 15041, "p99_ns": 130619, "recent_policy": "FFFF…" },
  "top_processes": [ { "pid": 32773, "name": "devb-eide", "threads": 16, "priority": 21, "cpu_ms": 23154.0 }, … ] }
```

You can also speak the protocol by hand: `STATS`, `STREAM 250`, `POLICY FIFO`, `POLICY OTHER`, `STRESS_CPU`,
`PRIORITY_TEST`, `BURST 5000 4096`, `QUIT` — or a plain `GET /` over HTTP.

### The native device node `/dev/qnxpulse`

Besides TCP, `pulse_agent` is a **QNX resource manager**. `resmgr_thread` creates a dispatch handle
(`dispatch_create`), fills the POSIX function tables (`iofunc_func_init`, then overrides `io_read` / `io_write`), initialises the
attributes (`iofunc_attr_init(&attr, S_IFNAM | 0666, 0, 0)`) and registers the name with `resmgr_attach(dpp, &resmgr_attr,
"/dev/qnxpulse", _FTYPE_ANY, 0, &connect_funcs, &io_funcs, &attr)`; then it loops on `dispatch_block()` / `dispatch_handler()`.

* `io_read` builds the same JSON as `STATS` (`build_json`). A snapshot is stored per open file (extended OCB) and served
  respecting `ocb->offset`, so `cat` (which reads in chunks) always sees one consistent document.
* `io_write` parses a text command (`policy fifo|other`, `stress 1|0`, `burst [ms] [bytes]`), trims the newline, applies it and
  returns the byte count; unknown commands fail with `EINVAL`.

`deploy` checks it for you; you can also try it:

```bash
python cli/qnx_pulse.py dev                              # cat /dev/qnxpulse inside the VM
python cli/qnx_pulse.py dev --write "policy other"       # echo "policy other" > /dev/qnxpulse, then cat
```

```
[qnx-pulse] cat /dev/qnxpulse OK (native resource manager): policy SCHED_FIFO, 22 samples
  /dev/qnxpulse (native QNX resource manager) answers `cat`:
    agent 0.3.0  policy SCHED_OTHER prio 10  samples 201  p50 118.0 us  p99 245.0 us
```

Or log in over SSH (`ssh -p 2222 qnxuser@127.0.0.1`) and use `cat /dev/qnxpulse` / `echo "stress 1" > /dev/qnxpulse` directly.
Registering a name in `/dev` needs root: if the agent runs unprivileged (`deploy --no-root`) it prints a warning and only the
TCP interface (port 9090, used by the CLI, the dashboard and CI) is available. In short: **POSIX device node for local QNX
integration, TCP socket for remote tooling.**

## 8. Watch it live

```bash
python cli/qnx_pulse.py dashboard       # http://127.0.0.1:8765
```

The page shows the RTT timeline (log scale; **green = SCHED_FIFO, amber = SCHED_OTHER, red = OTHER samples above 1 ms**,
stress windows shaded), percentile tiles, a per-policy determinism table, the priority-inheritance card, QNX system metrics and a
live table of the active processes. A terminal view is available with `python cli/qnx_pulse.py watch`.

![Dashboard: SCHED_FIFO vs SCHED_OTHER latency under stress](../docs/images/02_policy_comparison_dashboard.png)

## 9. Experiment 1 – `SCHED_FIFO` vs `SCHED_OTHER` under CPU stress

Goal: show that a real-time priority protects IPC latency when the machine is saturated.

1. In the dashboard click **SCHED_OTHER (Normal)**, then **CPU + IPC Stress (5s)**.
   (CLI: `policy other`, `stress`.) The stress starts 4 `SCHED_OTHER` CPU-bound threads on the 4 vCPUs and runs an IPC
   burst (1 KiB payload, back-to-back `MsgSend` from a separate thread, so the 50 ms probe keeps its cadence) at the same time.
2. Wait 6 s, click **SCHED_FIFO (RT)**, then **CPU + IPC Stress (5s)** again.
3. Read the **Determinism by policy** card (or use **Export JSON Report**). Both rows stay visible until you press **Reset Stats**;
   the headline numbers are the **Tail ratio (p99 OTHER / p99 FIFO)** and the **Max latency** ratio, because under `SCHED_OTHER` the
   median itself is inflated, which makes p99/p50 misleading.

What happens: with `SCHED_OTHER` the prober and server have the same priority (10) as the four hogs, so every wake-up can
wait for a time slice (milliseconds). With `SCHED_FIFO` priority 20 they preempt the hogs immediately. Example from our run:

| Policy | p50 | p99 | max |
|---|---|---|---|
| `SCHED_FIFO` prio 20 | 12.6 µs | 129.8 µs | 149 µs |
| `SCHED_OTHER` prio 10 | 950 µs | 7039 µs | 10 395 µs |

Your numbers will differ; the ratio between the p99 values is the result to look at.

## 10. Experiment 2 – priority inheritance in message passing

Classic *priority inversion*: a **high** (25) thread needs a service from a **low** (10) server while a **medium** (15)
thread hogs the CPU. Without inheritance the medium thread would starve the server and, indirectly, the high thread.
QNX avoids this: when a client sends a message, the server **runs at the client's priority** until it replies.

Click **Priority Inheritance Test** (or `python cli/qnx_pulse.py priority-test`). The agent pins three `SCHED_FIFO` threads
to one CPU (`ThreadCtl(_NTO_TCTL_RUNMASK)`) so they really compete, and measures 20 round trips of the high thread with
`ClockCycles()` in three trials:

1. baseline, no medium thread;
2. QNX default channel, medium thread hogging 30 ms then sleeping 10 ms;
3. the same, but the channel is created with `_NTO_CHF_FIXED_PRIORITY`, which **disables** inheritance.

Expected output:

```
  baseline: inheritance on, no medium load                       min 311.1  mean 316.4    max 321.2 us   server prio 25
  QNX default: inheritance on, medium hog running                min 311.3  mean 318.5    max 350.3 us   server prio 25
  inheritance OFF (_NTO_CHF_FIXED_PRIORITY), medium hog running  min 312.0  mean 13459.8  max 30408.2 us  server prio 10

  inversion avoided: True  (max latency x86.8 without inheritance)
```

> **Note:** the dashboard capture below (`341 µs` vs `36.92 ms` = `108.2×`) comes from a different live run than this text example (`86.8×`). Each run draws its own 20-message trials, so the ratio varies between runs (see the main README); the shape does not.

![Priority inheritance proof: max 341 us with inheritance vs 36.92 ms without, 108.2x](../docs/images/03_priority_inheritance_proof.png)

Reading it: the 300 µs floor is the artificial work the server does. With inheritance the server is observed at priority **25**
(the client's) and the hog barely matters (+30 µs). Without it the server stays at 10, waits for the hog's 30 ms slice and the
high-priority client sees up to ~30 ms. The kernel solved the inversion with no locks and no application code.

## 11. Determinism audit: a CI gate for real-time latency (30 min)

Goal: turn the measurements into a pass/fail certificate with a formal worst-case response time.

**Step 1 - wake-up jitter (5 min).** Measure how late the kernel wakes a thread that waits for a timer pulse:

```bash
python cli/qnx_pulse.py wakeup-test
```

```
  kernel timer wake-up jitter  (period 500 us, 200 samples, SCHED_FIFO prio 22)
    min            1.67 us
    mean         799.79 us
    stddev       535.38 us
    p50          746.50 us
    p99         2169.93 us
    max         2647.31 us
```

The agent raises one thread to `SCHED_FIFO` (agent priority + 2), creates a private channel (`ChannelCreate(_NTO_CHF_PRIVATE)`),
and for every sample arms a one-shot absolute timer (`timer_create` with `SIGEV_PULSE_INIT`, `TIMER_ABSTIME`). It receives the
pulse with `MsgReceivePulse()` and compares `ClockCycles()` against the expected instant. Why one-shot and not periodic? A
periodic timer is rounded to the kernel tick and drifts away from the ideal grid (we saw 0 -> 360 ms of fake "jitter"); re-arming
at absolute times measures the real wake-up latency.

**Step 2 - the formal bound (5 min).** The audit combines three measured terms:

```
R_wcrt = J_wakeup(p99) + C_ipc(p99) + B_service
Safety Slack = deadline_us - R_wcrt
```

**Step 3 - run it under load (10 min).**

```bash
python cli/qnx_pulse.py audit --with-stress --json-out audit_report.json
```

![WCRT certification: PASS](../docs/images/01_wcrt_certification_pass.png)

Expected output (your numbers will differ slightly):

```
  Target Profile         : QEMU/WHPX Virtualized CI  (--profile qemu)
  policy under test      : SCHED_FIFO prio 20   stress: CPU x4 + IPC burst
  J_wakeup  (timer->pulse p99)         2715.8 us   (max 2938.8, stddev 647.7)
  C_ipc     (MsgSend RTT p99)           176.4 us   (p50 14.8, max 299.4)
  B_service (inheritance on, max)       368.2 us   (no inheritance: 40885.4 us)
  Priority-inheritance gain        40885.4 us / 368.2 us = 111.0x
  R_wcrt = J + C + B                   3260.3 us
  deadline                             4500.0 us
  SAFETY SLACK                         1239.7 us
  [PASS] IPC p99 <= 350 us ...  [PASS] wake-up p99 <= 3500 us ...
  [PASS] CERTIFIED DETERMINISTIC (exit=0)
```

Reference run on the same VM: IPC p50 14.0 us, p99 under load 122.5 us, inheritance 400.9 us vs 39 603.7 us without it
(**98.8x**). Because the statistics only use samples of the policy that is active now, switching from `SCHED_OTHER` to
`SCHED_FIFO` never leaves old samples in the percentiles.

**Step 4 - see it fail (5 min).** Apply the physical-board budget in the VM:

```bash
python cli/qnx_pulse.py audit --with-stress --profile hardware ; echo "exit=$?"
```

It prints `[FAIL] NOT DETERMINISTIC (exit=1)`: `J_wakeup` is ~2.7 ms against a 250 us limit. This is the honest result for a
virtualized timer, not a scheduler problem: in QEMU/WHPX timer interrupts are emulated and delivered via the Windows host,
whereas on hardware they come straight from the local timer. Explicit flags override a profile
(`--deadline-us`, `--max-wakeup-p99`, `--max-ipc-p99`).

**Step 5 - use it in CI (5 min).** `audit` exits `0` on PASS and `1` on FAIL, so a pipeline step is just
`python cli/qnx_pulse.py audit --with-stress --json-out audit_report.json` (the file is git-ignored).

| Symptom | Fix |
|---|---|
| `wakeup test already running` | Wait for the previous test; only one runs at a time |
| `cannot switch to SCHED_FIFO` | The agent is unprivileged; redeploy without `--no-root` |
| `pulse timeout` | The VM is starved; retry, or lower `--wakeup-samples` |
| `[FAIL]` on wake-up p99 in QEMU | Expected with `--profile hardware`; use the default `qemu` profile |
| Results vary between runs | Compare shapes and slack, not exact microseconds; emulation adds noise |

## 12. More ideas

* `deploy --payload 4096` – copy cost versus message size; `deploy --interval 1` – 50× more samples.
* `deploy --prio 0` starts the agent in `SCHED_OTHER`; `deploy --no-root` shows the limited `/proc` view of an unprivileged agent.
* Add a `MsgSendPulse` comparison, or a second *process* as the server instead of a thread.
* Export the JSON report and plot it in a notebook.

## 13. Troubleshooting

| Symptom | Fix |
|---------|-----|
| `No eide interfaces found` in `serial.log` | Use `-machine pc` and `if=ide` (the CLI does) |
| `failed to get xsave state` printed by QEMU | Harmless with WHPX; drop `-accel whpx` if the guest is unstable |
| SSH `Connection refused/reset` during boot | The CLI retries; wait for `login:` in `serial.log` |
| `address in use` for 2222/9090/8765 | Another QEMU or web server is running (`stop`, or set `QNX_PULSE_*_PORT`). For the dashboard use `python cli/qnx_pulse.py dashboard --port 8766` |
| `qcc: command not found` | Set `QNX_BASE_DIR`, or run `qnxsdp-env.bat` in your shell |
| Priority test says "Inconclusive" | Run it again; the 30 ms hog must overlap the client's requests |
| `Policy change failed: Operation not permitted` | The agent is unprivileged; redeploy without `--no-root` |
| Absolute latencies look high | Normal under emulation: vCPUs are scheduled by the host. Compare shapes, not absolutes |

## 14. Clean up

```bash
python cli/qnx_pulse.py down            # stops the agent and QEMU
```

License: MIT.
