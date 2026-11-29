"""Flask duty-drill web app.

Two roles in one process would defeat the point, so this module only starts
the *controller*.  The PDU/host side runs in ``powerdrill.simulator`` as a
separate HTTP service (see docker-compose.yml).

Pages
-----
``GET /``             the drill board
``GET /api/state``    full snapshot (polled by the page)
``POST /api/config``  configure 2..6 hosts + cap + deadline
``POST /api/start``   compute the plan; close only if every host is in time
``POST /api/tick``    advance the simulated clock by N seconds
``POST /api/delay``   make one host take a few extra seconds
``POST /api/request`` send real HTTP test traffic to probe-passed hosts
``POST /api/reset``   clear the exercise
"""

from __future__ import annotations

import os
import sys

from flask import Flask, jsonify, render_template, request

if __package__ in (None, ""):  # allows `python powerdrill/app.py`
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from powerdrill.drill import Drill, SimulatorClient
    from powerdrill.engine import HostSpec
else:
    from .drill import Drill, SimulatorClient
    from .engine import HostSpec

SIM_URL = os.environ.get("PDU_SIM_URL", "http://127.0.0.1:8001").rstrip("/")
app = Flask(__name__)
DRILL = Drill(SimulatorClient(SIM_URL))


class BadInput(ValueError):
    pass


def _json():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise BadInput("请求体必须是 JSON 对象")
    return body


@app.errorhandler(BadInput)
def _bad_input(exc):
    return jsonify({"ok": False, "error": str(exc)}), 400


@app.errorhandler(ValueError)
def _value_error(exc):
    return jsonify({"ok": False, "error": str(exc)}), 400


@app.errorhandler(405)
def _method_not_allowed(exc):
    return jsonify({"ok": False, "error": "方法不允许"}), 405


@app.errorhandler(404)
def _not_found(exc):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "接口不存在"}), 404
    return exc


@app.get("/")
def index():
    return render_template("index.html", sim_url=SIM_URL)


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "role": "drill-web"})


@app.get("/api/state")
def api_state():
    return jsonify({"ok": True, **DRILL.snapshot()})


@app.post("/api/config")
def api_config():
    body = _json()
    raw_hosts = body.get("hosts")
    if not isinstance(raw_hosts, list):
        raise BadInput("hosts 必须是数组")
    try:
        specs = [
            HostSpec(
                name=str(h["name"]).strip(),
                start_w=float(h["start_w"]),
                start_s=int(h["start_s"]),
                steady_w=float(h["steady_w"]),
            )
            for h in raw_hosts
        ]
    except (KeyError, TypeError, ValueError) as exc:
        raise BadInput(f"主机参数不合法：{exc}") from exc
    try:
        cap = float(body["cap_w"])
        deadline = int(body["deadline"])
    except (KeyError, TypeError, ValueError) as exc:
        raise BadInput(f"机柜上限/复电时限不合法：{exc}") from exc
    return jsonify({"ok": True, **DRILL.configure(specs, cap, deadline)})


@app.post("/api/start")
def api_start():
    return jsonify(DRILL.start())


@app.post("/api/preview")
def api_preview():
    return jsonify({"ok": True, **DRILL.preview()})


@app.post("/api/tick")
def api_tick():
    body = request.get_json(silent=True) or {}
    seconds = body.get("seconds", 1)
    try:
        seconds = int(seconds)
    except (TypeError, ValueError) as exc:
        raise BadInput("seconds 必须是整数") from exc
    return jsonify({"ok": True, **DRILL.tick(seconds)})


@app.post("/api/delay")
def api_delay():
    body = _json()
    name = body.get("host")
    if not isinstance(name, str) or not name:
        raise BadInput("host 必填")
    try:
        extra = int(body.get("seconds", 3))
    except (TypeError, ValueError) as exc:
        raise BadInput("seconds 必须是整数") from exc
    return jsonify({"ok": True, **DRILL.delay(name, extra)})


@app.post("/api/request")
def api_request():
    body = request.get_json(silent=True) or {}
    name = body.get("host")
    if name is not None and not isinstance(name, str):
        raise BadInput("host 必须是字符串")
    try:
        result = DRILL.test_request(name)
    except Exception as exc:  # simulator down should not 500 the page
        return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 502
    return jsonify({"ok": True, **result})


@app.post("/api/reset")
def api_reset():
    return jsonify({"ok": True, **DRILL.reset()})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, threaded=True)
