"""Web API tests: the Flask controller against the real HTTP simulator."""

from __future__ import annotations

import threading
import time

import pytest
import requests
from werkzeug.serving import make_server

from powerdrill import app as app_module
from powerdrill import simulator
from powerdrill.drill import Drill, SimulatorClient
from powerdrill.tests.test_drill import HOSTS, configure, free_port


@pytest.fixture()
def services():
    sim_port, web_port = free_port(), free_port()
    sim_srv = make_server("127.0.0.1", sim_port, simulator.app, threaded=True)
    sim_thread = threading.Thread(target=sim_srv.serve_forever, daemon=True)
    sim_thread.start()

    # Point the app at this test's simulator and give it a fresh controller.
    app_module.DRILL = Drill(SimulatorClient(f"http://127.0.0.1:{sim_port}"))
    web_srv = make_server("127.0.0.1", web_port, app_module.app, threaded=True)
    web_thread = threading.Thread(target=web_srv.serve_forever, daemon=True)
    web_thread.start()

    base = f"http://127.0.0.1:{web_port}"
    for _ in range(200):
        try:
            requests.get(base + "/healthz", timeout=0.5)
            break
        except requests.RequestException:
            time.sleep(0.02)
    yield base, app_module.DRILL
    web_srv.shutdown()
    sim_srv.shutdown()
    web_thread.join(timeout=5)
    sim_thread.join(timeout=5)


def test_index_renders(services):
    base, _ = services
    r = requests.get(base + "/")
    assert r.status_code == 200
    assert "机柜复电值班演练" in r.text
    assert "/api/config" in r.text


def test_config_validation(services):
    base, _ = services
    bad = requests.post(base + "/api/config", json={
        "hosts": [{"name": "only-one", "start_w": 100, "start_s": 3, "steady_w": 50}],
        "cap_w": 1000, "deadline": 30,
    })
    assert bad.status_code == 400
    assert "2～6" in bad.json()["error"]

    too_many = requests.post(base + "/api/config", json={
        "hosts": [{"name": f"h{i}", "start_w": 100, "start_s": 3, "steady_w": 50}
                  for i in range(7)],
        "cap_w": 1000, "deadline": 30,
    })
    assert too_many.status_code == 400


def test_infeasible_start_returns_not_closed(services):
    base, _ = services
    requests.post(base + "/api/config", json={
        "hosts": [
            {"name": "a", "start_w": 5000, "start_s": 5, "steady_w": 100},
            {"name": "b", "start_w": 500, "start_s": 5, "steady_w": 100},
        ],
        "cap_w": 3000, "deadline": 30,
    })
    res = requests.post(base + "/api/start", json={})
    body = res.json()
    assert body["ok"] is False
    assert body["closed"] is False
    assert "上限" in body["message"]


def test_tick_requires_close(services):
    base, _ = services
    requests.post(base + "/api/config", json={
        "hosts": [
            {"name": "a", "start_w": 500, "start_s": 5, "steady_w": 100},
            {"name": "b", "start_w": 500, "start_s": 5, "steady_w": 100},
        ],
        "cap_w": 3000, "deadline": 30,
    })
    res = requests.post(base + "/api/tick", json={"seconds": 1})
    assert res.status_code == 400
    assert "尚未合闸" in res.json()["error"]


def test_end_to_end_over_http(services):
    base, _ = services
    cfg = requests.post(base + "/api/config", json={
        "hosts": HOSTS, "cap_w": 2400, "deadline": 40,
    }).json()
    assert cfg["ok"]

    started = requests.post(base + "/api/start", json={}).json()
    assert started["ok"] and started["closed"]

    # Requests right after closing: nobody is probe-passed yet.
    early = requests.post(base + "/api/request", json={}).json()
    assert all(not r["ok"] for r in early["results"])
    assert all(not r["sent"] for r in early["results"])

    for _ in range(40):
        snap = requests.post(base + "/api/tick", json={"seconds": 1}).json()
        if all(h["ready_actual"] is not None for h in snap["hosts"]):
            break
    assert all(h["ready_actual"] is not None for h in snap["hosts"])
    assert snap["now"] <= 40
    assert snap["peak_w"] <= 2400
    assert snap["sim"]["peak_w"] <= 2400

    out = requests.post(base + "/api/request", json={}).json()
    assert all(r["ok"] and r["sent"] for r in out["results"])
    names = {r["host"] for r in out["results"]}
    assert names == {h["name"] for h in HOSTS}
    sim = requests.get(base + "/api/state").json()["sim"]
    assert all(h["accepted"] >= 1 for h in sim["hosts"])


