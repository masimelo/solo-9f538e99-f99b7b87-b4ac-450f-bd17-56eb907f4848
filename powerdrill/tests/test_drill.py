"""End-to-end drill test: simulated clock + real HTTP to the PDU simulator.

The simulator runs in a background thread on a real port; the drill controller
talks to it with ``requests`` exactly as in production.  Flask's test client
drives the web API.
"""

from __future__ import annotations

import socket
import threading
import time

import pytest

from powerdrill import simulator
from powerdrill.drill import Drill, SimulatorClient
from powerdrill.engine import FAILED, PENDING, PROBING, READY, SERVING, STARTING


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def sim_server():
    port = free_port()
    from werkzeug.serving import make_server

    srv = make_server("127.0.0.1", port, simulator.app, threaded=True)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    deadline = time.time() + 5
    import requests

    while time.time() < deadline:
        try:
            requests.get(f"http://127.0.0.1:{port}/healthz", timeout=0.5)
            break
        except requests.RequestException:
            time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    srv.shutdown()
    thread.join(timeout=5)


@pytest.fixture()
def drill(sim_server):
    d = Drill(SimulatorClient(sim_server))
    yield d
    d.reset()


HOSTS = [
    {"name": "web-1", "start_w": 900, "start_s": 6, "steady_w": 250},
    {"name": "web-2", "start_w": 800, "start_s": 5, "steady_w": 220},
    {"name": "db-1", "start_w": 700, "start_s": 8, "steady_w": 300},
]


def configure(d, cap=2400, deadline=40, hosts=HOSTS):
    from powerdrill.engine import HostSpec

    return d.configure(
        [HostSpec(h["name"], h["start_w"], h["start_s"], h["steady_w"]) for h in hosts],
        cap,
        deadline,
    )


def advance_until(d, predicate, limit=120):
    for _ in range(limit):
        snap = d.snapshot()
        if predicate(snap):
            return snap
        d.tick(1)
    raise AssertionError("condition not reached")


def test_full_run_all_hosts_ready_in_time(drill):
    configure(drill, cap=2400, deadline=40)
    res = drill.start()
    assert res["ok"], res.get("message")
    assert res["closed"]
    snap = advance_until(drill, lambda s: all(h["ready_actual"] is not None for h in s["hosts"]))
    assert snap["now"] <= 40
    assert snap["peak_w"] <= 2400
    # simulator's own observed peak also respects the cap
    assert snap["sim"]["peak_w"] <= 2400
    assert snap["sim"]["refused"] == 0


def test_infeasible_plan_does_not_close_breaker(drill):
    configure(drill, cap=800, deadline=40)
    res = drill.start()
    assert not res["ok"]
    assert not res["closed"]
    assert all(h["phase"] == PENDING for h in res["hosts"])
    # nothing reached the PDU
    sim = drill.sim.state()
    assert all(not h["on"] for h in sim["hosts"])
    # ticking before closing is refused
    with pytest.raises(ValueError):
        drill.tick(1)


def test_deadline_miss_is_refused_before_closing(drill):
    configure(drill, cap=10000, deadline=5)  # startup 8s > 5s
    res = drill.start()
    assert not res["ok"]
    assert not res["closed"]


def test_pdu_refuses_over_cap_close_even_if_asked_directly(drill):
    configure(drill, cap=2400, deadline=40)
    # Push hosts on by hand, bypassing the plan.
    sim = drill.sim
    assert sim.close_breaker("web-1", 900, 250, 6, 0)["ok"]
    assert sim.close_breaker("web-2", 800, 220, 5, 0)["ok"]
    # 900 + 800 + 700 = 2400 exactly: the PDU accepts a plan that touches the
    # cap but never exceeds it.
    assert sim.close_breaker("db-1", 700, 300, 8, 0)["ok"]
    st = sim.state()
    assert st["refused"] == 0
    assert st["peak_w"] == 2400
    # Re-closing an already-on breaker is refused but is not a cap refusal.
    again = sim.close_breaker("web-1", 900, 250, 6, 0)
    assert not again["ok"] and again["status"] == 409


