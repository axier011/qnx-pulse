#!/usr/bin/env python3
"""qnx-pulse CLI: boot QNX 8.0 in QEMU, deploy pulse_agent, watch QNX IPC latency.

Typical use (from the repo root):
    python cli/qnx_pulse.py audit --with-stress --json-out audit_report.json   # CI determinism gate
    python cli/qnx_pulse.py doctor      # check the toolchain
    python cli/qnx_pulse.py up          # build + boot + deploy + start agent
    python cli/qnx_pulse.py watch       # live terminal view
    python cli/qnx_pulse.py dashboard   # web dashboard on http://127.0.0.1:8765
    python cli/qnx_pulse.py down        # stop agent + QEMU

Everything is configurable with flags or environment variables (see --help).
Requires: Python 3.10+, `paramiko` (pip install -r requirements.txt).
License: MIT
"""
from __future__ import annotations

import argparse
import json
import logging
import ntpath
import os
import posixpath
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


def _clean(*parts) -> str:
    """Join + normalise a path without mixing separators (Windows style if the base is one)."""
    base = str(parts[0])
    mod = ntpath if ("\\" in base or base[1:2] == ":") else posixpath
    return mod.normpath(mod.join(*[str(x) for x in parts]))


TOOLCHAIN_HELP = ("QNX SDP 8.0 toolchain not found (looked in {path}). Install QNX SDP 8.0 via QNX Software Center "
                  "(free non-commercial license: https://www.qnx.com/products/everywhere/) and set QNX_BASE_DIR.")


def toolchain_error() -> "PulseError":
    return PulseError(TOOLCHAIN_HELP.format(path=_clean(QNX_BASE)))


def require_windows_host() -> None:
    if sys.platform != "win32":
        raise PulseError("this CLI host is configured for Windows x86_64 (QNX host tools in "
                         f"'{_clean(QNX_BASE, 'host', 'win64', 'x86_64')}'); "
                         f"detected platform '{sys.platform}'. Run it on Windows 10/11 x86_64, or adapt "
                         "QNX_BASE_DIR and the host tools directory.")


def qemu_exe() -> str:
    exe = QEMU_DIR / "qemu-system-x86_64.exe"
    if exe.exists():
        return str(exe)
    found = shutil.which("qemu-system-x86_64")
    if found:
        return found
    raise PulseError(f"qemu-system-x86_64 not found (looked in {QEMU_DIR}); set QEMU_DIR")


def cmd_doctor(_a) -> int:
    require_windows_host()
    ok = True

    def check(name, good, detail=""):
        nonlocal ok
        ok &= bool(good)
        print(f"  [{'ok' if good else '!!'}] {name} {detail}")

    check("QNX SDP", (QNX_BASE / "qnxsdp-env.bat").exists(), str(QNX_BASE))
    check("qcc", shutil.which("qcc", path=qnx_env()["PATH"]) is not None)
    if not (QNX_BASE / "qnxsdp-env.bat").exists():
        print("  " + TOOLCHAIN_HELP.format(path=_clean(QNX_BASE)))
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
    require_windows_host()
    if not QNX_BASE.exists():
        raise toolchain_error()
    BUILD.mkdir(exist_ok=True)
    env = qnx_env()
    qcc = shutil.which("qcc", path=env["PATH"])
    if not qcc:
        raise toolchain_error()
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
    require_windows_host()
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
    try:
        import paramiko
    except ImportError:
        raise PulseError("paramiko is not installed; run: pip install -r requirements.txt") from None
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        c.connect(SSH_HOST, SSH_PORT, SSH_USER, SSH_PASS, timeout=timeout, banner_timeout=timeout,
                  auth_timeout=timeout, allow_agent=False, look_for_keys=False)
    except paramiko.ssh_exception.AuthenticationException:
        raise PulseError(f"SSH authentication failed on {SSH_HOST}:{SSH_PORT} "
                         "\u2014 check QNX_PULSE_USER and QNX_PULSE_PASSWORD") from None
    except (paramiko.SSHException, EOFError) as exc:
        raise PulseError(f"SSH protocol error on {SSH_HOST}:{SSH_PORT} "
                         f"(is sshd running on that port?): {exc}") from None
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


