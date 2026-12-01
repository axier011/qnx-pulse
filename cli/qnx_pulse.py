#!/usr/bin/env python3
"""qnx-pulse CLI: boot QNX 8.0 in QEMU, deploy pulse_agent, watch QNX IPC latency.

Typical use (from the repo root):
    python cli/qnx_pulse.py doctor      # check the toolchain
    python cli/qnx_pulse.py up          # build + boot + deploy + start agent
    python cli/qnx_pulse.py watch       # live terminal view
    python cli/qnx_pulse.py dashboard   # web dashboard on http://127.0.0.1:8765
    python cli/qnx_pulse.py down        # stop agent + QEMU

Everything is configurable with flags or environment variables (see --help).
Requires: Python 3.9+, `paramiko` (pip install -r requirements.txt).
License: MIT
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

logging.getLogger("paramiko").setLevel(logging.CRITICAL)  # boot-time banner races are expected

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / ".qnx-pulse"
BUILD = ROOT / "build"
AGENT_SRC = ROOT / "agent" / "pulse_agent.c"
AGENT_BIN = BUILD / "pulse_agent"

# ---- configuration (env overridable) -------------------------------------
QNX_BASE = Path(os.environ.get("QNX_BASE_DIR", r"C:\qnx800"))
IMAGE_DIR = Path(os.environ.get("QNX_PULSE_IMAGE", QNX_BASE / "images" / "qemu" / "qemu" / "output"))
QEMU_DIR = Path(os.environ.get("QEMU_DIR", r"C:\Program Files\qemu"))
SSH_HOST = os.environ.get("QNX_PULSE_SSH_HOST", "127.0.0.1")
SSH_PORT = int(os.environ.get("QNX_PULSE_SSH_PORT", "2222"))
AGENT_PORT = int(os.environ.get("QNX_PULSE_AGENT_PORT", "9090"))
SSH_USER = os.environ.get("QNX_PULSE_USER", "qnxuser")          # QNX quickstart default
SSH_PASS = os.environ.get("QNX_PULSE_PASSWORD", "qnxuser")      # QNX quickstart default
REMOTE_DIR = "/data/home/qnxuser"


class PulseError(RuntimeError):
    pass


def log(msg: str) -> None:
    print(f"[qnx-pulse] {msg}", flush=True)


# ---- toolchain -------------------------------------------------------------
def qnx_env() -> dict:
    """Environment equivalent to qnxsdp-env.bat."""
    env = dict(os.environ)
    base = QNX_BASE.as_posix()
    env["QNX_BASE"] = base
    env["QNX_TARGET"] = f"{base}/target/qnx"
    env["QNX_HOST"] = f"{base}/host/win64/x86_64"
    cfg = Path.home() / ".qnx"
    env.setdefault("QNX_CONFIGURATION_EXCLUSIVE", cfg.as_posix())
    env.setdefault("QNX_CONFIGURATION", cfg.as_posix())
    env["PATH"] = os.pathsep.join(
        [str(QNX_BASE / "host" / "win64" / "x86_64" / "usr" / "bin"),
         str(QNX_BASE / "host" / "common" / "bin"), env.get("PATH", "")])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def qemu_exe() -> str:
    exe = QEMU_DIR / "qemu-system-x86_64.exe"
    if exe.exists():
        return str(exe)
    found = shutil.which("qemu-system-x86_64")
    if found:
        return found
    raise PulseError(f"qemu-system-x86_64 not found (looked in {QEMU_DIR}); set QEMU_DIR")


def cmd_doctor(_a) -> int:
    ok = True

    def check(name, good, detail=""):
        nonlocal ok
        ok &= bool(good)
        print(f"  [{'ok' if good else '!!'}] {name} {detail}")

    check("QNX SDP", (QNX_BASE / "qnxsdp-env.bat").exists(), str(QNX_BASE))
    check("qcc", shutil.which("qcc", path=qnx_env()["PATH"]) is not None)
    check("QNX disk image", (IMAGE_DIR / "disk-qemu").exists(), str(IMAGE_DIR))
    try:
        check("QEMU", True, qemu_exe())
    except PulseError as e:
        check("QEMU", False, str(e))
    try:
        import paramiko  # noqa: F401
        check("paramiko", True)
    except ImportError:
        check("paramiko", False, "pip install paramiko")
    return 0 if ok else 1


# ---- build -----------------------------------------------------------------
def cmd_build(_a) -> int:
    BUILD.mkdir(exist_ok=True)
    env = qnx_env()
    qcc = shutil.which("qcc", path=env["PATH"])
    if not qcc:
        raise PulseError(f"qcc not found under {QNX_BASE}; set QNX_BASE_DIR")
    cmd = [qcc, "-Vgcc_ntox86_64", "-O2", "-Wall", "-o", str(AGENT_BIN),
           str(AGENT_SRC), "-lm", "-lsocket"]
    log("building: " + " ".join(cmd))
    r = subprocess.run(cmd, env=env, cwd=ROOT)
    if r.returncode:
        raise PulseError("qcc failed")
    log(f"built {AGENT_BIN} ({AGENT_BIN.stat().st_size} bytes)")
    return 0


# ---- QEMU ------------------------------------------------------------------
def port_open(port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def qemu_pid():
    f = STATE / "qemu.pid"
    if not f.exists():
        return None
    try:
        pid = int(f.read_text())
    except ValueError:
        return None
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                             capture_output=True, text=True).stdout
        return pid if str(pid) in out else None
    try:
        os.kill(pid, 0)
        return pid
    except OSError:
        return None


def cmd_boot(a) -> int:
    STATE.mkdir(exist_ok=True)
    if qemu_pid():
        log(f"QEMU already running (pid {qemu_pid()})")
        return 0
    if port_open(SSH_PORT):
        raise PulseError(f"port {SSH_PORT} already in use (another QEMU?)")
    disk = IMAGE_DIR / "disk-qemu"
    if not disk.exists():
        raise PulseError(f"disk image not found: {disk} (unpack the QNX QEMU image first)")
    serial = STATE / "serial.log"
    serial.unlink(missing_ok=True)
    cmd = [qemu_exe(), "-m", a.memory, "-smp", str(a.cpus),
           # the quickstart IFS uses devb-eide + virtio-net => i440fx "pc" machine, IDE disk
           "-machine", "pc", "-cpu", "max",
           "-accel", "whpx,kernel-irqchip=off", "-accel", "tcg",
           "-drive", f"file={disk},format=raw,if=ide",
           "-netdev", f"user,id=n0,hostfwd=tcp::{SSH_PORT}-:22,hostfwd=tcp::{AGENT_PORT}-:9090",
           "-device", "virtio-net-pci,netdev=n0",
           "-display", "none", "-serial", f"file:{serial}", "-monitor", "none"]
    if not a.persist:
        cmd.insert(1, "-snapshot")     # keep the pristine image untouched
    log("starting QEMU (" + ("persistent" if a.persist else "snapshot") + " disk)")
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    p = subprocess.Popen(cmd, stdout=open(STATE / "qemu.out", "w"), stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, creationflags=flags)
    (STATE / "qemu.pid").write_text(str(p.pid))
    wait_ssh(a.timeout)
    return 0


def cmd_stop(_a) -> int:
    pid = qemu_pid()
    if not pid:
        log("QEMU is not running")
        return 0
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    else:
        os.kill(pid, 15)
    (STATE / "qemu.pid").unlink(missing_ok=True)
    log("QEMU stopped")
    return 0


# ---- SSH / deploy ----------------------------------------------------------
def ssh_connect(timeout: float = 15):
    import paramiko
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(SSH_HOST, SSH_PORT, SSH_USER, SSH_PASS, timeout=timeout, banner_timeout=timeout,
              auth_timeout=timeout, allow_agent=False, look_for_keys=False)
    return c


def wait_ssh(timeout: int) -> None:
    log(f"waiting for QNX sshd on {SSH_HOST}:{SSH_PORT} (up to {timeout}s)...")
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            ssh_connect(5).close()
            log("QNX is up, SSH login OK")
            return
        except Exception as e:      # noqa: BLE001  (boot race: refused/reset/banner)
            last = e
            time.sleep(3)
    raise PulseError(f"QNX did not become reachable over SSH: {last}")


def run_remote(c, cmd: str, timeout: float = 30) -> str:
    _, o, e = c.exec_command(cmd, timeout=timeout)
    out = o.read().decode(errors="replace")
    o.channel.recv_exit_status()
    return out + e.read().decode(errors="replace")


def cmd_deploy(a) -> int:
    if not AGENT_BIN.exists():
        cmd_build(a)
    c = ssh_connect()
    try:
        sudo = f"echo {SSH_PASS} | sudo -S -p '' " if a.root else ""
        run_remote(c, f"echo {SSH_PASS} | sudo -S -p '' slay pulse_agent; slay pulse_agent")
        time.sleep(0.5)
        log(f"uploading {AGENT_BIN.name} -> {REMOTE_DIR}")
        sftp = c.open_sftp()
        sftp.put(str(AGENT_BIN), f"{REMOTE_DIR}/pulse_agent")
        sftp.close()
        args = f"-i {a.interval} -s {a.payload} -r {a.prio}"
        log("starting agent " + ("as root (sudo: full /proc view, free RT priorities)" if a.root
                                 else "as an unprivileged user (limited /proc view)"))
        c.exec_command(f"chmod +x {REMOTE_DIR}/pulse_agent; cd {REMOTE_DIR}; "
                       f"{sudo}nohup ./pulse_agent {args} > pulse_agent.log 2>&1 &")
    finally:
        # don't close before the remote shell has forked the agent
        time.sleep(1)
        c.close()
    end = time.time() + 20
    while time.time() < end:
        if port_open(AGENT_PORT):
            try:
                query_stats()
                log(f"agent is answering on 127.0.0.1:{AGENT_PORT}")
                return 0
            except OSError:
                pass
        time.sleep(1)
    raise PulseError("agent did not answer on the forwarded port")


# ---- agent client -----------------------------------------------------------
def query_stats(timeout: float = 5.0) -> dict:
    with socket.create_connection(("127.0.0.1", AGENT_PORT), timeout=timeout) as s:
        s.sendall(b"STATS\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                raise OSError("agent closed the connection")
            buf += chunk
    return json.loads(buf)


def stream_stats(period_ms: int = 250):
    """Generator of agent JSON documents (one persistent TCP connection)."""
    with socket.create_connection(("127.0.0.1", AGENT_PORT), timeout=10) as s:
        s.sendall(f"STREAM {period_ms}\n".encode())
        s.settimeout(10)
        buf = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if line.strip():
                    yield json.loads(line)


def send_burst(ms: int = 5000, payload: int = 4096) -> dict:
    with socket.create_connection(("127.0.0.1", AGENT_PORT), timeout=5) as s:
        s.sendall(f"BURST {ms} {payload}\n".encode())
        return json.loads(s.makefile().readline())


def cmd_burst(a) -> int:
    print(json.dumps(send_burst(a.ms, a.payload)))
    return 0


def agent_cmd(line: str, timeout: float = 15.0) -> dict:
    """Send one command line to the agent and return its JSON reply."""
    with socket.create_connection(("127.0.0.1", AGENT_PORT), timeout=timeout) as s:
        s.sendall(line.encode() + b"\n")
        return json.loads(s.makefile().readline())


def cmd_policy(a) -> int:
    print(json.dumps(agent_cmd(f"POLICY {a.policy}")))
    return 0


def cmd_stress(_a) -> int:
    print(json.dumps(agent_cmd("STRESS_CPU")))
    return 0


def cmd_priority(_a) -> int:
    r = agent_cmd("PRIORITY_TEST", 60)["priority_test"]
    for t in r["trials"]:
        print(f"  {t['name']:<68} min {t['min_us']:8.1f}  mean {t['mean_us']:8.1f}  "
              f"max {t['max_us']:8.1f} us   server prio {t['server_prio_seen']}")
    print(f"\n  inversion avoided: {r['inversion_avoided']}  "
          f"(max latency x{r['slowdown_without_inheritance']} without inheritance)")
    print(f"  {r['verdict']}")
    return 0


def cmd_stats(_a) -> int:
    print(json.dumps(query_stats(), indent=2))
    return 0


def spark(vals, width=60) -> str:
    bars = "▁▂▃▄▅▆▇█"
    vals = vals[-width:]
    if not vals:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1
    return "".join(bars[int((v - lo) / span * (len(bars) - 1))] for v in vals)


def cmd_watch(a) -> int:
    try:
        for d in stream_stats(a.period):
            r, s = d["rtt"], d["system"]
            os.system("cls" if os.name == "nt" else "clear")
            print("qnx-pulse  |  QNX message-passing RTT (MsgSend -> MsgReply)\n")
            print(f"  {spark(r['recent_us'])}")
            print(f"  last {r['last_ns']/1000:8.2f} us   p50 {r['p50_ns']/1000:8.2f}   "
                  f"p99 {r['p99_ns']/1000:8.2f}   p99.9 {r['p999_ns']/1000:8.2f}")
            print(f"  min  {r['window_min_ns']/1000:8.2f} us   max {r['window_max_ns']/1000:8.2f}   "
                  f"jitter {r['jitter_ns']/1000:8.2f}   stddev {r['stddev_ns']/1000:.2f}")
            print(f"  samples {r['samples_total']}  errors {r['errors']}  "
                  f"rt_sched {d['channel']['rt_sched']}\n")
            print(f"  procs {s['processes']}  threads {s['threads']}  cpus {s['cpus']}  "
                  f"mem free {s['mem_free_bytes']/2**20:.0f}/{s['mem_total_bytes']/2**20:.0f} MiB  "
                  f"uptime {s['uptime_s']:.0f}s")
    except KeyboardInterrupt:
        pass
    return 0


# ---- composite --------------------------------------------------------------
def cmd_up(a) -> int:
    cmd_build(a)
    cmd_boot(a)
    cmd_deploy(a)
    return 0


def cmd_down(a) -> int:
    try:
        c = ssh_connect(5)
        run_remote(c, f"echo {SSH_PASS} | sudo -S -p '' slay pulse_agent")
        c.close()
    except Exception:       # noqa: BLE001
        pass
    return cmd_stop(a)


def cmd_dashboard(a) -> int:
    sys.path.insert(0, str(ROOT / "dashboard"))
    import app as dash
    log(f"dashboard on http://{a.host}:{a.port}")
    dash.create_app().run(host=a.host, port=a.port, threaded=True)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="qnx_pulse", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        sp = sub.add_parser(name, help=help_)
        sp.set_defaults(fn=fn)
        return sp

    def boot_opts(sp):
        sp.add_argument("--memory", default="2G")
        sp.add_argument("--cpus", type=int, default=4)
        sp.add_argument("--timeout", type=int, default=240, help="seconds to wait for QNX boot")
        sp.add_argument("--persist", action="store_true", help="write to the disk image (default: -snapshot)")

    def deploy_opts(sp):
        sp.add_argument("--interval", type=int, default=50, help="probe period ms")
        sp.add_argument("--payload", type=int, default=64, help="MsgSend payload bytes")
        sp.add_argument("--prio", type=int, default=20, help="SCHED_FIFO priority of the IPC threads (0 = start in SCHED_OTHER)")
        sp.add_argument("--no-root", dest="root", action="store_false",
                        help="run the agent unprivileged (default: via sudo, to see every process)")

    add("doctor", cmd_doctor, "check toolchain / image / QEMU")
    add("build", cmd_build, "compile pulse_agent with qcc -Vgcc_ntox86_64")
    boot_opts(add("boot", cmd_boot, "start QNX 8.0 in QEMU and wait for SSH"))
    add("stop", cmd_stop, "stop QEMU")
    deploy_opts(add("deploy", cmd_deploy, "upload and start pulse_agent in the VM"))
    b = add("burst", cmd_burst, "stress burst: back-to-back IPC with a bigger payload")
    b.add_argument("--ms", type=int, default=5000)
    b.add_argument("--payload", type=int, default=4096)
    pl = add("policy", cmd_policy, "switch the measuring threads to SCHED_FIFO or SCHED_OTHER")
    pl.add_argument("policy", choices=["fifo", "other"])
    add("stress", cmd_stress, "STRESS_CPU: 4 CPU hogs + IPC burst for 5 s")
    add("priority-test", cmd_priority, "priority-inheritance experiment (3 threads: prio 10/15/25)")
    add("stats", cmd_stats, "print one JSON sample from the agent")
    w = add("watch", cmd_watch, "live terminal view")
    w.add_argument("--period", type=int, default=250)
    up = add("up", cmd_up, "build + boot + deploy")
    boot_opts(up)
    deploy_opts(up)
    add("down", cmd_down, "stop agent and QEMU")
    d = add("dashboard", cmd_dashboard, "web dashboard")
    d.add_argument("--host", default="127.0.0.1")
    d.add_argument("--port", type=int, default=8765)

    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except PulseError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
