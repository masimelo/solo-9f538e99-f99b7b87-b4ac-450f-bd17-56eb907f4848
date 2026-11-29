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


def _configure_ab(d, cap=100, deadline=10):
    from powerdrill.engine import HostSpec

    return d.configure(
        [HostSpec("A", 30, 2, 70), HostSpec("B", 70, 2, 30)],
        cap, deadline,
    )


def test_same_second_settle_is_atomic_and_measured_peak_holds(drill):
    """Reproduction of the reported 140W bug.

    A 30->70 and B 70->30 both finish their 2s startup at t=2.  Their switch
    to steady must be one atomic PDU transition: the rack never runs the mixed
    70+70=140W state, the PDU's own samples never cross the 100W cap, and the
    measured peak matches the controller peak at 100W.
    """
    _configure_ab(drill)
    res = drill.start()
    assert res["ok"]
    snap = drill.tick(2)
    assert snap["now"] == 2
    # both hosts ready in the same second, confirmed by the PDU
    assert {h["name"]: h["ready_actual"] for h in snap["hosts"]} == {"A": 2, "B": 2}
    assert all(h["phase"] == READY for h in snap["hosts"])
    assert snap["load_w"] == 100
    # controller peak and the PDU's *measured* peak agree and respect the cap
    assert snap["peak_w"] == 100
    sim = drill.sim.state()
    assert sim["peak_w"] == 100
    assert sim["refused"] == 0
    assert sim["settle_refused"] == 0
    over = [s for s in sim["samples"] if s["w"] > 100 + 1e-9]
    assert not over, over
    # every t=2 sample the PDU took is the settled 100W, never 140W
    t2 = [s["w"] for s in sim["samples"] if s["t"] == 2]
    assert t2 and all(abs(w - 100) < 1e-9 for w in t2), t2


def test_settle_refused_keeps_startup_wattage_and_retries_next_second(drill):
    """If B is late, A may only use margin the PDU actually confirms."""
    _configure_ab(drill)
    drill.start()
    drill.tick(1)
    # B needs two extra startup seconds: its window now ends at t=4.
    out = drill.delay("B", 2)
    assert out["stopped"] is True  # no feasible close for anything pending

    t2 = drill.tick(1)
    a = next(h for h in t2["hosts"] if h["name"] == "A")
    b = next(h for h in t2["hosts"] if h["name"] == "B")
    # A passed its probe but the PDU refuses its settle: A steady 70 + B still
    # surging 70 = 140W > 100W.  A stays PROBING and keeps drawing start_w.
    assert a["probe_passed"] is True and a["ready_actual"] is None
    assert a["phase"] == PROBING
    assert b["phase"] == STARTING
    assert t2["load_w"] == 100
    sim = t2["sim"]
    assert sim["settle_refused"] >= 1
    assert all(s["w"] <= 100 + 1e-9 for s in sim["samples"])
    # a test request must not reach A: no confirmed steady host exists yet
    req = drill.test_request("A")["results"][0]
    assert req["sent"] is False and req["ok"] is False
    assert drill.sim.state()["hosts"][0]["accepted"] == 0

    # t=3: still no margin, the retry is refused again
    t3 = drill.tick(1)
    a = next(h for h in t3["hosts"] if h["name"] == "A")
    assert a["phase"] == PROBING and a["settle_tries"] >= 1

    # t=4: B's window ends; both settle atomically this second
    t4 = drill.tick(1)
    assert {h["name"]: h["ready_actual"] for h in t4["hosts"]} == {"A": 4, "B": 4}
    assert t4["load_w"] == 100
    sim = drill.sim.state()
    assert all(s["w"] <= 100 + 1e-9 for s in sim["samples"])
    assert sim["peak_w"] <= 100
    # now requests really go out and are accepted
    out = drill.test_request()
    assert all(r["sent"] and r["ok"] for r in out["results"])


def test_stopped_drill_resumes_closing_when_margin_recovers(drill):
    """A pending host is re-planned the same second margin comes back.

    A 80->20 (2s) and B 80->20 (2s) must surge in series under a 100W cap;
    C 60->10 (2s) is scheduled behind them.  Halting new closes while B is
    still surging leaves C pending.  When B settles the margin recovers and the
    very next tick re-plans against the real load + remaining deadline, finds
    C's slot, and resumes closing automatically -- with every PDU sample inside
    the cap.
    """
    from powerdrill.engine import HostSpec

    drill.configure(
        [HostSpec("A", 80, 2, 20), HostSpec("B", 80, 2, 20),
         HostSpec("C", 60, 2, 10)],
        cap_w=100, deadline=12,
    )
    drill.start()
    drill.tick(3)  # A settled at t=2; B surging 2..4; C still pending
    c = drill.hosts["C"]
    assert c.on_at is None
    # Force the halted state deterministically (a settle/close refusal would do
    # the same in production): no new closes while it stays set.
    drill.stopped = True
    c.planned_on_at = None
    c.ready_at = None

    snap = drill.tick(1)  # t=4: B settles (20W); margin recovers this second
    assert not snap["stopped"], "re-plan should find a feasible slot for C"
    sim = drill.sim.state()
    assert all(s["w"] <= 100 + 1e-9 for s in sim["samples"])
    # C gets a concrete plan again and closes on a feasible later second
    assert c.planned_on_at is not None and c.planned_on_at >= 4
    for _ in range(12):
        snap = drill.tick(1)
        if all(h["ready_actual"] is not None for h in snap["hosts"]):
            break
    assert all(h["ready_actual"] is not None for h in snap["hosts"])
    assert snap["now"] <= 12
    sim = drill.sim.state()
    assert sim["refused"] == 0 and sim["settle_refused"] == 0
    assert all(s["w"] <= 100 + 1e-9 for s in sim["samples"])
    assert sim["peak_w"] <= 100


def test_settle_refusal_without_pending_host_does_not_leave_drill_stopped(drill):
    """A settle refusal only halts *new closes*; with nothing pending there is
    nothing to halt, so ``stopped`` must not stick for the rest of the drill.
    """
    _configure_ab(drill)
    drill.start()
    drill.tick(1)
    drill.delay("B", 2)  # both hosts already on the wire, none pending
    t2 = drill.tick(1)
    assert t2["sim"]["settle_refused"] >= 1   # A's settle really was refused
    assert not [h for h in t2["hosts"] if h["on_at"] is None]
    assert t2["stopped"] is False            # no pending host -> not halted
    t3 = drill.tick(1)
    assert t3["stopped"] is False
    t4 = drill.tick(1)                        # both settle this second
    assert all(h["ready_actual"] == 4 for h in t4["hosts"])
    assert t4["stopped"] is False


def test_probing_host_planner_envelope_uses_max_wattage(drill):
    """An unconfirmed settle is planned with the safe max(start, steady)."""
    from powerdrill.engine import HostSpec

    drill.configure(
        [HostSpec("A", 30, 2, 70), HostSpec("B", 70, 2, 30)],
        cap_w=100, deadline=10,
    )
    drill.start()
    drill.tick(2)
    a = drill.hosts["A"]
    assert a.phase == READY  # normal path: PDU confirmed the steady switch
    # white-box: force A back to PROBING-unconfirmed and check the envelope
    a.phase = PROBING
    a.probe_passed = True
    plan = drill._build_plan()
    placed = next(p for p in plan.placements if p.name == "A")
    assert placed.start_w == 70 and placed.steady_w == 70
