"""Planner unit tests (no Flask, no HTTP)."""

from __future__ import annotations

import pytest

from powerdrill import engine
from powerdrill.engine import HostSpec, Placed, segments_of, validates


def mk(*rows):
    return [HostSpec(*r) for r in rows]


def test_plan_fits_staggered_startups():
    specs = mk(("a", 1000, 10, 200), ("b", 900, 8, 180), ("c", 800, 6, 160))
    r = engine.plan(specs, cap_w=2000, deadline=40)
    assert r.ok, r.reason
    peak, _ = engine.peak_of(segments_of(r.placements), 60)
    assert peak <= 2000
    assert {p.name for p in r.placements} == {"a", "b", "c"}
    for p in r.placements:
        assert p.ready_at <= 40


def test_no_solution_when_surge_exceeds_cap():
    specs = mk(("a", 1500, 5, 200), ("b", 600, 5, 200))
    r = engine.plan(specs, cap_w=1000, deadline=60)
    assert not r.ok
    assert "a" in r.offending


def test_no_solution_when_steady_exceeds_cap():
    specs = mk(("a", 600, 5, 400), ("b", 600, 5, 400))
    r = engine.plan(specs, cap_w=700, deadline=60)
    assert not r.ok
    assert "稳态" in r.reason


def test_no_solution_when_deadline_too_short():
    # Both surges cannot overlap (1200W cap, 700W each), so they must run in
    # series: 10s + 10s = 20s, which does not fit in 15s.
    specs = mk(("a", 700, 10, 200), ("b", 700, 10, 200))
    r = engine.plan(specs, cap_w=1200, deadline=15)
    assert not r.ok


def test_cap_is_checked_at_every_instant_not_just_end():
    # a: 1000W for 10s then 100W; b: 500W for 10s then 100W.
    # Steady total 200W fits easily, but both surges at once exceed 1200W.
    specs = mk(("a", 1000, 10, 100), ("b", 500, 10, 100))
    r = engine.plan(specs, cap_w=1200, deadline=40)
    assert r.ok
    peak, at = engine.peak_of(segments_of(r.placements), 40)
    assert peak <= 1200
    ons = sorted(p.on_at for p in r.placements)
    assert ons[1] > ons[0]  # cannot start both at once


def test_starts_at_zero_when_surge_fits():
    specs = mk(("a", 300, 5, 100), ("b", 300, 5, 100))
    r = engine.plan(specs, cap_w=1000, deadline=30)
    assert r.ok
    assert max(p.on_at for p in r.placements) == 0


def test_plan_is_deterministic():
    specs = mk(("a", 1000, 10, 200), ("b", 900, 8, 180), ("c", 800, 6, 160))
    r1 = engine.plan(specs, 1800, 40)
    r2 = engine.plan(specs, 1800, 40)
    assert r1.to_dict() == r2.to_dict()


def test_committed_load_is_counted():
    specs = mk(("a", 1000, 10, 100), ("b", 900, 5, 100))
    committed = {"a": Placed("a", on_at=-3, duration=10, start_w=1000, steady_w=100)}
    r = engine.plan(specs, cap_w=1500, deadline=30, committed=committed)
    assert r.ok
    # b must not start while a is still surging (1000+900 > 1500)
    b = next(p for p in r.placements if p.name == "b")
    assert b.on_at >= 7


def test_committed_ready_host_only_adds_steady():
    specs = mk(("a", 1000, 10, 100), ("b", 900, 5, 100))
    committed = {"a": Placed("a", on_at=-20, duration=10, start_w=1000, steady_w=100)}
    r = engine.plan(specs, cap_w=1500, deadline=30, committed=committed)
    assert r.ok
    b = next(p for p in r.placements if p.name == "b")
    assert b.on_at == 0


def test_validates_rejects_deadline_violation():
    pl = [Placed("a", on_at=10, duration=10, start_w=300, steady_w=100)]
    ok, why = validates(pl, cap_w=1000, deadline=15, check_deadline=["a"])
    assert not ok and "超过时限" in why


def test_validates_rejects_peak():
    pl = [Placed("a", on_at=0, duration=10, start_w=900, steady_w=100),
          Placed("b", on_at=0, duration=10, start_w=900, steady_w=100)]
    ok, why = validates(pl, cap_w=1000, deadline=30)
    assert not ok and "峰值" in why


def test_delay_by_lengthening_start_can_make_plan_impossible():
    # Serial startups (cap forces it): 10s + 10s = 20s fits exactly; stretching
    # the second host to 18s needs 28s and no longer fits.
    specs = mk(("a", 700, 10, 200), ("b", 700, 10, 200))
    assert engine.plan(specs, 1200, 20).ok
    slow = mk(("a", 700, 10, 200), ("b", 700, 18, 200))
    assert not engine.plan(slow, 1200, 20).ok


@pytest.mark.parametrize("n", range(2, 7))
def test_supports_two_to_six_hosts(n):
    specs = mk(*[(f"h{i}", 500, 5, 100) for i in range(n)])
    r = engine.plan(specs, cap_w=1500, deadline=40)
    assert r.ok
    assert len(r.placements) == n