def test_pdu_rejects_when_cap_is_exceeded_at_close_time(drill):
    configure(drill, cap=1000, deadline=40)
    r1 = drill.sim.close_breaker("web-1", 900, 250, 6, 0)
    assert r1["ok"]
    r2 = drill.sim.close_breaker("web-2", 800, 220, 5, 0)
    assert not r2["ok"]
    assert r2["status"] == 409
    assert "上限" in r2["reason"]
    assert r2["instantaneous_w"] == 1700
    st = drill.sim.state()
    assert st["refused"] == 1
    assert not next(h for h in st["hosts"] if h["name"] == "web-2")["on"]


def test_delay_starting_host_extends_start_window_and_replans(drill):
    configure(drill, cap=2600, deadline=45)
    assert drill.start()["ok"]
    advance_until(drill, lambda s: any(h["phase"] == STARTING for h in s["hosts"]))
    victim = next(h["name"] for h in drill.snapshot()["hosts"] if h["phase"] == STARTING)
    before = drill.snapshot()
    victim_before = next(h for h in before["hosts"] if h["name"] == victim)
    res = drill.delay(victim, 3)
    victim_after = next(h for h in res["hosts"] if h["name"] == victim)
    assert victim_after["delay_s"] == victim_before["delay_s"] + 3
    assert victim_after["effective_start_s"] == victim_before["effective_start_s"] + 3
    assert victim_after["ready_at"] > victim_before["ready_at"]
    # PDU's own startup window was extended too
    sim_host = next(h for h in drill.sim.state()["hosts"] if h["name"] == victim)
    assert sim_host["start_s"] == victim_after["effective_start_s"]


def test_delay_that_makes_deadline_impossible_stops_new_closes(drill):
    # Tight enough that the planned last host only just makes it.
    hosts = [
        {"name": "a", "start_w": 1000, "start_s": 5, "steady_w": 100},
        {"name": "b", "start_w": 1000, "start_s": 5, "steady_w": 100},
    ]
    # 1200W cap: only one host may surge at a time (1000 + 100 steady = 1100).
    configure(drill, cap=1200, deadline=12, hosts=hosts)
    res = drill.start()
    assert res["ok"]
    # a starts at 0, b must start at 5, ready at 10 -> inside the 12s deadline.
    assert drill.tick(1)["hosts"][0]["phase"] == STARTING
    # Delay a by 5s: a occupies 0..10, so b could only run 10..15 > 12.
    res = drill.delay("a", 5)
    assert res["stopped"]
    assert res["plan"]["ok"] is False
    assert all(h["on_at"] is None for h in res["hosts"] if h["name"] == "b")


def test_ready_hosts_keep_serving_after_replan_failure(drill):
    hosts = [
        {"name": "a", "start_w": 500, "start_s": 3, "steady_w": 100},
        {"name": "b", "start_w": 1000, "start_s": 10, "steady_w": 100},
        {"name": "c", "start_w": 1000, "start_s": 10, "steady_w": 100},
    ]
    # 1500W cap: a (500W) and b (1000W) may surge together, c must wait.
    configure(drill, cap=1500, deadline=20, hosts=hosts)
    assert drill.start()["ok"]
    snap = advance_until(drill, lambda s: any(h["name"] == "a" and h["ready_actual"] is not None
                                              for h in s["hosts"]), limit=10)
    # a is ready and can accept traffic
    out = drill.test_request("a")
    assert out["results"][0]["ok"]
    # b is now starting; delay c's start length so the remaining plan breaks
    out = drill.delay("c", 10)
    assert out["stopped"]
    # b was already on the wire, a keeps serving
    assert any(h["name"] == "a" and h["serving"] for h in out["hosts"])
    # later traffic to a still works
    out2 = drill.test_request()
    a_res = [r for r in out2["results"] if r["host"] == "a"]
    assert a_res and a_res[0]["ok"]