def test_delay_then_verify_late_ready_and_serving(services):
    base, _ = services
    requests.post(base + "/api/config", json={
        "hosts": [
            {"name": "a", "start_w": 900, "start_s": 6, "steady_w": 250},
            {"name": "b", "start_w": 800, "start_s": 5, "steady_w": 220},
        ],
        "cap_w": 2400, "deadline": 45,
    })
    started = requests.post(base + "/api/start", json={}).json()
    assert started["ok"]
    first = started["plan"]["placements"][0]["name"]

    # Let the first host start, then make it take 4 extra seconds.
    snap = requests.post(base + "/api/tick", json={"seconds": 1}).json()
    target = next(h for h in snap["hosts"] if h["phase"] == "starting")["name"]
    before = next(h for h in snap["hosts"] if h["name"] == target)
    delayed = requests.post(base + "/api/delay",
                            json={"host": target, "seconds": 4}).json()
    after = next(h for h in delayed["hosts"] if h["name"] == target)
    assert after["effective_start_s"] == before["effective_start_s"] + 4
    assert after["ready_at"] == before["ready_at"] + 4
    assert delayed["stopped"] is False  # 45s deadline still has room

    for _ in range(45):
        snap = requests.post(base + "/api/tick", json={"seconds": 1}).json()
        if all(h["ready_actual"] is not None for h in snap["hosts"]):
            break
    final_target = next(h for h in snap["hosts"] if h["name"] == target)
    assert final_target["ready_actual"] == after["ready_at"]
    assert final_target["ready_actual"] <= 45

    # Real request after the late start is accepted and booked.
    out = requests.post(base + "/api/request", json={"host": target}).json()
    assert out["results"][0]["ok"]
    sim = requests.get(base + "/api/state").json()["sim"]
    sim_host = next(h for h in sim["hosts"] if h["name"] == target)
    assert sim_host["accepted"] == 1
    assert sim_host["serving"] is True


def test_reset_clears_controller_and_simulator(services):
    base, _ = services
    requests.post(base + "/api/config", json={"hosts": HOSTS, "cap_w": 2400, "deadline": 40})
    requests.post(base + "/api/start", json={})
    requests.post(base + "/api/reset", json={})
    state = requests.get(base + "/api/state").json()
    assert state["configured"] is False
    assert state["hosts"] == []
    assert state["now"] == 0


def test_same_second_steady_switch_over_http(services):
    """The exact reported scenario, driven through the public HTTP API."""
    base, _ = services
    requests.post(base + "/api/config", json={
        "hosts": [
            {"name": "A", "start_w": 30, "start_s": 2, "steady_w": 70},
            {"name": "B", "start_w": 70, "start_s": 2, "steady_w": 30},
        ],
        "cap_w": 100, "deadline": 10,
    })
    started = requests.post(base + "/api/start", json={}).json()
    assert started["ok"] and started["closed"]

    # PDU really measures 100W during the overlapping surge at t=0/1
    for _ in range(2):
        snap = requests.post(base + "/api/tick", json={"seconds": 1}).json()
    assert snap["now"] == 2
    # both hosts report their *actual* ready second = 2
    ready = {h["name"]: h["ready_actual"] for h in snap["hosts"]}
    assert ready == {"A": 2, "B": 2}
    assert snap["peak_w"] == 100
    sim = snap["sim"]
    # the PDU's measured peak is 100W (never the 140W mixed state)
    assert sim["peak_w"] == 100
    assert all(s["w"] <= 100 + 1e-9 for s in sim["samples"])
    assert sim["settle_refused"] == 0 and sim["refused"] == 0

    out = requests.post(base + "/api/request", json={}).json()
    assert all(r["ok"] and r["sent"] for r in out["results"])


def test_delayed_host_blocks_unsafe_settle_then_recovers(services):
    base, _ = services
    requests.post(base + "/api/config", json={
        "hosts": [
            {"name": "A", "start_w": 30, "start_s": 2, "steady_w": 70},
            {"name": "B", "start_w": 70, "start_s": 2, "steady_w": 30},
        ],
        "cap_w": 100, "deadline": 10,
    })
    requests.post(base + "/api/start", json={})
    requests.post(base + "/api/tick", json={"seconds": 1})
    requests.post(base + "/api/delay", json={"host": "B", "seconds": 2})

    t2 = requests.post(base + "/api/tick", json={"seconds": 1}).json()
    a = next(h for h in t2["hosts"] if h["name"] == "A")
    assert a["probe_passed"] is True and a["ready_actual"] is None
    assert a["phase"] == "probing"  # still on startup wattage
    assert t2["sim"]["settle_refused"] >= 1
    assert all(s["w"] <= 100 + 1e-9 for s in t2["sim"]["samples"])
    # requests are not forwarded to an unconfirmed host
    req = requests.post(base + "/api/request", json={"host": "A"}).json()
    assert req["results"][0]["sent"] is False

    # t=3 retry refused again, t=4 both settle in one second
    requests.post(base + "/api/tick", json={"seconds": 1})
    t4 = requests.post(base + "/api/tick", json={"seconds": 1}).json()
    assert {h["name"]: h["ready_actual"] for h in t4["hosts"]} == {"A": 4, "B": 4}
    assert t4["sim"]["peak_w"] <= 100
    assert all(s["w"] <= 100 + 1e-9 for s in t4["sim"]["samples"])
    out = requests.post(base + "/api/request", json={}).json()
    assert all(r["ok"] for r in out["results"])
