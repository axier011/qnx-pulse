"""qnx-pulse web dashboard (Flask).

Run:  python dashboard/app.py          (or: python cli/qnx_pulse.py dashboard)
Open: http://127.0.0.1:8765

Endpoints
  GET  /              single-page UI (static/index.html, no external assets)
  GET  /api/status    {qemu, agent{version,samples,uid,policy}, job}
  GET  /api/stats     one JSON sample straight from the QNX agent
  GET  /api/stream    Server-Sent Events, one agent sample per event
  POST /api/policy    {"policy": "fifo"|"other"}  hot-switch the measuring threads' scheduling policy
  POST /api/stress    4 CPU hogs + IPC burst for 5 s (STRESS_CPU)
  POST /api/priority-test   priority-inheritance experiment (blocks ~1 s, returns the result)
  GET  /api/report    downloadable JSON report (telemetry + last priority test)
  POST /api/burst     5 s stress burst (back-to-back MsgSend, 4096 B payload)
  POST /api/up        build + boot QNX in QEMU + deploy pulse_agent (background job)
  POST /api/down      stop agent + QEMU
"""
from __future__ import annotations

import argparse
import functools
import hmac
import json
import os
import sys
import threading
import time
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_from_directory

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "cli"))
import qnx_pulse as core  # noqa: E402

_job = {"state": "idle", "log": [], "error": None}
_job_lock = threading.Lock()


def _job_log(msg: str) -> None:
    _job["log"] = (_job["log"] + [msg])[-40:]


def _run_job(name: str, fn) -> bool:
    with _job_lock:
        if _job["state"] == "running":
            return False
        _job.update(state="running", log=[f"{name}: started"], error=None)

    def work():
        try:
            fn()
            _job["state"] = "done"
            _job_log(f"{name}: done")
        except Exception as e:          # noqa: BLE001
            _job.update(state="error", error=str(e))
            _job_log(f"{name}: FAILED {e}")

    threading.Thread(target=work, daemon=True).start()
    return True


def _up() -> None:
    ns = argparse.Namespace(memory="2G", cpus=4, timeout=240, persist=False,
                            interval=50, payload=64, prio=20, root=True)
    _job_log("building agent (qcc -Vgcc_ntox86_64)")
    core.cmd_build(ns)
    _job_log("booting QNX 8.0 in QEMU")
    core.cmd_boot(ns)
    _job_log("deploying pulse_agent")
    core.cmd_deploy(ns)


def _down() -> None:
    core.cmd_down(argparse.Namespace())


def _admin_token() -> str:
    return os.environ.get("QNX_PULSE_ADMIN_TOKEN", "")


def _public_demo() -> bool:
    return os.environ.get("QNX_PULSE_PUBLIC_DEMO", "").strip().lower() in ("1", "true", "yes", "on")


def _presented_token() -> str:
    auth = request.headers.get("Authorization", "")
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return request.headers.get("X-QNX-Pulse-Token", "").strip()


def protected(destructive: bool = False):
    """Guard a mutating endpoint.

    QNX_PULSE_ADMIN_TOKEN set -> the token is required (401 if missing, 403 if wrong).
    QNX_PULSE_PUBLIC_DEMO=1 without a token -> destructive endpoints (up/down) answer 403.
    Neither set -> unchanged local behaviour.
    """
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            token = _admin_token()
            if token:
                given = _presented_token()
                if not given:
                    return jsonify(error="admin token required (X-QNX-Pulse-Token or Authorization: Bearer)"), 401
                if not hmac.compare_digest(given.encode(), token.encode()):
                    return jsonify(error="invalid admin token"), 403
            elif destructive and _public_demo():
                return jsonify(error="disabled in public demo mode"), 403
            return fn(*a, **kw)
        return wrapper
    return deco


def _agent_error(e: Exception):
    """Clean JSON error: 502 for a malformed agent reply, 503 when the agent is unreachable."""
    bad_payload = isinstance(e, (core.PulseError, ValueError))
    return jsonify(error=str(e)), (502 if bad_payload else 503)