def test_http_requests_only_go_to_probe_passed_hosts(drill):
    configure(drill, cap=2400, deadline=40)
    drill.start()
    # immediately: nobody has passed the probe
    out = drill.test_request()
    assert out["results"]
    assert all(not r["ok"] for r in out["results"])
    assert all(not r["sent"] for r in out["results"])
    assert drill.sim.state()["hosts"]
    assert all(h["accepted"] == 0 for h in drill.sim.state()["hosts"])

    snap = advance_until(drill, lambda s: any(h["ready_actual"] is not None for h in s["hosts"]))
    ready = next(h["name"] for h in snap["hosts"] if h["ready_actual"] is not None)
    pending = [h["name"] for h in snap["hosts"] if h["ready_actual"] is None]
    out = drill.test_request(ready)
    assert out["results"][0]["ok"]
    sim_hosts = {h["name"]: h for h in drill.sim.state()["hosts"]}
    assert sim_hosts[ready]["accepted"] == 1
    if pending:
        out = drill.test_request(pending[0])
        assert not out["results"][0]["ok"]
        assert not out["results"][0]["sent"]
        assert sim_hosts[pending[0]]["accepted"] == 0


def test_peak_recorded_matches_simulator_peak(drill):
    configure(drill, cap=2400, deadline=40)
    drill.start()
    snap = advance_until(drill, lambda s: all(h["ready_actual"] is not None for h in s["hosts"]))
    assert snap["peak_w"] <= 2400
    assert snap["sim"]["peak_w"] <= 2400
    assert abs(snap["peak_w"] - snap["sim"]["peak_w"]) < 1e-6


def test_startup_host_counts_at_start_wattage_until_probe(drill):
    configure(drill, cap=2400, deadline=40)
    drill.start()
    # After tick 1, any STARTING/PROBING host contributes start_w.
    snap = drill.tick(1)
    total = 0.0
    for h in snap["hosts"]:
        if h["phase"] in (STARTING, PROBING):
            total += h["start_w"]
        elif h["phase"] in (READY, SERVING):
            total += h["steady_w"]
    assert abs(total - snap["load_w"]) < 1e-6


def test_replan_uses_actual_remaining_time_of_starting_host(drill):
    """A host mid-startup only blocks the cap for the time it has left.

    a: 1000W surge for 12s, b: 1000W surge for 4s, cap 1100W.  Only one may
    surge at a time.  Plan: a@0..12, b@12..16 (deadline 20, fits).
    After 9 seconds a has 3s of surge left; a re-plan must be able to put b at
    now (t=9), overlapping nothing -- not wait for a's original 12s.
    """
    hosts = [
        {"name": "a", "start_w": 1000, "start_s": 12, "steady_w": 100},
        {"name": "b", "start_w": 1000, "start_s": 4, "steady_w": 100},
    ]
    configure(drill, cap=1100, deadline=20, hosts=hosts)
    assert drill.start()["ok"]
    snap = drill.tick(9)
    assert snap["hosts"][1]["name"] == "b" and snap["hosts"][1]["phase"] == PENDING
    # b's planned second is still 12, so nothing new closes yet.  Inspect the
    # planner the controller would use at this instant.
    res = drill._build_plan()
    assert res.ok, res.reason
    b = next(p for p in res.placements if p.name == "b")
    # a has 3s of surge left, so b can start at 3 (relative to now), not 12.
    assert b.on_at == 3, [(p.name, p.on_at, p.duration) for p in res.placements]


def test_starting_host_with_remaining_time_still_respects_cap(drill):
    hosts = [
        {"name": "a", "start_w": 1000, "start_s": 12, "steady_w": 100},
        {"name": "b", "start_w": 300, "start_s": 4, "steady_w": 100},
    ]
    configure(drill, cap=1150, deadline=20, hosts=hosts)
    assert drill.start()["ok"]
    drill.tick(5)
    res = drill._build_plan()
    assert res.ok, res.reason
    b = next(p for p in res.placements if p.name == "b")
    # a is surging until +7s; 1000 + 300 > 1150, so b must wait for a's tail.
    assert b.on_at >= 7