def ssh_session_error(exc: Exception) -> "PulseError":
    return PulseError(f"SSH session/SFTP error on {SSH_HOST}:{SSH_PORT}: {exc}")


def run_remote(c, cmd: str, timeout: float = 30) -> str:
    import paramiko
    try:
        _, o, e = c.exec_command(cmd, timeout=timeout)
        out = o.read().decode(errors="replace")
        o.channel.recv_exit_status()
        return out + e.read().decode(errors="replace")
    except (paramiko.SSHException, EOFError) as exc:
        raise ssh_session_error(exc) from None


def cmd_deploy(a) -> int:
    if not AGENT_BIN.exists():
        cmd_build(a)
    import paramiko
    c = ssh_connect()
    try:
        sudo = f"echo {SSH_PASS} | sudo -S -p '' " if a.root else ""
        run_remote(c, f"echo {SSH_PASS} | sudo -S -p '' slay pulse_agent; slay pulse_agent")
        time.sleep(1.5)
        log(f"uploading {AGENT_BIN.name} -> {REMOTE_DIR}")
        try:
            sftp = c.open_sftp()
            sftp.put(str(AGENT_BIN), f"{REMOTE_DIR}/pulse_agent")
            sftp.close()
        except (paramiko.SSHException, paramiko.SFTPError, EOFError, OSError) as exc:
            raise ssh_session_error(exc) from None
        args = f"-i {a.interval} -s {a.payload} -r {a.prio}"
        log("starting agent " + ("as root (sudo: full /proc view, free RT priorities)" if a.root
                                 else "as an unprivileged user (limited /proc view)"))
        try:
            c.exec_command(f"chmod +x {REMOTE_DIR}/pulse_agent; cd {REMOTE_DIR}; "
                           f"{sudo}nohup ./pulse_agent {args} > pulse_agent.log 2>&1 &")
        except (paramiko.SSHException, EOFError) as exc:
            raise ssh_session_error(exc) from None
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
                try:
                    d = devnode_status()
                    log(f"cat /dev/qnxpulse OK (native resource manager): policy {d.get('policy')}, "
                        f"{d['rtt']['samples_total']} samples")
                except (PulseError, OSError, KeyError, TypeError) as exc:
                    log(f"note: /dev/qnxpulse not available ({exc}); TCP interface is unaffected")
                return 0
            except OSError:
                pass
        time.sleep(1)
    raise PulseError("agent did not answer on the forwarded port")


def devnode_status(write: str | None = None) -> dict:
    """Talk to the native resource manager /dev/qnxpulse from inside the VM (over SSH)."""
    c = ssh_connect(10)
    try:
        if write:
            out = run_remote(c, f"echo '{write}' > /dev/qnxpulse")
            if out.strip():
                raise PulseError(f"write to /dev/qnxpulse failed: {out.strip()}")
            time.sleep(0.3)
        raw = run_remote(c, "cat /dev/qnxpulse")
    finally:
        c.close()
    if not raw.strip():
        raise PulseError("/dev/qnxpulse returned nothing (is the agent running as root?)")
    if not raw.lstrip().startswith("{"):
        raise PulseError("/dev/qnxpulse not available: " + raw.strip().splitlines()[0])
    return parse_agent_json(raw.strip())


def cmd_dev(a) -> int:
    d = devnode_status(a.write)
    rtt = d.get("rtt")
    if not isinstance(rtt, dict):
        raise PulseError("malformed STATS payload from /dev/qnxpulse")
    for k in ("samples_total", "p50_ns", "p99_ns"):
        require_num(rtt, k, "/dev/qnxpulse")
    print("  /dev/qnxpulse (native QNX resource manager) answers `cat`:")
    print(f"    agent {d.get('version')}  policy {d.get('policy')} prio {d.get('priority')}  "
          f"samples {rtt.get('samples_total')}  p50 {rtt.get('p50_ns', 0) / 1000:.1f} us  "
          f"p99 {rtt.get('p99_ns', 0) / 1000:.1f} us")
    return 0