def _validate_stats_payload(data) -> bool:
    """True if a STATS document has the fields the dashboard chart needs."""
    return (isinstance(data, dict) and isinstance(data.get("rtt"), dict)
            and isinstance(data["rtt"].get("recent_us"), list)
            and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in data["rtt"]["recent_us"])
            and isinstance(data["rtt"].get("recent_policy"), (list, str))
            and isinstance(data.get("channel"), dict) and isinstance(data.get("system"), dict)
            and isinstance(data.get("top_processes"), list))


def create_app() -> Flask:
    app = Flask(__name__, static_folder=None)

    @app.get("/")
    def index():
        return send_from_directory(HERE / "static", "index.html")

    @app.get("/api/status")
    def status():
        agent = None
        try:
            d = core.query_stats(2)
            agent = {"version": d["version"], "samples": d["rtt"]["samples_total"],
                     "uid": d.get("uid"), "policy": d.get("policy")}
        except Exception:               # noqa: BLE001
            pass
        return jsonify(qemu=bool(core.qemu_pid()), agent=agent, job=_job)

    @app.get("/api/stats")
    def stats():
        try:
            d = core.query_stats()
        except (OSError, ValueError, core.PulseError) as e:
            return _agent_error(e)
        if not _validate_stats_payload(d):
            return jsonify(error="malformed STATS payload from agent"), 502
        return jsonify(d)

    @app.get("/favicon.ico")
    def favicon():
        return "", 204

    @app.get("/api/stream")
    def stream():
        def gen():
            while True:
                try:
                    for d in core.stream_stats(250):
                        if not _validate_stats_payload(d):
                            raise core.PulseError("malformed STATS payload from agent")
                        yield f"data: {json.dumps(d, separators=(',', ':'))}\n\n"
                except (OSError, ValueError, core.PulseError) as e:
                    yield f"event: agent_down\ndata: {json.dumps({'error': str(e)})}\n\n"
                    time.sleep(2)
        return Response(gen(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/burst")
    @protected()
    def burst():
        try:
            return jsonify(core.send_burst(5000, 4096))
        except (OSError, ValueError, core.PulseError) as e:
            return _agent_error(e)

    def _agent(line: str, timeout: float = 15.0):
        try:
            return jsonify(core.agent_cmd(line, timeout))
        except (OSError, ValueError, core.PulseError) as e:
            return _agent_error(e)

    @app.post("/api/policy")
    @protected()
    def policy():
        want = str((request.get_json(silent=True) or {}).get("policy", "")).lower()
        if want not in ("fifo", "other"):
            return jsonify(error="policy must be 'fifo' or 'other'"), 400
        return _agent("POLICY " + want)

    @app.post("/api/stress")
    @protected()
    def stress():
        return _agent("STRESS_CPU")

    @app.post("/api/priority-test")
    @protected()
    def priority_test():
        return _agent("PRIORITY_TEST", 60)

    @app.get("/api/report")
    def report():
        try:
            d = core.query_stats()
        except (OSError, ValueError, core.PulseError) as e:
            return _agent_error(e)
        # the priority-test result lives only at the top level (not duplicated inside "agent")
        priority_test = d.pop("priority_test", None)
        body = {"generated_by": "qnx-pulse", "generated_at_epoch": time.time(),
                "agent": d, "priority_test": priority_test}
        return Response(json.dumps(body, indent=2), mimetype="application/json",
                        headers={"Content-Disposition": "attachment; filename=qnx-pulse-report.json"})

    @app.post("/api/up")
    @protected(destructive=True)
    def up():
        if not _run_job("up", _up):
            return jsonify(started=False, error="another job is already running"), 409
        return jsonify(started=True), 202

    @app.post("/api/down")
    @protected(destructive=True)
    def down():
        if not _run_job("down", _down):
            return jsonify(started=False, error="another job is already running"), 409
        return jsonify(started=True), 202

    return app


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    create_app().run(host=args.host, port=args.port, threaded=True)
