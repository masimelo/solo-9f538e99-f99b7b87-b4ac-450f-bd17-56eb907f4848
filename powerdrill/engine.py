"""Deterministic power-on scheduling engine for the rack power drill.

No Flask, no wall clock here: the drill advances in whole simulated seconds and
every decision is a pure function of the inputs, so a plan can be replayed and
tested exactly.

Power model (mirrors the PDU simulator)
---------------------------------------
* A host that has not been switched on draws 0 W.
* From the second its breaker closes until its startup window ends it draws
  ``start_w`` (the "relay on, fan full tilt" assumption); probe-passed is NOT
  assumed yet, and per the exercise a host that has not passed the liveness
  probe still counts at startup wattage.
* After the startup window it draws ``steady_w``.
* A host that is already serving ("接单") draws ``steady_w`` and its load cannot
  be removed; it is part of the committed base profile.
* The rack cap must hold at every instant, not just at the end.

Planning is a depth-first search over switch-on seconds ``0 .. deadline`` in a
frame relative to "now".  Hosts are ordered most-constraining-first (largest
surge, least slack).  For each host the feasible seconds are tried earliest
first (fastest restoration), so the first complete assignment found is the
earliest-starting one under the cap.  Pruning rejects any partial assignment
whose load already exceeds the cap, which makes tight caps cheap to search.  A
node budget guards against pathological inputs; if it is exhausted the result
is "no solution" (never a false "feasible").
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# Host phases
PENDING = "pending"      # 待上电
STARTING = "starting"    # 启动中，按启动瓦数计
PROBING = "probing"      # 启动窗口已满，等待探活
READY = "ready"          # 探活通过，按稳态瓦数计
SERVING = "serving"      # 已接单
FAILED = "failed"        # 不可用（结束演练）

NODE_BUDGET = 400_000


@dataclass(frozen=True)
class HostSpec:
    name: str
    start_w: float
    start_s: int
    steady_w: float


@dataclass(frozen=True)
class Placed:
    """One host placed on the timeline, in plan-relative seconds."""

    name: str
    on_at: int
    duration: int
    start_w: float
    steady_w: float
    reason: str = ""

    @property
    def ready_at(self) -> int:
        return self.on_at + self.duration

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "on_at": self.on_at,
            "duration": self.duration,
            "start_w": self.start_w,
            "steady_w": self.steady_w,
            "ready_at": self.ready_at,
            "reason": self.reason,
        }


@dataclass
class PlanResult:
    ok: bool
    placements: List[Placed] = field(default_factory=list)
    peak_w: float = 0.0
    peak_at: Optional[int] = None
    reason: str = ""
    offending: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "placements": [p.to_dict() for p in self.placements],
            "peak_w": self.peak_w,
            "peak_at": self.peak_at,
            "reason": self.reason,
            "offending": list(self.offending),
        }


# ---------------------------------------------------------------------------
# Piecewise-constant load helpers
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Segment:
    start: int
    end: int
    watts: float


def segments_of(placements: Iterable[Placed]) -> List[Segment]:
    """Startup segment + steady tail for each placement."""
    segs: List[Segment] = []
    for p in placements:
        if p.duration > 0:
            segs.append(Segment(p.on_at, p.on_at + p.duration, p.start_w))
        segs.append(Segment(p.on_at + p.duration, p.on_at + p.duration + 10_000, p.steady_w))
    return segs


def load_at(segments: Sequence[Segment], second: int) -> float:
    return sum(s.watts for s in segments if s.start <= second < s.end)


def peak_of(segments: Sequence[Segment], horizon: int) -> Tuple[float, Optional[int]]:
    """Exact peak on [0, horizon] for a piecewise-constant load."""
    horizon = max(0, horizon)
    points = {0, horizon}
    for s in segments:
        if 0 <= s.start <= horizon:
            points.add(s.start)
        if 0 <= s.end <= horizon:
            points.add(s.end)
    peak, at = 0.0, 0
    for p in sorted(points):
        v = load_at(segments, p)
        if v > peak:
            peak, at = v, p
    return peak, at


def _candidate_peak(
    segs: Sequence[Segment], on_at: int, duration: int, start_w: float,
    steady_w: float, horizon: int,
) -> float:
    points = {0, horizon, on_at, on_at + duration}
    for s in segs:
        if 0 <= s.start <= horizon:
            points.add(s.start)
        if 0 <= s.end <= horizon:
            points.add(s.end)
    best = 0.0
    for p in sorted(points):
        v = load_at(segs, p)
        if on_at <= p < on_at + duration:
            v += start_w
        elif p >= on_at + duration:
            v += steady_w
        if v > best:
            best = v
    return best


def validates(
    placements: Iterable[Placed],
    cap_w: float,
    deadline: int,
    *,
    check_deadline: Optional[Iterable[str]] = None,
) -> Tuple[bool, str]:
    """Independent check of a plan.

    ``check_deadline`` names the hosts whose ready time must fall within the
    deadline; hosts already switched on (committed) are exempt -- they are on
    the wire whether we like their timing or not.
    """
    pl = list(placements)
    dur = max([p.duration for p in pl] + [0])
    peak, at = peak_of(segments_of(pl), deadline + dur + 1)
    if peak > cap_w + 1e-9:
        return False, f"峰值 {peak:.0f}W（{at}s）超过上限 {cap_w:.0f}W"
    if check_deadline is None:
        must = None
    else:
        must = set(check_deadline)
    for p in pl:
        if must is not None and p.name not in must:
            continue
        if p.ready_at > deadline:
            return False, f"主机 {p.name} 就绪于 {p.ready_at}s，超过时限 {deadline}s"
        if p.on_at < 0:
            return False, f"主机 {p.name} 合闸时刻为负"
    return True, ""


# ---------------------------------------------------------------------------
# Planner
# ---------------------------------------------------------------------------

def plan(
    specs: Sequence[HostSpec],
    cap_w: float,
    deadline: int,
    *,
    committed: Optional[Dict[str, Placed]] = None,
    node_budget: int = NODE_BUDGET,
) -> PlanResult:
    """Find switch-on seconds so that every host is ready within ``deadline``.

    ``committed`` are hosts already on the wire (starting/probing/ready/
    serving).  They cannot move; their load is the base profile.  The returned
    ``on_at`` values are relative to the caller's "now".  Committed entries may
    have negative ``on_at`` (closed before "now").
    """
    committed = dict(committed or {})
    by_name: Dict[str, HostSpec] = {s.name: s for s in specs}
    for name, p in committed.items():
        if name not in by_name:
            by_name[name] = HostSpec(name, p.start_w, p.duration, p.steady_w)

    pending = [s for s in specs if s.name not in committed]
    base = list(committed.values())
    base_segs = segments_of(base)

    max_dur = max([s.start_s for s in pending] + [p.duration for p in base] + [0])
    horizon = deadline + max_dur + 1

    # --- fast necessary conditions -------------------------------------
    steady_total = sum(p.steady_w for p in base) + sum(s.steady_w for s in pending)
    if steady_total > cap_w + 1e-9:
        return PlanResult(
            ok=False, placements=sorted(base, key=lambda p: (p.on_at, p.name)),
            peak_w=steady_total, peak_at=deadline,
            reason=f"全部就绪后的稳态负载 {steady_total:.0f}W 已超过上限 {cap_w:.0f}W",
            offending=[s.name for s in pending],
        )
    for s in pending:
        if s.start_w > cap_w + 1e-9:
            return PlanResult(
                ok=False, placements=sorted(base, key=lambda p: (p.on_at, p.name)),
                peak_w=s.start_w, peak_at=0,
                reason=f"主机 {s.name} 启动瓦数 {s.start_w:.0f}W 已超过上限 {cap_w:.0f}W",
                offending=[s.name],
            )
        if s.start_s > deadline:
            return PlanResult(
                ok=False, placements=sorted(base, key=lambda p: (p.on_at, p.name)),
                peak_w=steady_total, peak_at=0,
                reason=f"主机 {s.name} 启动需 {s.start_s}s，超过复电时限 {deadline}s",
                offending=[s.name],
            )

    base_peak, base_at = peak_of(base_segs, horizon)
    if base_peak > cap_w + 1e-9:
        return PlanResult(
            ok=False, placements=sorted(base, key=lambda p: (p.on_at, p.name)),
            peak_w=base_peak, peak_at=base_at,
            reason=f"已合闸负载 {base_peak:.0f}W 已超过上限 {cap_w:.0f}W",
            offending=[s.name for s in pending],
        )

    # Most constrained first: largest surge, then least slack.
    pending.sort(key=lambda s: (-s.start_w, deadline - s.start_s, s.name))

    chosen: Dict[str, Placed] = {}
    segs: List[Segment] = list(base_segs)
    nodes = 0

    def dfs(idx: int) -> bool:
        nonlocal nodes, segs
        if idx == len(pending):
            return True
        spec = pending[idx]
        latest = deadline - spec.start_s
        options: List[Tuple[float, int]] = []
        for t in range(0, latest + 1):
            nodes += 1
            if nodes > node_budget:
                raise _Budget()
            peak = _candidate_peak(segs, t, spec.start_s, spec.start_w, spec.steady_w, horizon)
            if peak <= cap_w + 1e-9:
                options.append((peak, t))
        # Start as early as possible (fastest restoration); only stagger when
        # the cap forces it.  A candidate second is unique per host, so the
        # secondary key on peak is only a deterministic tie-breaker.
        options.sort(key=lambda o: (o[1], o[0]))
        for _, t in options:
            p = Placed(spec.name, t, spec.start_s, spec.start_w, spec.steady_w)
            chosen[spec.name] = p
            added = segments_of([p])
            segs = segs + added
            if dfs(idx + 1):
                return True
            segs = segs[: len(segs) - len(added)]
            chosen.pop(spec.name, None)
        return False

    try:
        found = dfs(0)
    except _Budget:
        return PlanResult(
            ok=False, placements=sorted(base, key=lambda p: (p.on_at, p.name)),
            peak_w=base_peak, peak_at=base_at,
            reason="排程搜索超过节点上限，按无解处理（不冒险合闸）",
            offending=[s.name for s in pending],
        )

    if not found:
        return PlanResult(
            ok=False, placements=sorted(base, key=lambda p: (p.on_at, p.name)),
            peak_w=base_peak, peak_at=base_at,
            reason=(
                f"在 {deadline}s 内、上限 {cap_w:.0f}W 下找不到让全部主机按时就绪的排程"
            ),
            offending=[s.name for s in pending],
        )

    all_placements = sorted(base + list(chosen.values()), key=lambda p: (p.on_at, p.name))
    peak, at = peak_of(segments_of(all_placements), horizon)
    ok, why = validates(
        all_placements, cap_w, deadline,
        check_deadline=[s.name for s in pending],
    )
    if not ok:  # defensive: search should make this impossible
        return PlanResult(ok=False, placements=all_placements, peak_w=peak,
                          peak_at=at, reason=why)
    return PlanResult(ok=True, placements=all_placements, peak_w=peak, peak_at=at)


class _Budget(Exception):
    pass