# ---- agent client -----------------------------------------------------------
def parse_agent_json(raw):
    """Parse one JSON document from the agent; PulseError (no traceback) if malformed."""
    try:
        doc = json.loads(raw)
    except ValueError:                          # includes json.JSONDecodeError
        raise PulseError("invalid or truncated JSON response from agent") from None
    if not isinstance(doc, dict):
        raise PulseError("invalid or truncated JSON response from agent")
    return doc


def query_stats(timeout: float = 5.0) -> dict:
    with socket.create_connection(("127.0.0.1", AGENT_PORT), timeout=timeout) as s:
        s.sendall(b"STATS\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                raise OSError("agent closed the connection")
            buf += chunk
    return parse_agent_json(buf)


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
                    yield parse_agent_json(line)


def send_burst(ms: int = 5000, payload: int = 4096) -> dict:
    with socket.create_connection(("127.0.0.1", AGENT_PORT), timeout=5) as s:
        s.sendall(f"BURST {ms} {payload}\n".encode())
        return parse_agent_json(s.makefile().readline())


def print_reply(resp: dict) -> int:
    """Print an agent reply; exit code 1 if it carries an "error"."""
    print(json.dumps(resp))
    return 1 if "error" in resp else 0


def cmd_burst(a) -> int:
    return print_reply(send_burst(a.ms, a.payload))


def agent_cmd(line: str, timeout: float = 15.0) -> dict:
    """Send one command line to the agent and return its JSON reply."""
    with socket.create_connection(("127.0.0.1", AGENT_PORT), timeout=timeout) as s:
        s.sendall(line.encode() + b"\n")
        return parse_agent_json(s.makefile().readline())


def cmd_policy(a) -> int:
    return print_reply(agent_cmd(f"POLICY {a.policy}"))


def cmd_stress(_a) -> int:
    return print_reply(agent_cmd("STRESS_CPU"))


def require_num(obj, key: str, ctx: str):
    """obj[key] must exist and be a real number (bool is rejected); PulseError otherwise."""
    if (not isinstance(obj, dict) or key not in obj
            or not isinstance(obj[key], (int, float)) or isinstance(obj[key], bool)):
        raise PulseError(f"malformed {ctx} payload from agent (invalid or missing '{key}')")
    return obj[key]


def priority_result(resp: dict) -> dict:
    """Validated priority_test payload, or PulseError."""
    ctx = "priority_test"
    if "error" in resp:
        raise PulseError(str(resp["error"]))
    r = resp.get("priority_test")
    if isinstance(r, dict) and "error" in r:
        raise PulseError(str(r["error"]))
    if (not isinstance(r, dict) or not isinstance(r.get("trials"), list) or len(r["trials"]) < 3
            or not all(isinstance(t, dict) and isinstance(t.get("name"), str) for t in r["trials"])):
        raise PulseError("malformed priority_test payload from agent")
    for t in r["trials"]:
        for k in ("min_us", "mean_us", "max_us", "server_prio_seen"):
            require_num(t, k, ctx)
    if not isinstance(r.get("inversion_avoided"), bool):
        raise PulseError("malformed priority_test payload from agent (invalid or missing 'inversion_avoided')")
    require_num(r, "slowdown_without_inheritance", ctx)
    for k in ("speedup_ratio", "ratio"):
        if k in r:
            require_num(r, k, ctx)
    if not isinstance(r.get("verdict"), str):
        raise PulseError("malformed priority_test payload from agent (invalid or missing 'verdict')")
    return r


WAKEUP_KEYS = ("period_us", "samples", "priority", "min_jitter_us", "mean_jitter_us", "stddev_us",
               "p50_jitter_us", "p99_jitter_us", "max_jitter_us")


def wakeup_result(resp: dict) -> dict:
    """Validated wakeup_test payload, or PulseError."""
    if "error" in resp:
        raise PulseError(str(resp["error"]))
    w = resp.get("wakeup_test")
    if isinstance(w, dict) and "error" in w:
        raise PulseError("wakeup test: " + str(w["error"]))
    if not isinstance(w, dict):
        raise PulseError("malformed wakeup_test payload from agent")
    for k in WAKEUP_KEYS:
        require_num(w, k, "wakeup_test")
    return w


RTT_KEYS = ("samples_total", "p50_ns", "p90_ns", "p99_ns", "p999_ns", "mean_ns", "stddev_ns",
            "min_ns", "max_ns", "window_min_ns", "window_max_ns", "jitter_ns", "policy_window")


def stats_for_audit(st: dict) -> dict:
    """Validate a STATS document for `audit`; returns the rtt dict."""
    if not isinstance(st, dict):
        raise PulseError("malformed STATS payload from agent")
    if not isinstance(st.get("policy"), str) or not st["policy"]:
        raise PulseError("malformed STATS payload from agent (invalid or missing 'policy')")
    if not isinstance(st.get("priority"), int) or isinstance(st.get("priority"), bool):
        raise PulseError("malformed STATS payload from agent (invalid or missing 'priority')")
    if "version" not in st or not isinstance(st["version"], str):
        st["version"] = "unknown"
    rtt = st.get("rtt")
    if not isinstance(rtt, dict):
        raise PulseError("malformed STATS payload from agent")
    for k in RTT_KEYS:
        require_num(rtt, k, "STATS")
    return rtt


def cmd_priority(_a) -> int:
    r = priority_result(agent_cmd("PRIORITY_TEST", 60))
    for t in r["trials"]:
        print(f"  {t['name']:<68} min {t['min_us']:8.1f}  mean {t['mean_us']:8.1f}  "
              f"max {t['max_us']:8.1f} us   server prio {t['server_prio_seen']}")
    print(f"\n  inversion avoided: {r['inversion_avoided']}  "
          f"(max latency x{r['slowdown_without_inheritance']} without inheritance)")
    print(f"  {r['verdict']}")
    return 0


def cmd_wakeup(a) -> int:
    w = wakeup_result(agent_cmd(f"WAKEUP_TEST {a.period_us} {a.samples}", 60))
    print(f"  kernel timer wake-up jitter  (period {w['period_us']} us, {w['samples']} samples, "
          f"SCHED_FIFO prio {w['priority']})")
    for k, label in (("min_jitter_us", "min"), ("mean_jitter_us", "mean"), ("stddev_us", "stddev"),
                     ("p50_jitter_us", "p50"), ("p99_jitter_us", "p99"), ("max_jitter_us", "max")):
        print(f"    {label:<7} {w[k]:10.2f} us")
    return 0


PROFILES = {
    "qemu": {"label": "QEMU/WHPX Virtualized CI",
             "deadline_us": 4500.0, "max_wakeup_p99": 3500.0, "max_ipc_p99": 350.0},
    "hardware": {"label": "Target Hardware",
                 "deadline_us": 1000.0, "max_wakeup_p99": 250.0, "max_ipc_p99": 150.0},
}


def cmd_audit(a) -> int:
    """Determinism gate: R_wcrt = J_wakeup(p99) + C_ipc(p99) + B_service; slack = deadline - R_wcrt."""
    prof = PROFILES[a.profile]
    for k in ("deadline_us", "max_wakeup_p99", "max_ipc_p99"):    # explicit flags override the profile
        if getattr(a, k) is None:
            setattr(a, k, prof[k])
    log(f"profile {a.profile}: deadline {a.deadline_us:g} us, wake-up p99 <= {a.max_wakeup_p99:g} us, "
        f"IPC p99 <= {a.max_ipc_p99:g} us")
    log("POLICY FIFO")
    pol = agent_cmd("POLICY FIFO")
    if not pol.get("ok"):
        raise PulseError(f"cannot switch to SCHED_FIFO: {pol.get('error', pol)}")
    if a.with_stress:
        log("STRESS_CPU (5 s): 4 CPU hogs + IPC burst")
        agent_cmd("STRESS_CPU")
        time.sleep(0.3)
    log(f"WAKEUP_TEST {a.wakeup_period_us} {a.wakeup_samples}")
    wk = wakeup_result(agent_cmd(f"WAKEUP_TEST {a.wakeup_period_us} {a.wakeup_samples}", 60))
    log("PRIORITY_TEST")
    pt = priority_result(agent_cmd("PRIORITY_TEST", 90))
    if a.with_stress:
        time.sleep(5.3)                       # let the stress window end so its samples are in the ring
    st = query_stats()
    rtt = stats_for_audit(st)
    c_ipc = rtt["p99_ns"] / 1000.0
    j_wk = wk["p99_jitter_us"]
    trial = pt["trials"][1]                   # inheritance ON, medium hog running
    b_srv = trial["max_us"]
    r_wcrt = j_wk + c_ipc + b_srv
    slack = a.deadline_us - r_wcrt
    avoided = bool(pt.get("inversion_avoided"))

    checks = [
        ("IPC p99 <= %g us" % a.max_ipc_p99, c_ipc <= a.max_ipc_p99, f"{c_ipc:.1f} us"),
        ("wake-up p99 <= %g us" % a.max_wakeup_p99, j_wk <= a.max_wakeup_p99, f"{j_wk:.1f} us"),
        ("safety slack >= 0", slack >= 0, f"{slack:.1f} us"),
        ("priority inversion avoided", avoided, str(avoided)),
    ]
    ok = all(c[1] for c in checks)

    line = "=" * 74
    print(f"\n{line}\n  qnx-pulse  DETERMINISM CERTIFICATION   (QNX SDP 8.0, agent {st['version']})\n{line}")
    print(f"  Target Profile         : {prof['label']}  (--profile {a.profile})")
    print(f"  policy under test      : {st['policy']} prio {st['priority']}   "
          f"stress: {'CPU x4 + IPC burst' if a.with_stress else 'none'}")
    print(f"  IPC samples (FIFO only): {rtt['policy_window']}   wake-up samples: {wk['samples']} @ {wk['period_us']} us")
    print("-" * 74)
    print(f"  J_wakeup  (timer->pulse p99)     {j_wk:10.1f} us   (max {wk['max_jitter_us']:.1f}, stddev {wk['stddev_us']:.1f})")
    print(f"  C_ipc     (MsgSend RTT p99)      {c_ipc:10.1f} us   (p50 {rtt['p50_ns']/1000:.1f}, max {rtt['window_max_ns']/1000:.1f})")
    b_noinh = pt["trials"][2]["max_us"]
    gain = b_noinh / b_srv if b_srv else 0.0
    print(f"  B_service (inheritance on, max)  {b_srv:10.1f} us   (no inheritance: {b_noinh:.1f} us)")
    print(f"  Priority-inheritance gain        {b_noinh:.1f} us / {b_srv:.1f} us = {gain:.1f}x")
    print("-" * 74)
    print(f"  R_wcrt = J + C + B               {r_wcrt:10.1f} us")
    print(f"  deadline                         {a.deadline_us:10.1f} us")
    print(f"  SAFETY SLACK                     {slack:10.1f} us")
    print("-" * 74)
    for name, passed, val in checks:
        print(f"  [{'PASS' if passed else 'FAIL'}] {name:<34} measured {val}")
    print(line)
    print("  [PASS] CERTIFIED DETERMINISTIC (exit=0)" if ok else "  [FAIL] NOT DETERMINISTIC (exit=1)")
    print(line)

    report = {
        "verdict": "PASS" if ok else "FAIL",
        "profile": a.profile,
        "inheritance_gain_x": round(gain, 1),
        "thresholds": {"deadline_us": a.deadline_us, "max_ipc_p99_us": a.max_ipc_p99,
                       "max_wakeup_p99_us": a.max_wakeup_p99, "with_stress": a.with_stress},
        "wcrt": {"j_wakeup_p99_us": j_wk, "c_ipc_p99_us": c_ipc, "b_service_us": b_srv,
                 "r_wcrt_us": r_wcrt, "safety_slack_us": slack},
        "checks": [{"name": n, "pass": p_, "measured": v} for n, p_, v in checks],
        "wakeup_test": wk, "priority_test": pt,
        "rtt": {k: rtt[k] for k in ("p50_ns", "p90_ns", "p99_ns", "p999_ns", "mean_ns", "stddev_ns",
                                     "window_min_ns", "window_max_ns", "jitter_ns", "policy_window")},
        "agent": {"version": st.get("version"), "policy": st["policy"], "priority": st["priority"]},
        "timestamp_ns": st.get("timestamp_ns"),
    }
    if a.json_out:
        try:
            Path(a.json_out).write_text(json.dumps(report, indent=2), encoding="utf-8")
        except OSError as exc:
            raise PulseError(f"failed to write audit report to {a.json_out}: {exc}") from None
        log(f"report written to {a.json_out}")
    return 0 if ok else 1


def cmd_stats(_a) -> int:
    d = query_stats()
    if not isinstance(d, dict):
        raise PulseError("malformed STATS payload from agent")
    if "error" in d:
        print(json.dumps(d, indent=2))
        return 1
    if not isinstance(d.get("rtt"), dict):
        raise PulseError("malformed STATS payload from agent")
    print(json.dumps(d, indent=2))
    return 0


def spark(vals, width=60) -> str:
    bars = "▁▂▃▄▅▆▇█"
    vals = vals[-width:]
    if not vals:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1
    return "".join(bars[int((v - lo) / span * (len(bars) - 1))] for v in vals)


def validate_watch(d: dict):
    """Validate the fields `watch` renders; PulseError instead of KeyError/TypeError."""
    r, s_, ch = d.get("rtt"), d.get("system"), d.get("channel")
    if not isinstance(r, dict) or not isinstance(s_, dict) or not isinstance(ch, dict):
        raise PulseError("malformed STATS payload from agent")
    for k in ("last_ns", "p50_ns", "p99_ns", "p999_ns", "window_min_ns", "window_max_ns",
              "jitter_ns", "stddev_ns", "samples_total", "errors"):
        require_num(r, k, "STATS")
    if (not isinstance(r.get("recent_us"), list)
            or not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in r["recent_us"])):
        raise PulseError("malformed STATS payload from agent (invalid or missing 'recent_us')")
    for k in ("processes", "threads", "cpus", "mem_free_bytes", "mem_total_bytes", "uptime_s"):
        require_num(s_, k, "STATS")
    if "rt_sched" not in ch:
        raise PulseError("malformed STATS payload from agent (invalid or missing 'rt_sched')")
    return r, s_


