"""Step-driven drill controller.

The controller owns the simulated clock, the plan and the operator actions.
It never mutates simulated hosts directly: every breaker close, probe, settle
and test request is a real HTTP call to the separate PDU simulator service.
That keeps the "配电端拒绝超限合闸" boundary honest -- the drill cannot cheat
by lowering its own load model.

Clock model: drill seconds 0, 1, 2, ...  A host scheduled for second T is
switched on when the clock *reaches* T (immediately for T=0).  The clock moves
only through explicit ``tick`` calls, so a run is fully reproducible.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import requests

from . import engine
from .engine import FAILED, PENDING, PROBING, READY, SERVING, STARTING, HostSpec, Placed


class SimulatorClient:
    """Real HTTP client for the PDU simulator service."""

    def __init__(self, base_url: str, timeout: float = 2.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: Optional[dict] = None) -> dict:
        url = f"{self.base_url}{path}"
        try:
            resp = requests.request(method, url, json=payload, timeout=self.timeout)
        except requests.RequestException as exc:
            raise SimulatorError(f"{method} {path}: {exc}") from exc
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code >= 400:
            # Business rejections (cap breach, not ready, ...) come back as
            # JSON with ok=false and must be surfaced to the operator, not
            # treated as a transport failure.
            if isinstance(body, dict):
                return {"ok": False, "status": resp.status_code,
                        "reason": body.get("reason") or resp.text, **body}
            raise SimulatorError(f"{method} {path}: HTTP {resp.status_code}: {resp.text}")
        if body is None:
            raise SimulatorError(f"{method} {path}: invalid JSON")
        body.setdefault("status", resp.status_code)
        return body

    def reset(self, cap_w: Optional[float] = None,
              hosts: Optional[List[dict]] = None) -> dict:
        return self._request("POST", "/api/reset", {"cap_w": cap_w, "hosts": hosts})

    def close_breaker(self, name: str, start_w: float, steady_w: float,
                      start_s: int, t: int) -> dict:
        return self._request(
            "POST", "/api/breaker/close",
            {"host": name, "start_w": start_w, "steady_w": steady_w,
             "start_s": start_s, "t": t},
        )

    def extend_start(self, name: str, extra_s: int, t: int) -> dict:
        return self._request(
            "POST", f"/api/hosts/{name}/delay", {"extra_s": extra_s, "t": t}
        )

    def probe(self, name: str, t: int) -> dict:
        return self._request("GET", f"/api/hosts/{name}/probe?t={int(t)}")

    def settle(self, name: str, t: int) -> dict:
        return self._request("POST", f"/api/hosts/{name}/settle", {"t": t})

    def settle_batch(self, names: List[str], t: int) -> dict:
        return self._request("POST", "/api/settle", {"hosts": names, "t": t})

    def serve(self, name: str, t: int, op: str = "health") -> dict:
        return self._request("POST", f"/api/hosts/{name}/request", {"op": op, "t": t})

    def state(self) -> dict:
        return self._request("GET", "/api/state")


class SimulatorError(RuntimeError):
    pass


@dataclass
class HostRuntime:
    spec: HostSpec
    phase: str = PENDING
    delay_s: int = 0
    on_at: Optional[int] = None          # absolute drill second breaker closed
    planned_on_at: Optional[int] = None  # absolute, for pending hosts
    ready_at: Optional[int] = None       # absolute, predicted or actual
    ready_actual: Optional[int] = None   # set when probe passes
    probe_tries: int = 0
    probe_passed: bool = False           # liveness passed; settle still gated
    settle_tries: int = 0                # same-second settle attempts refused
    serving: bool = False
    accepted: int = 0
    note: str = ""

    @property
    def effective_start_s(self) -> int:
        return self.spec.start_s + self.delay_s

    def to_dict(self) -> dict:
        return {
            "name": self.spec.name,
            "start_w": self.spec.start_w,
            "start_s": self.spec.start_s,
            "steady_w": self.spec.steady_w,
            "delay_s": self.delay_s,
            "effective_start_s": self.effective_start_s,
            "phase": self.phase,
            "planned_on_at": self.planned_on_at,
            "on_at": self.on_at,
            "ready_at": self.ready_at,
            "ready_actual": self.ready_actual,
            "probe_passed": self.probe_passed,
            "probe_tries": self.probe_tries,
            "settle_tries": self.settle_tries,
            "serving": self.serving,
            "accepted": self.accepted,
            "note": self.note,
        }


class Drill:
    def __init__(self, sim: SimulatorClient) -> None:
        self.sim = sim
        self.lock = threading.RLock()
        self.cap_w: Optional[float] = None
        self.deadline: Optional[int] = None
        self.now = 0
        self.closed = False        # 合闸 performed
        self.stopped = False       # latest re-plan failed -> no new closes
        self.hosts: Dict[str, HostRuntime] = {}
        self.plan: Optional[engine.PlanResult] = None
        self.plan_now = 0
        self.events: List[dict] = []
        self.requests: List[dict] = []
        self.history: List[dict] = []
        self.peak_w = 0.0
        self.peak_at = 0
        self.sim_error: Optional[str] = None
        self.sim_state: Optional[dict] = None
        self._log("系统", "演练控制器已启动，等待配置")

    # ------------------------------------------------------------------ util
    def _log(self, kind: str, text: str) -> None:
        self.events.append({"t": self.now, "kind": kind, "text": text})
        del self.events[:-500]

    def _sim_fail(self, exc: Exception) -> str:
        self.sim_error = f"{type(exc).__name__}: {exc}"
        self._log("错误", f"配电模拟服务不可用：{self.sim_error}")
        return self.sim_error

    def _window(self) -> int:
        assert self.deadline is not None
        return max(0, self.deadline - self.now)

    def _pending(self) -> List[HostRuntime]:
        return [h for h in self.hosts.values() if h.on_at is None]

    def _live(self) -> List[HostRuntime]:
        return [h for h in self.hosts.values() if h.on_at is not None]

    def _draw(self, h: HostRuntime) -> float:
        if h.on_at is None:
            return 0.0
        if h.phase in (STARTING, PROBING):
            return h.spec.start_w
        if h.phase in (READY, SERVING):
            return h.spec.steady_w
        return 0.0

    def current_load(self) -> float:
        return sum(self._draw(h) for h in self.hosts.values())

    # ----------------------------------------------------------- configure
    def configure(self, hosts: List[HostSpec], cap_w: float, deadline: int) -> dict:
        with self.lock:
            if cap_w <= 0:
                raise ValueError("机柜功率上限必须为正数")
            if deadline <= 0:
                raise ValueError("复电时限必须为正整数秒")
            if not (2 <= len(hosts) <= 6):
                raise ValueError("主机数量必须为 2～6 台")
            cleaned: List[HostSpec] = []
            warnings: List[str] = []
            for h in hosts:
                name = h.name.strip()
                if not name:
                    raise ValueError("主机名称不能为空")
                if h.start_w <= 0 or h.steady_w <= 0:
                    raise ValueError(f"主机 {name} 的瓦数必须为正数")
                if h.start_s <= 0:
                    raise ValueError(f"主机 {name} 的启动秒数必须为正整数")
                if h.steady_w > cap_w:
                    raise ValueError(f"主机 {name} 稳态瓦数超过机柜上限")
                if h.start_w > cap_w:
                    # Not fatal at configure time -- the start plan will refuse
                    # it -- but it can never be switched on safely.
                    warnings.append(f"{name} 启动瓦数超过机柜上限，排程将无解")
                cleaned.append(HostSpec(name, h.start_w, h.start_s, h.steady_w))
            hosts = cleaned
            if len({h.name for h in hosts}) != len(hosts):
                raise ValueError("主机名称不能重复")

            self.cap_w = float(cap_w)
            self.deadline = int(deadline)
            self.now = 0
            self.closed = False
            self.stopped = False
            self.plan = None
            self.plan_now = 0
            self.hosts = {h.name: HostRuntime(spec=h) for h in hosts}
            self.events.clear()
            self.requests.clear()
            self.history.clear()
            self.peak_w = 0.0
            self.peak_at = 0
            self.sim_error = None
            self._log(
                "配置",
                f"{len(hosts)} 台主机，上限 {cap_w:.0f}W，复电时限 {deadline}s",
            )
            for w in warnings:
                self._log("提示", w)
            # Sync the independent simulator; its cap is the authoritative one.
            try:
                self.sim.reset(
                    cap_w=self.cap_w,
                    hosts=[
                        {"name": h.spec.name, "start_w": h.spec.start_w,
                         "start_s": h.spec.start_s, "steady_w": h.spec.steady_w}
                        for h in self.hosts.values()
                    ],
                )
                self.sim_state = self.sim.state()
                self._log("配电", "配电模拟服务已同步配置")
            except Exception as exc:
                self._sim_fail(exc)
            self._record_load()
            return self.snapshot()

    def reset(self) -> dict:
        with self.lock:
            self.cap_w = None
            self.deadline = None
            self.now = 0
            self.closed = False
            self.stopped = False
            self.hosts.clear()
            self.plan = None
            self.plan_now = 0
            self.events.clear()
            self.requests.clear()
            self.history.clear()
            self.peak_w = 0.0
            self.peak_at = 0
            self.sim_error = None
            self.sim_state = None
            try:
                self.sim.reset()
            except Exception as exc:
                self._sim_fail(exc)
            self._log("系统", "演练已重置")
            return self.snapshot()

    # -------------------------------------------------------------- plan
    def _build_plan(self) -> engine.PlanResult:
        assert self.cap_w is not None and self.deadline is not None
        committed: Dict[str, Placed] = {}
        for h in self._live():
            if h.phase == FAILED:
                continue
            # ``on_at`` is relative to "now" (negative for a host closed
            # earlier).  The startup segment is the host's full startup window,
            # so its tail lands exactly on its remaining time: a host with 3s
            # left still blocks the cap for 3 more seconds.  Once its window
            # is over the surge segment lies entirely in the past and only the
            # steady tail remains.  A host in PROBING has passed liveness but
            # its settle is not confirmed by the PDU (it can be refused this
            # second), so we cover the whole planning horizon with whichever of
            # its two wattages is larger: an envelope that stays safe whether
            # the settle lands now, later, or never.
            duration = h.effective_start_s
            if h.phase == PROBING:
                elapsed = self.now - (h.on_at if h.on_at is not None else self.now)
                duration = elapsed + self._window() + 1
                envelope_w = max(h.spec.start_w, h.spec.steady_w)
                committed[h.spec.name] = Placed(
                    name=h.spec.name,
                    on_at=(h.on_at if h.on_at is not None else 0) - self.now,
                    duration=duration,
                    start_w=envelope_w,
                    steady_w=envelope_w,
                    reason="探活已过，转稳态待配电端确认",
                )
                continue
            committed[h.spec.name] = Placed(
                name=h.spec.name,
                on_at=(h.on_at if h.on_at is not None else 0) - self.now,
                duration=duration,
                start_w=h.spec.start_w,
                steady_w=h.spec.steady_w,
                reason="已合闸",
            )
        pending_specs = [
            HostSpec(h.spec.name, h.spec.start_w, h.effective_start_s, h.spec.steady_w)
            for h in self._pending()
        ]
        return engine.plan(pending_specs, self.cap_w, self._window(), committed=committed)

    def preview(self) -> dict:
        with self.lock:
            self._require_config()
            result = self._build_plan()
            return {**self.snapshot(), "plan": self._plan_view(result, self.now)}

    def start(self) -> dict:
        """合闸.  Only closes if a complete plan within the deadline exists."""
        with self.lock:
            self._require_config()
            if self.closed:
                raise ValueError("已经合闸")
            result = self._build_plan()
            self.plan, self.plan_now = result, self.now
            if not result.ok:
                self._log("拒绝", f"排程无解，不合闸：{result.reason}")
                return {**self.snapshot(), "ok": False,
                        "plan": self._plan_view(result, self.now),
                        "message": result.reason}
            self._apply_plan(result)
            self.closed = True
            self.stopped = False
            self._log(
                "合闸",
                f"全部主机可按时就绪，执行排程；预计峰值 "
                f"{result.peak_w:.0f}W（{result.peak_at}s）",
            )
            self._close_due()  # hosts scheduled for second 0
            self._sync_sim()
            self._record_load()
            return {**self.snapshot(), "ok": True,
                    "plan": self._plan_view(result, self.now),
                    "message": "排程可行，已合闸"}

    def _apply_plan(self, result: engine.PlanResult) -> None:
        assert result.ok
        for p in result.placements:
            h = self.hosts.get(p.name)
            if h is None or h.on_at is not None:
                continue
            h.planned_on_at = self.now + p.on_at
            h.ready_at = self.now + p.ready_at
            h.note = f"计划 {h.planned_on_at}s 合闸，{h.ready_at}s 就绪"

    def _replan(self) -> engine.PlanResult:
        result = self._build_plan()
        self.plan, self.plan_now = result, self.now
        if result.ok:
            self.stopped = False
            self._apply_plan(result)
            ready = [h.spec.name for h in self.hosts.values()
                     if h.phase in (READY, SERVING)]
            self._log(
                "重排",
                f"重排可行；新峰值预计 {result.peak_w:.0f}W"
                + (f"；已就绪 {', '.join(ready)} 继续接单" if ready else ""),
            )
        else:
            self.stopped = True
            for h in self._pending():
                h.planned_on_at = None
                h.ready_at = None
                h.note = "重排无解，暂停合闸"
            self._log("重排失败", f"停止新合闸：{result.reason}")
        return result

    # ------------------------------------------------------------- actions
    def delay(self, name: str, extra_s: int) -> dict:
        with self.lock:
            self._require_config()
            h = self.hosts.get(name)
            if h is None:
                raise ValueError(f"未知主机 {name}")
            if not isinstance(extra_s, int) or extra_s < 1:
                raise ValueError("延迟秒数必须为正整数")
            if h.phase not in (PENDING, STARTING):
                raise ValueError(f"{name} 处于 {h.phase}，只能延迟待上电或启动中的主机")
            if h.phase == STARTING:
                # The simulator owns the real startup window; extend it there.
                try:
                    res = self.sim.extend_start(h.spec.name, extra_s, self.now)
                except Exception as exc:
                    self._sim_fail(exc)
                    raise ValueError(f"配电模拟服务不可用，无法延迟：{exc}") from exc
                if not res.get("ok"):
                    raise ValueError(f"配电端拒绝延迟：{res.get('reason', '')}")
                h.delay_s += extra_s
                h.ready_at = (h.on_at or 0) + h.effective_start_s
                h.note = (
                    f"延迟 {h.delay_s}s：实际启动 {h.effective_start_s}s，"
                    f"{h.ready_at}s 就绪，期间仍按 {h.spec.start_w:.0f}W 计"
                )
                self._log(
                    "延迟",
                    f"{name} 启动延长 {h.delay_s}s（仍按启动瓦数 "
                    f"{h.spec.start_w:.0f}W 计），预计 {h.ready_at}s 就绪",
                )
            else:
                h.delay_s += extra_s
                h.note = f"待上电，启动时长调整为 {h.effective_start_s}s"
                self._log("延迟", f"{name} 启动时长调整为 {h.effective_start_s}s")
            self._replan()
            self._sync_sim()
            return self.snapshot()

    def tick(self, seconds: int = 1) -> dict:
        with self.lock:
            self._require_config()
            if not self.closed:
                raise ValueError("尚未合闸，不能推进时钟")
            seconds = max(1, int(seconds))
            for _ in range(seconds):
                self.now += 1
                # Finish the previous second's startup windows *before* closing
                # new breakers: at the boundary second an earlier host has
                # already dropped to steady, which is exactly the model the
                # plan (and the PDU's projection) assumed.
                self._advance_phases()
                self._probe_ready_hosts()
                settle_changed = self._settle_ready_hosts()
                # A refused settle (or a successful one) changes the real load:
                # with margin recovered this second, re-plan the hosts still
                # waiting for power against the actual load and remaining
                # deadline, and keep closing whenever a solution exists.  When
                # nothing changed this second the standing plan still holds.
                if self._pending() and (self.stopped or settle_changed):
                    self._replan_if_needed()
                elif not self._pending():
                    # Nothing is waiting for power anymore, so "halt new
                    # closes" is meaningless: clear it even if a settle was
                    # refused earlier (the live hosts simply retry next tick).
                    self.stopped = False
                if not self.stopped:
                    self._close_due()
                self._record_load()
            self._sync_sim()
            return self.snapshot()

    def _close_due(self) -> None:
        for h in self._pending():
            if self.stopped:
                # A refusal (or a failed close) halts all further closes; hosts
                # already on the wire stay on and keep serving.
                break
            if h.planned_on_at is not None and self.now >= h.planned_on_at:
                self._close(h)

    def _close(self, h: HostRuntime) -> None:
        assert self.cap_w is not None
        try:
            res = self.sim.close_breaker(
                h.spec.name, h.spec.start_w, h.spec.steady_w,
                h.effective_start_s, self.now,
            )
        except Exception as exc:
            self.stopped = True
            h.note = f"合闸失败：{exc}"
            self._sim_fail(exc)
            return
        if not res.get("ok"):
            self.stopped = True
            h.note = f"配电端拒绝：{res.get('reason', '')}"
            self._log("拒绝", f"{h.spec.name} 合闸被配电端拒绝：{res.get('reason', '')}")
            return
        h.phase = STARTING
        h.on_at = self.now
        h.ready_at = self.now + h.effective_start_s
        h.note = f"已合闸，启动 {h.spec.start_w:.0f}W × {h.effective_start_s}s"
        self._log(
            "合闸",
            f"{h.spec.name} 合闸（{h.spec.start_w:.0f}W × {h.effective_start_s}s，"
            f"{h.ready_at}s 就绪）",
        )

    def _advance_phases(self) -> None:
        for h in self.hosts.values():
            if h.phase == STARTING and h.ready_at is not None and self.now >= h.ready_at:
                h.phase = PROBING
                h.note = "启动窗口结束，等待探活（通过前仍按启动瓦数计）"
                self._log("探活", f"{h.spec.name} 开始探活（通过前仍按启动瓦数计）")

    def _probe_ready_hosts(self) -> None:
        """Liveness only: a passed probe makes the host *eligible* to settle.

        The phase stays PROBING (startup wattage keeps being charged) until the
        PDU confirms the actual switch to steady state in ``_settle_ready_hosts``.
        A failed probe is retried next second, again at startup wattage.
        """
        for h in self.hosts.values():
            if h.phase != PROBING or h.probe_passed:
                continue
            h.probe_tries += 1
            try:
                res = self.sim.probe(h.spec.name, self.now)
            except Exception as exc:
                self._sim_fail(exc)
                return
            if not res.get("alive"):
                h.note = f"探活未通过（第 {h.probe_tries} 次），下秒重试"
                continue
            h.probe_passed = True
            h.note = "探活通过，等待配电端确认转稳态"
            self._log("探活", f"{h.spec.name} 探活通过，申请转稳态（{self.now}s）")

    def _settle_ready_hosts(self) -> bool:
        """Ask the PDU to move eligible hosts to steady, under the real cap.

        The PDU applies the batch atomically and refuses the whole batch if the
        resulting draw would breach the cap now or in its projection.  On
        refusal we fall back host by host (configuration order, A then B):
        whichever subset is safe settles *this* second; the rest stay on
        startup wattage and are retried next second.  No settle call is ever
        made for a host that has not passed its probe.

        Returns True when at least one host actually changed wattage this call.
        """
        eligible = [h for h in self.hosts.values()
                    if h.phase == PROBING and h.probe_passed]
        if not eligible:
            return False
        names = [h.spec.name for h in eligible]
        for h in eligible:
            h.settle_tries = 0  # reset each second's attempt counters
        try:
            res = self.sim.settle_batch(names, self.now)
        except Exception as exc:
            self._sim_fail(exc)
            return False
        if res.get("ok"):
            self._confirm_settled(eligible)
            return True

        # Whole batch unsafe (or rejected): try the safe subset one by one.
        self._log(
            "拒绝",
            f"同秒转稳态被配电端拒绝：{res.get('reason', '')}；逐台重试安全子集",
        )
        any_settled = False
        for h in eligible:
            h.settle_tries += 1
            try:
                one = self.sim.settle(h.spec.name, self.now)
            except Exception as exc:
                self._sim_fail(exc)
                return any_settled
            if one.get("ok"):
                self._confirm_settled([h])
                any_settled = True
            else:
                # The PDU has not confirmed any spare margin for this host:
                # keep it on startup wattage and retry the settle next second.
                h.note = (
                    f"转稳态未获配电端确认（{one.get('reason', '')}），"
                    f"仍按启动 {h.spec.start_w:.0f}W 计，下秒重试"
                )
                self._log(
                    "等待",
                    f"{h.spec.name} 暂不转稳态，仍按启动瓦数 "
                    f"{h.spec.start_w:.0f}W 计，下秒重试",
                )
        if not any_settled:
            self.stopped = True
        return any_settled

    def _confirm_settled(self, hosts: List[HostRuntime]) -> None:
        for h in hosts:
            h.phase = READY
            h.ready_actual = self.now
            h.ready_at = self.now
            h.note = f"配电端已确认转稳态 {h.spec.steady_w:.0f}W，{self.now}s 就绪"
            self._log(
                "就绪",
                f"{h.spec.name} 经配电端确认转稳态，{self.now}s 就绪",
            )

    def _replan_if_needed(self) -> None:
        """Re-plan waiting hosts against the load confirmed by the PDU.

        Triggered after settles while hosts are still pending, including after
        a prior ``stopped``: when margin recovers this second and a feasible
        arrangement exists within the remaining deadline, closing resumes;
        otherwise the drill stays halted.
        """
        result = self._replan()
        self.stopped = not result.ok

    def test_request(self, name: Optional[str] = None) -> dict:
        with self.lock:
            self._require_config()
            if name is not None and name not in self.hosts:
                raise ValueError(f"未知主机 {name}")
            targets = [self.hosts[name]] if name else list(self.hosts.values())
            results = []
            for h in targets:
                if h.ready_actual is None:
                    reason = (
                        "探活已过但配电端未确认转稳态，控制器未转发"
                        if h.probe_passed
                        else "未探活通过，控制器未转发"
                    )
                    entry = {
                        "t": self.now, "host": h.spec.name, "sent": False,
                        "ok": False, "detail": reason,
                    }
                    self.requests.append(entry)
                    results.append(entry)
                    self._log("试请求", f"{h.spec.name} 未就绪，未转发")
                    continue
                try:
                    res = self.sim.serve(h.spec.name, self.now)
                except Exception as exc:
                    self._sim_fail(exc)
                    entry = {"t": self.now, "host": h.spec.name, "sent": True,
                             "ok": False, "detail": str(exc)}
                    self.requests.append(entry)
                    results.append(entry)
                    continue
                ok = bool(res.get("ok"))
                if ok:
                    h.serving = True
                    h.accepted += 1
                    h.phase = SERVING
                entry = {
                    "t": self.now, "host": h.spec.name, "sent": True,
                    "ok": ok, "detail": res.get("detail", ""),
                    "draw_w": res.get("draw_w"),
                }
                self.requests.append(entry)
                results.append(entry)
                self._log(
                    "试请求",
                    f"{h.spec.name} HTTP {'成功' if ok else '被拒'}：{res.get('detail', '')}",
                )
            del self.requests[:-200]
            self._sync_sim()
            return {"results": results, **self.snapshot()}

    # ----------------------------------------------------------- snapshots
    def _require_config(self) -> None:
        if self.cap_w is None or self.deadline is None:
            raise ValueError("请先配置主机")

    def _sync_sim(self) -> None:
        try:
            self.sim_state = self.sim.state()
            self.sim_error = None
        except Exception as exc:
            self._sim_fail(exc)

    def _record_load(self) -> None:
        load = self.current_load()
        if self.history and self.history[-1]["t"] == self.now:
            self.history[-1]["w"] = round(load, 1)
        else:
            self.history.append({"t": self.now, "w": round(load, 1)})
        del self.history[:-2000]
        if load > self.peak_w:
            self.peak_w = load
            self.peak_at = self.now

    def _plan_view(self, result: engine.PlanResult, origin: int) -> dict:
        d = result.to_dict()
        for p in d["placements"]:
            p["on_at"] = origin + p["on_at"]
            p["ready_at"] = origin + p["ready_at"]
        d["origin"] = origin
        return d

    def snapshot(self) -> dict:
        with self.lock:
            plan = self._plan_view(self.plan, self.plan_now) if self.plan else None
            return {
                "configured": self.cap_w is not None,
                "now": self.now,
                "cap_w": self.cap_w,
                "deadline": self.deadline,
                "remaining": (self.deadline - self.now) if self.deadline is not None else None,
                "closed": self.closed,
                "stopped": self.stopped,
                "load_w": self.current_load(),
                "peak_w": self.peak_w,
                "peak_at": self.peak_at,
                "hosts": [h.to_dict() for h in self.hosts.values()],
                "plan": plan,
                "history": list(self.history[-120:]),
                "events": list(self.events[-60:]),
                "requests": list(self.requests[-30:]),
                "sim": self.sim_state,
                "sim_error": self.sim_error,
            }
