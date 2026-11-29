"""PDU simulator unit tests: settle cap gate, atomic batch, measured peak.

These drive the Flask test client directly (no drill controller), so they pin
the authority boundary: the PDU alone decides whether a load change is safe and
its reported peak always reflects samples it really measured.
"""

from __future__ import annotations

import pytest

from powerdrill import simulator


@pytest.fixture()
def client():
    simulator.app.config.update(TESTING=True)
    with simulator.app.test_client() as c:
        yield c


def _reset(client, cap=100):
    r = client.post("/api/reset", json={
        "cap_w": cap,
        "hosts": [
            {"name": "A", "start_w": 30, "start_s": 2, "steady_w": 70},
            {"name": "B", "start_w": 70, "start_s": 2, "steady_w": 30},
        ],
    })
    assert r.status_code == 200


def _close_both(client):
    assert client.post("/api/breaker/close", json={
        "host": "A", "start_w": 30, "steady_w": 70, "start_s": 2, "t": 0}).status_code == 200
    assert client.post("/api/breaker/close", json={
        "host": "B", "start_w": 70, "steady_w": 30, "start_s": 2, "t": 0}).status_code == 200


def test_batch_settle_is_atomic_and_never_overshoots(client):
    _reset(client)
    _close_both(client)
    # probes pass once the windows end
    assert client.get("/api/hosts/A/probe?t=2").get_json()["alive"]
    assert client.get("/api/hosts/B/probe?t=2").get_json()["alive"]
    r = client.post("/api/settle", json={"hosts": ["A", "B"], "t": 2})
    assert r.status_code == 200
    body = r.get_json()
    assert set(body["settled"]) == {"A", "B"}
    state = client.get("/api/state").get_json()
    # every measured sample respects the cap, including the transition second
    assert all(s["w"] <= 100 + 1e-9 for s in state["samples"])
    assert state["peak_w"] == 100
    assert state["settle_refused"] == 0
    # probes touch the clock at t=2 as well, but every t=2 sample the PDU took
    # is the settled 100W -- the mixed 70+70=140W state was never sampled
    t2 = [s["w"] for s in state["samples"] if s["t"] == 2]
    assert t2 and all(w == pytest.approx(100.0) for w in t2)


def test_settle_refused_when_resulting_draw_breaches_cap(client):
    _reset(client)
    _close_both(client)
    # extend B's window so it is still surging (70W) at t=2
    assert client.post("/api/hosts/B/delay",
                       json={"extra_s": 2, "t": 1}).status_code == 200
    assert client.get("/api/hosts/A/probe?t=2").get_json()["alive"]
    # A alone -> 70 steady + 70 B surge = 140W: must be refused, no state change
    r = client.post("/api/hosts/A/settle", json={"t": 2})
    assert r.status_code == 409
    body = r.get_json()
    assert body["instantaneous_w"] == pytest.approx(140.0)
    state = client.get("/api/state").get_json()
    a = next(h for h in state["hosts"] if h["name"] == "A")
    assert a["settled"] is False and a["draw_w"] == 30
    assert state["settle_refused"] == 1
    assert all(s["w"] <= 100 + 1e-9 for s in state["samples"])


def test_batch_settle_is_all_or_nothing(client):
    _reset(client)
    _close_both(client)
    client.post("/api/hosts/B/delay", json={"extra_s": 2, "t": 1})
    client.get("/api/hosts/A/probe?t=2")
    # the batch contains A (eligible) plus B (window still open): the request is
    # rejected wholesale and neither host settles
    r = client.post("/api/settle", json={"hosts": ["A", "B"], "t": 2})
    assert r.status_code == 409
    state = client.get("/api/state").get_json()
    assert all(not h["settled"] for h in state["hosts"])


def test_probe_alone_does_not_change_draw(client):
    _reset(client)
    _close_both(client)
    client.get("/api/hosts/A/probe?t=2")
    state = client.get("/api/state").get_json()
    a = next(h for h in state["hosts"] if h["name"] == "A")
    assert a["probe_ok"] is True and a["settled"] is False
    # still startup wattage until an explicit settle is confirmed
    assert a["draw_w"] == 30


def test_request_rejected_until_settled(client):
    _reset(client)
    _close_both(client)
    client.get("/api/hosts/A/probe?t=2")
    r = client.post("/api/hosts/A/request", json={"op": "health", "t": 2})
    assert r.status_code == 409
    client.post("/api/settle", json={"hosts": ["A", "B"], "t": 2})
    r = client.post("/api/hosts/A/request", json={"op": "health", "t": 2})
    assert r.status_code == 200
    assert r.get_json()["accepted"] == 1


def test_measured_peak_uses_samples_not_endpoint_math(client):
    _reset(client)
    _close_both(client)
    # even if a host's declared steady differs, the peak stays sample-based:
    # drive a normal full transition and confirm peak equals the max sample.
    client.get("/api/hosts/A/probe?t=2")
    client.get("/api/hosts/B/probe?t=2")
    client.post("/api/settle", json={"hosts": ["A", "B"], "t": 2})
    state = client.get("/api/state").get_json()
    sample_max = max(s["w"] for s in state["samples"])
    assert state["peak_w"] == pytest.approx(sample_max)


def test_settle_instant_uses_real_current_draw_not_future_projection(client):
    """A host still surging counts its startup wattage in the instant check.

    Regression: the settle projection must not assume the not-yet-settled host
    has already dropped to steady when judging the instantaneous load, while
    the forward projection still treats it as eventually steady.
    """
    r = client.post("/api/reset", json={
        "cap_w": 100,
        "hosts": [
            {"name": "A", "start_w": 10, "start_s": 1, "steady_w": 90},
            {"name": "B", "start_w": 45, "start_s": 1, "steady_w": 5},
        ],
    })
    assert r.status_code == 200
    client.post("/api/breaker/close",
                json={"host": "A", "start_w": 10, "steady_w": 90,
                      "start_s": 1, "t": 0})
    client.post("/api/breaker/close",
                json={"host": "B", "start_w": 45, "steady_w": 5,
                      "start_s": 1, "t": 0})
    # B keeps surging 45W until t=3
    client.post("/api/hosts/B/delay", json={"extra_s": 2, "t": 0})
    client.get("/api/hosts/A/probe?t=1")
    r = client.post("/api/hosts/A/settle", json={"t": 1})
    assert r.status_code == 409
    body = r.get_json()
    # instant must be 90 (A steady) + 45 (B really still surging) = 135,
    # never 90 + 5 = 95 which the optimistic future projection would give
    assert body["instantaneous_w"] == pytest.approx(135.0)
    state = client.get("/api/state").get_json()
    a = next(h for h in state["hosts"] if h["name"] == "A")
    assert a["settled"] is False and a["draw_w"] == 10
    assert all(s["w"] <= 100 + 1e-9 for s in state["samples"])
