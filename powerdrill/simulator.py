"""Stand-alone PDU / host simulator service.

This is the "配电端 + 主机" side of the drill.  It runs as its own HTTP service
(separate container under docker compose) and knows nothing about the drill
controller's plan.  Its only jobs:

* keep the authoritative breaker state and enforce the rack power cap -- a
  close that would exceed the cap is refused with HTTP 409;
* answer liveness probes (探活), but a host only reports alive once its startup
  window has actually elapsed at the caller-reported drill second;
* keep counting a switched-on, not-yet-settled host at its startup wattage
  (探活通过前仍按启动瓦数计);
* gate the switch-to-steady (settle) behind the same cap: passing the probe
  only marks the host *eligible*; settling is an actual load change, so a batch
  settle is applied atomically and refused (409) whenever the resulting draw,
  now or in the projected future, would exceed the cap;
* accept real HTTP test requests only from probe-passed, settled hosts;
* report its own observed power timeline / peak, independent of the
  controller.  The peak is taken from the samples this service really measured
  (including every settle/close transition), never recomputed analytically, so
  a momentary over-cap draw can never be hidden by endpoint arithmetic.

The service takes the drill second ``t`` as an explicit parameter, because the
drill clock is advanced by the operator, not by wall time.  Passing ``t`` also
lets the breaker do a forward projection: it refuses a close whose whole
startup interval would later push the rack over the cap, not just one whose
instantaneous load does.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from flask import Flask, jsonify, request

app = Flask(__name__)
LOCK = threading.RLock()


@dataclass
class Host:
    name: str
    start_w: float
    start_s: int
    steady_w: float
    on: bool = False
    on_at: Optional[int] = None
    settled: bool = False          # probe passed -> steady draw
    probe_ok: bool = False
    serving: bool = False
    accepted: int = 0
    note: str = ""

    def draw(self, t: float) -> float:
        if not self.on:
            return 0.0
        if not self.settled:
            # No probe yet: still counted at startup wattage, indefinitely.
            return self.start_w
        if self.on_at is not None and t < self.on_at + self.start_s:
            return self.start_w
        return self.steady_w

    def to_dict(self, t: float) -> dict:
        return {
            "name": self.name,
            "start_w": self.start_w,
            "start_s": self.start_s,
            "steady_w": self.steady_w,
            "on": self.on,
            "on_at": self.on_at,
            "settled": self.settled,
            "probe_ok": self.probe_ok,
            "serving": self.serving,
            "accepted": self.accepted,
            "draw_w": self.draw(t),
            "note": self.note,
        }


@dataclass
class State:
    cap_w: Optional[float] = None
    hosts: Dict[str, Host] = field(default_factory=dict)
    now: int = 0
    samples: List[dict] = field(default_factory=list)
    log: List[dict] = field(default_factory=list)
    refused: int = 0
    settle_refused: int = 0

    def log_event(self, kind: str, text: str) -> None:
        self.log.append({"t": self.now, "kind": kind, "text": text})
        del self.log[:-500]


STATE = State()


def _load_at(st: State, t: float) -> float:
    return sum(h.draw(t) for h in st.hosts.values())


def _peak(st: State, upto: int) -> tuple:
    """Peak the PDU actually measured on [0, upto].

    Only real samples count: every breaker close / settle / delay leaves one,
    including intermediate states inside a multi-host transition.  The value
    therefore reflects what the rack truly drew rather than an analytical
    reconstruction that might miss a momentary breach.
    """
    peak, at = 0.0, 0
    for s in st.samples:
        if s["t"] <= upto and s["w"] > peak:
            peak, at = s["w"], s["t"]
    return peak, at


def _sample(st: State) -> None:
    st.samples.append({"t": st.now, "w": round(_load_at(st, st.now), 1)})
    del st.samples[:-2000]


def _touch(st: State, t: int) -> None:
    st.now = max(st.now, int(t))
    _sample(st)


def _candidate_draw(candidate: Host, t: int, p: int) -> float:
    """Draw of the candidate if it were closed at t."""
    if p < t:
        return 0.0
    if p < t + candidate.start_s:
        return candidate.start_w
    return candidate.steady_w


def _proj_draw(h: Host, p: int) -> float:
    """Forecast draw for an already-on host.

    For the past and present we use the real draw (an unsettled host keeps
    charging its startup wattage).  For the future we assume the host will
    pass its probe once its startup window ends, so it drops to steady.
    """
    if not h.on:
        return 0.0
    if p <= STATE.now:
        return h.draw(p)
    if not h.settled and h.on_at is not None and p < h.on_at + h.start_s:
        return h.start_w
    return h.steady_w


def _projected_peak(st: State, candidate: Host, t: int) -> tuple:
    """Peak from t forward if the candidate were closed at t.

    Used as a pre-flight check so the PDU refuses a close that is safe this
    instant but would break the cap a second later while the candidate surges.
    """
    horizon = t + max([h.start_s for h in st.hosts.values()] + [candidate.start_s]) + 1
    points = {t, horizon, t + candidate.start_s}
    for h in st.hosts.values():
        if h.on and h.on_at is not None:
            points.add(h.on_at)
            points.add(h.on_at + h.start_s)
    best, at = 0.0, t
    for p in sorted(x for x in points if t <= x <= horizon):
        v = sum(_proj_draw(h, p) for h in st.hosts.values()) + _candidate_draw(candidate, t, p)
        if v > best:
            best, at = v, p
    return best, at


def _err(status: int, reason: str, **extra):
    return jsonify({"ok": False, "reason": reason, **extra}), status


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "role": "pdu-simulator"})


@app.post("/api/reset")
def reset():
    with LOCK:
        body = request.get_json(silent=True) or {}
        STATE.cap_w = body.get("cap_w")
        STATE.hosts = {}
        for spec in body.get("hosts") or []:
            try:
                h = Host(
                    name=str(spec["name"]),
                    start_w=float(spec["start_w"]),
                    start_s=int(spec["start_s"]),
                    steady_w=float(spec["steady_w"]),
                )
            except (KeyError, TypeError, ValueError):
                return _err(400, "hosts 配置不合法")
            STATE.hosts[h.name] = h
        STATE.now = 0
        STATE.samples = [{"t": 0, "w": 0.0}]
        STATE.log = []
        STATE.refused = 0
        STATE.settle_refused = 0
        STATE.log_event("复位", f"上限 {STATE.cap_w}，主机 {len(STATE.hosts)} 台")
        return jsonify({"ok": True, "state": _state()})


@app.post("/api/breaker/close")
def close_breaker():
    with LOCK:
        body = request.get_json(silent=True) or {}
        name = body.get("host")
        t = int(body.get("t", STATE.now))
        st = STATE
        if STATE.cap_w is None:
            return _err(409, "配电端尚未设置功率上限，拒绝合闸")
        h = STATE.hosts.get(name)
        if h is None:
            return _err(404, f"未知主机 {name!r}")
        if h.on:
            return _err(409, f"主机 {name} 已合闸")
        # Allow the caller to override the watts it will actually apply; the
        # PDU uses the values the request declares, not a cached plan.
        try:
            h.start_w = float(body.get("start_w", h.start_w))
            h.steady_w = float(body.get("steady_w", h.steady_w))
            if body.get("start_s") is not None:
                h.start_s = int(body["start_s"])
        except (TypeError, ValueError):
            return _err(400, "瓦数/启动秒数不合法")
        if h.start_s <= 0:
            return _err(400, "启动秒数必须为正整数")

        _touch(st, t)
        instant = _load_at(st, t) + h.start_w
        projected, at = _projected_peak(st, h, t)
        if instant > STATE.cap_w + 1e-9:
            STATE.refused += 1
            h.note = f"合闸被拒：瞬时 {instant:.0f}W > 上限 {STATE.cap_w:.0f}W"
            STATE.log_event("拒绝", f"{name} 合闸被拒：瞬时 {instant:.0f}W 超过上限")
            return _err(
                409,
                f"瞬时负载 {instant:.0f}W 超过机柜上限 {STATE.cap_w:.0f}W",
                instantaneous_w=instant, projected_w=projected, cap_w=STATE.cap_w,
            )
        if projected > STATE.cap_w + 1e-9:
            STATE.refused += 1
            later_peak, later_at = projected, at
            h.note = f"合闸被拒：后续投影峰值 {later_peak:.0f}W@{later_at}s > 上限"
            STATE.log_event("拒绝", f"{name} 合闸被拒：该时刻合闸会在 {later_at}s 触及 {later_peak:.0f}W")
            return _err(
                409,
                f"此刻合闸会使 {later_at}s 的负载达到 {later_peak:.0f}W，超过机柜上限 {STATE.cap_w:.0f}W",
                instantaneous_w=instant, projected_w=later_peak, cap_w=STATE.cap_w,
            )
        h.on = True
        h.on_at = t
        h.settled = False
        h.probe_ok = False
        h.serving = False
        h.note = "已合闸，启动中"
        STATE.log_event("合闸", f"{name} 合闸，启动 {h.start_w:.0f}W × {h.start_s}s")
        _sample(st)
        return jsonify({
            "ok": True, "host": name, "on_at": t,
            "instantaneous_w": instant,
            "projected_w": projected,
            "projected_at": at,
            "cap_w": STATE.cap_w,
        })


@app.get("/api/hosts/<name>/probe")
def probe(name):
    with LOCK:
        t = int(request.args.get("t", STATE.now))
        h = STATE.hosts.get(name)
        if h is None:
            return _err(404, f"未知主机 {name!r}")
        _touch(STATE, t)
        if not h.on:
            return jsonify({"alive": False, "host": name, "reason": "未合闸"})
        if h.on_at is not None and t < h.on_at + h.start_s:
            return jsonify({
                "alive": False, "host": name,
                "reason": f"启动窗口未结束（{t} < {h.on_at + h.start_s}）",
            })
        if not h.probe_ok:
            h.probe_ok = True
            STATE.log_event("探活", f"{name} 探活通过（t={t}）")
        return jsonify({"alive": True, "host": name, "at": t})


@app.post("/api/hosts/<name>/delay")
def delay(name):
    """A host needs a few more seconds before it can serve traffic.

    The PDU extends the host's startup window.  A host that has not settled
    yet keeps being charged at its startup wattage for the longer window -- the
    rule "未通过探活仍按启动瓦数计" applies to the delay as well.
    """
    with LOCK:
        body = request.get_json(silent=True) or {}
        t = int(body.get("t", STATE.now))
        h = STATE.hosts.get(name)
        if h is None:
            return _err(404, f"未知主机 {name!r}")
        try:
            extra = int(body.get("extra_s"))
        except (TypeError, ValueError):
            return _err(400, "extra_s 必须为正整数")
        if extra < 1:
            return _err(400, "extra_s 必须为正整数")
        if h.settled:
            return _err(409, f"{name} 已就绪，不能延长启动窗口")
        _touch(STATE, t)
        h.start_s += extra
        h.note = f"启动窗口延长 {extra}s，现为 {h.start_s}s（仍按启动瓦数计）"
        STATE.log_event("延迟", f"{name} 启动窗口 +{extra}s -> {h.start_s}s（t={t}）")
        _sample(STATE)
        return jsonify({
            "ok": True, "host": name, "start_s": h.start_s,
            "ready_earliest": (h.on_at + h.start_s) if h.on_at is not None else None,
            "draw_w": h.draw(t),
        })


def _settle_draw(h: Host, settling: set, p: int) -> float:
    """Draw of ``h`` at projection second ``p`` if the hosts in ``settling``
    move to their steady wattage in this operation.

    A host in ``settling`` is known to have reached the end of its startup
    window at the settle second t, and the projection only covers p >= t, so it
    draws steady throughout.  Everyone else keeps the conservative projection.
    """
    if not h.on:
        return 0.0
    if h.settled or h.name in settling:
        return h.steady_w
    return _proj_draw(h, p)


def _settle_projection(st: State, settling: set, t: int) -> tuple:
    """Peak from t forward if ``settling`` dropped to steady at t.

    Same pre-flight idea as the breaker projection: the cap must hold not only
    at t but at every later jump point while the remaining hosts surge.
    """
    horizon = t + max([h.start_s for h in st.hosts.values()] + [1]) + 1
    points = {t, horizon}
    for h in st.hosts.values():
        if h.on and h.on_at is not None:
            points.add(h.on_at)
            points.add(h.on_at + h.start_s)
    best, at = 0.0, t
    for p in sorted(x for x in points if t <= x <= horizon):
        v = sum(_settle_draw(h, settling, p) for h in st.hosts.values())
        if v > best:
            best, at = v, p
    return best, at


def _apply_settle(st: State, names: List[str], t: int) -> dict:
    """Shared, atomic settle logic used by both single and batch endpoints."""
    targets: List[Host] = []
    for name in names:
        h = st.hosts.get(name)
        if h is None:
            return _err(404, f"未知主机 {name!r}")
        if not h.on or h.on_at is None:
            return _err(409, f"{name} 未合闸，不能转入稳态")
        if t < h.on_at + h.start_s:
            return _err(409, f"{name} 启动窗口未结束，不能转入稳态")
        targets.append(h)

    _touch(st, t)
    settling = {h.name for h in targets if not h.settled}
    # Instant draw uses what the rack really carries at t: hosts outside the
    # batch keep their actual draw (an unsettled host still surging counts its
    # startup wattage), only the settling hosts drop to steady right now.
    instant = sum(
        (h.steady_w if h.name in settling else h.draw(t))
        for h in st.hosts.values()
    )
    projected, at = _settle_projection(st, settling, t)
    cap = st.cap_w if st.cap_w is not None else float("inf")
    if instant > cap + 1e-9 or projected > cap + 1e-9:
        st.settle_refused += 1
        which = sorted(settling) or [h.name for h in targets]
        reason = (
            f"转稳态会使负载达到 {max(instant, projected):.0f}W，"
            f"超过机柜上限 {cap:.0f}W（主机 {', '.join(which)} 当秒不转稳态）"
        )
        for h in targets:
            if not h.settled:
                h.note = f"转稳态被拒：{max(instant, projected):.0f}W > 上限 {cap:.0f}W，仍按启动瓦数计"
        st.log_event("拒绝", f"转稳态被拒（{', '.join(which)}）：{max(instant, projected):.0f}W 超过上限")
        _sample(st)
        return _err(
            409, reason, instantaneous_w=instant, projected_w=projected,
            projected_at=at, cap_w=st.cap_w,
        )

    changed = []
    for h in targets:
        if h.settled:
            continue
        h.settled = True
        h.note = f"已转入稳态 {h.steady_w:.0f}W"
        changed.append(h.name)
        st.log_event("稳态", f"{h.name} 转入稳态 {h.steady_w:.0f}W（t={t}）")
    # One sample for the whole atomic transition: no intermediate draw between
    # two hosts of the same batch is ever recorded (or physically assumed).
    _sample(st)
    return {
        "ok": True, "hosts": [h.name for h in targets], "settled": changed,
        "instantaneous_w": instant, "projected_w": projected, "cap_w": st.cap_w,
    }


@app.post("/api/hosts/<name>/settle")
def settle(name):
    with LOCK:
        body = request.get_json(silent=True) or {}
        t = int(body.get("t", STATE.now))
        if STATE.cap_w is None:
            return _err(409, "配电端尚未设置功率上限，拒绝转稳态")
        result = _apply_settle(STATE, [name], t)
        if isinstance(result, tuple):  # error response
            return result
        return jsonify({**result, "host": name, "draw_w": STATE.hosts[name].draw(t)})


@app.post("/api/settle")
def settle_batch():
    """Atomically move every eligible, probe-passed host to steady state.

    All-or-nothing under the cap: either the whole batch settles in one sampled
    transition (same-second switch) or none of them does and the controller has
    to keep them on startup wattage and retry next second.
    """
    with LOCK:
        body = request.get_json(silent=True) or {}
        t = int(body.get("t", STATE.now))
        names = body.get("hosts")
        if names is None:
            names = [h.name for h in STATE.hosts.values()
                     if h.on and h.probe_ok and not h.settled]
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            return _err(400, "hosts 必须是主机名数组")
        if not names:
            _touch(STATE, t)
            _sample(STATE)
            return jsonify({"ok": True, "hosts": [], "settled": [],
                            "instantaneous_w": _load_at(STATE, t),
                            "projected_w": _load_at(STATE, t),
                            "cap_w": STATE.cap_w})
        if STATE.cap_w is None:
            return _err(409, "配电端尚未设置功率上限，拒绝转稳态")
        result = _apply_settle(STATE, names, t)
        if isinstance(result, tuple):
            return result
        return jsonify(result)


@app.post("/api/hosts/<name>/request")
def test_request(name):
    """Real HTTP test request target.  Only probe-passed hosts answer."""
    with LOCK:
        body = request.get_json(silent=True) or {}
        t = int(body.get("t", STATE.now))
        op = str(body.get("op", "health"))
        h = STATE.hosts.get(name)
        if h is None:
            return _err(404, f"未知主机 {name!r}")
        _touch(STATE, t)
        if not h.on:
            return _err(409, f"{name} 未合闸，拒绝请求")
        if not h.probe_ok or not h.settled:
            return _err(409, f"{name} 未通过探活/未转稳态，拒绝请求")
        h.serving = True
        h.accepted += 1
        h.note = f"已接单 {h.accepted} 次"
        STATE.log_event("接单", f"{name} 处理 {op}，第 {h.accepted} 单，负载 {h.draw(t):.0f}W")
        return jsonify({
            "ok": True, "host": name, "op": op, "at": t,
            "draw_w": h.draw(t), "accepted": h.accepted,
            "detail": f"200 OK · op={op} · host={name} · draw={h.draw(t):.0f}W",
        })


@app.get("/api/state")
def api_state():
    with LOCK:
        return jsonify(_state())


def _state() -> dict:
    st = STATE
    peak, at = _peak(st, st.now)
    return {
        "cap_w": st.cap_w,
        "now": st.now,
        "load_w": round(_load_at(st, st.now), 1),
        "peak_w": peak,
        "peak_at": at,
        "refused": st.refused,
        "settle_refused": st.settle_refused,
        "hosts": [h.to_dict(st.now) for h in st.hosts.values()],
        "samples": st.samples[-200:],
        "log": st.log[-60:],
    }


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8001"))
    app.run(host="0.0.0.0", port=port, threaded=True)