def cmd_watch(a) -> int:
    try:
        for d in stream_stats(a.period):
            r, s = validate_watch(d)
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


AGENT_COMMANDS = {"stats", "watch", "policy", "stress", "priority-test", "burst", "wakeup-test", "audit"}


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
    wt = add("wakeup-test", cmd_wakeup, "WAKEUP_TEST: kernel timer -> pulse wake-up jitter")
    wt.add_argument("--period-us", type=int, default=500)
    wt.add_argument("--samples", type=int, default=200)
    au = add("audit", cmd_audit, "determinism gate (WCRT + safety slack); exit 0 = PASS, 1 = FAIL")
    au.add_argument("--profile", choices=sorted(PROFILES), default="qemu",
                    help="budget preset: qemu (default: 4500/3500/350 us) or hardware (1000/250/150 us)")
    au.add_argument("--deadline-us", type=float, default=None, help="override the profile deadline")
    au.add_argument("--max-ipc-p99", type=float, default=None, help="override the profile IPC p99 limit")
    au.add_argument("--max-wakeup-p99", type=float, default=None, help="override the profile wake-up p99 limit")
    au.add_argument("--wakeup-period-us", type=int, default=500)
    au.add_argument("--wakeup-samples", type=int, default=200)
    au.add_argument("--with-stress", action="store_true", help="run STRESS_CPU (5 s) during the measurement")
    au.add_argument("--json-out", default=None, help="write the full report to this file")
    dv = add("dev", cmd_dev, "check the native /dev/qnxpulse resource manager (cat/echo inside the VM)")
    dv.add_argument("--write", default=None, metavar="CMD",
                    help='first run: echo "CMD" > /dev/qnxpulse (e.g. "policy other", "stress 1", "burst")')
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
    except (ConnectionError, TimeoutError, socket.timeout, OSError) as e:
        if getattr(a, "cmd", "") in AGENT_COMMANDS:
            print(f"error: cannot connect to qnx-pulse agent on 127.0.0.1:{AGENT_PORT} "
                  "(is the QNX VM running? Run 'python cli/qnx_pulse.py up' first)", file=sys.stderr)
        else:
            print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
