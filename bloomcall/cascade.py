"""The run state machine: Darkbloom first, one handoff to Claude, one record (spec 0009).

The cascade reaches the world only through the injected Services callables. Every workspace
and bridge it opens is closed on every way out, the SIGINT and SIGTERM handlers it installs are
put back, and the run record is stored at each state change so a crash leaves a truthful file.
Nothing here formats a key, a task or a command into a record, a notice or an error.
"""
import contextlib
import copy
import hashlib
import math
import signal
import threading
from datetime import timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .contracts import (
    ERRORS,
    VERSION,
    BloomError,
    Candidate,
    Credentials,
    Outcome,
    Repository,
    Request,
    Services,
)
from .limits import SpendGuard

MODEL_D = "qwen4-35b-a3b"  # RULINGS 65
MODEL_C = "claude-opus-5-5"
PRICE_TIMEOUT_SECONDS = 30.0

_NAME = {"d": "darkbloom", "c": "claude"}

# Attempt statuses that start Claude (draft 1 section 4.8, priorities 5 to 11), with the notice text.
_REASONS = {
    "agent_error": "agent error",
    "turn_limit": "turn limit reached",
    "wall_limit": "attempt timed out",
    "tool_leak": "tool-call markup detected",
    "no_source": "no source change",
    "tests_failed": "tests failed",
    "test_timeout": "tests timed out",
}
_AGENT_RED = ("agent_error", "turn_limit", "wall_limit", "tool_leak")
_TEST_STATUS = {"passed": "accepted", "failed": "tests_failed", "timeout": "test_timeout"}
_CALL_FIELDS = (
    "reservation", "request", "try", "started_at", "elapsed_ms", "status", "http_status",
    "prompt_bytes", "max_tokens", "input_tokens", "output_tokens", "reserved_microusd",
    "known_microusd", "unknown_microusd",
)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _attempt_record(model: str) -> Dict[str, Any]:
    return {
        "model": model, "status": "not_started", "started_at": None, "finished_at": None,
        "elapsed_ms": 0, "agent_exit": None, "agent_turns": None, "agent_elapsed_ms": 0,
        "changed_files": None, "source_files": None,
        "test": {"status": "not_run", "exit_code": None, "elapsed_ms": 0},
        "known_microusd": 0, "unknown_microusd": 0, "active_microusd": 0,
        "input_tokens": None, "output_tokens": None, "calls": [],
    }


class _Run(object):
    def __init__(self, request: Request, repo: Repository, credentials: Credentials,
                 run_dir: Any, services: Services,
                 notify: Optional[Callable[[str], None]]) -> None:
        self.request = request
        self.repo = repo
        self.creds = credentials
        self.run_dir = run_dir
        self.s = services
        self.notify = notify
        self.lock = threading.RLock()
        self.spend = SpendGuard(request.limits.budget_microusd, self._guard_checkpoint)
        # signals
        self.signum = None  # type: Optional[int]
        self.interruptible = False
        self.crit = 0
        # bookkeeping
        self.t_run = services.monotonic()
        self.t0 = {}  # type: Dict[str, float]
        self.deadline = {}  # type: Dict[str, float]
        self.current = None  # type: Optional[str]
        self.closed = set()  # type: Set[str]
        self.ws = {}  # type: Dict[str, Any]
        self.removed = set()  # type: Set[str]
        self.handle = None  # type: Any
        self.handles = []  # type: List[Any]
        self.stopped = set()  # type: Set[int]
        self.candidates = {}  # type: Dict[str, Candidate]
        self.price = None  # type: Any
        # Claude's session, accounted here because its cost is reported once, after the fact.
        self.c_res = None  # type: Optional[int]
        self.c_reservation_id = 0
        self.c_reserved = 0
        self.c_allowance = 0
        self.c_known = 0
        self.c_unknown = 0
        self.c_launched = False
        self.c_agent_ms = 0
        # outcome
        self.result = "running"
        self.error = None  # type: Optional[str]
        self.exit = None  # type: Optional[int]
        self.durable = False
        self.outcome = None  # type: Optional[Outcome]
        self.rec = {
            "schema_version": 1, "tool_version": VERSION, "run_id": str(getattr(run_dir, "name", "")),
            "started_at": self._ts(), "finished_at": None, "elapsed_ms": 0, "state": "preflight",
            "mode": request.mode, "base_commit": repo.base, "task_sha256": _sha(request.task),
            "test_sha256": _sha(request.test), "apply_requested": bool(request.apply),
            "limits": {"turns": request.limits.turns, "seconds": request.limits.seconds,
                       "budget_microusd": request.limits.budget_microusd},
            "price": None, "darkbloom": _attempt_record(MODEL_D), "claude": _attempt_record(MODEL_C),
            "handoff_reason": None, "winner": None, "patch": None,
            "cost": {"known_microusd": 0, "unknown_microusd": 0, "active_microusd": 0,
                     "accounted_microusd": 0},
            "result": "running", "error": None, "exit_code": None, "cleanup": "pending",
        }  # type: Dict[str, Any]

    # ------------------------------------------------------------------ signals

    def handler(self, signum: int, frame: Any) -> None:
        if self.signum is None:
            self.signum = signum
        if self.interruptible and self.crit == 0:
            self.interruptible = False
            raise KeyboardInterrupt()

    @contextlib.contextmanager
    def _critical(self) -> Any:
        self.crit += 1
        try:
            yield
        finally:
            self.crit -= 1

    def _check_cancel(self) -> None:
        if self.signum is not None:
            raise KeyboardInterrupt()

    # -------------------------------------------------------------------- time

    def _ts(self) -> str:
        now = self.s.utcnow()
        if now.tzinfo is not None:
            now = now.astimezone(timezone.utc)
        return now.strftime("%Y-%m-%dT%H:%M:%S") + ".%03dZ" % (now.microsecond // 1000)

    def _ms(self, start: float) -> int:
        return max(0, int(math.floor((self.s.monotonic() - start) * 1000.0 + 1e-6)))

    # ------------------------------------------------------------------- money

    def _money_public(self) -> Dict[str, Tuple[int, int, int]]:
        known, unknown = self.spend.totals(None)
        held = self.request.limits.budget_microusd - self.spend.available()
        active = max(0, held - known - unknown)
        c_active = self.c_reserved if self.c_res is not None else 0
        d_known, d_unknown = self.spend.totals("d")
        d_known = max(d_known, self._observed_known())
        return {"darkbloom": (d_known, d_unknown, max(0, active - c_active)),
                "claude": (self.c_known, self.c_unknown, c_active)}

    def _observed_known(self) -> int:
        """Darkbloom's known charges as the bridge saw them, an over-charge included."""
        try:
            return sum(int(r.get("known_microusd") or 0) for r in self._rows())
        except Exception:
            return 0

    def _money_peek(self) -> Optional[Dict[str, Tuple[int, int, int]]]:
        """Read the guard while its lock is held by this very call chain (checkpoint)."""
        try:
            active = list(self.spend._active.values())
            known = dict(self.spend._known)
            unknown = dict(self.spend._unknown)
        except Exception:
            return None
        return {
            "darkbloom": (known.get("d", 0), unknown.get("d", 0),
                          sum(a for arm, a in active if arm == "d")),
            "claude": (self.c_known, self.c_unknown, sum(a for arm, a in active if arm == "c")),
        }

    def _apply_money(self, money: Optional[Dict[str, Tuple[int, int, int]]]) -> None:
        if money is None:
            return
        totals = [0, 0, 0]
        for name in ("darkbloom", "claude"):
            a = self.rec[name]
            values = money[name] if a["status"] != "not_started" else (0, 0, 0)
            a["known_microusd"], a["unknown_microusd"], a["active_microusd"] = values
            for i in range(3):
                totals[i] += values[i]
        self.rec["cost"] = {
            "known_microusd": totals[0], "unknown_microusd": totals[1], "active_microusd": totals[2],
            "accounted_microusd": totals[0] + totals[1] + totals[2],
        }

    # ----------------------------------------------------------------- records

    def _write(self) -> None:
        self.rec["elapsed_ms"] = self._ms(self.t_run)
        try:
            self.s.store_record(self.run_dir, copy.deepcopy(self.rec))
        except BloomError:
            raise
        except Exception:
            raise BloomError("storage_failed") from None
        self.durable = True

    def _guard_checkpoint(self) -> None:
        with self.lock:
            self._apply_money(self._money_peek())
            self._write()

    def _store(self) -> None:
        with self._critical():
            money = self._money_public()
            with self.lock:
                self._apply_money(money)
                self._write()

    def _set_state(self, state: str) -> None:
        self.rec["state"] = state
        self._store()

    def _notice(self, message: str) -> None:
        if self.notify is None:
            return
        try:
            self.notify(message)
        except Exception:
            pass

    # ---------------------------------------------------------------- attempts

    def _begin(self, arm: str, state: str) -> None:
        start = self.s.monotonic()
        self.t0[arm] = start
        self.deadline[arm] = start + self.request.limits.seconds
        a = self.rec[_NAME[arm]]
        a["status"] = "running"
        a["started_at"] = self._ts()
        self.current = arm
        self._set_state(state)

    def _stop_handle(self) -> None:
        for handle in self.handles:
            if id(handle) in self.stopped:
                continue
            self.stopped.add(id(handle))
            try:
                handle.stop()
            except Exception:
                pass

    def _rows(self) -> List[Dict[str, Any]]:
        raw = getattr(self.handle, "calls", None) if self.handle is not None else None
        rows = []  # type: List[Dict[str, Any]]
        try:
            for row in list(raw or []):
                rows.append({key: row.get(key) for key in _CALL_FIELDS})
        except Exception:
            return []
        return rows

    def _release_claude(self) -> None:
        """Settle Claude's reservation: unknown if the session may have run, nothing if it never did."""
        if self.c_res is None:
            return
        reservation, self.c_res = self.c_res, None
        try:
            if self.c_launched:
                self.spend.settle(reservation, None)
                self.c_unknown += self.c_reserved
            else:
                self.spend.settle(reservation, 0)
        except Exception:
            self.c_unknown += self.c_reserved

    def _settle_claude(self, reported: Any) -> None:
        reservation, self.c_res = self.c_res, None
        if reservation is None:
            return
        if _is_int(reported) and reported >= 0:
            self.c_known += reported  # the observed charge, even above the reservation
            self.spend.settle(reservation, reported)  # raises accounting_error when above
        else:
            self.spend.settle(reservation, None)
            self.c_unknown += self.c_reserved

    def _close(self, arm: str) -> None:
        """Finish an attempt in memory: stop the bridge, settle, stamp the end. Never stores."""
        a = self.rec[_NAME[arm]]
        if arm in self.closed or a["status"] == "not_started":
            return
        self.closed.add(arm)
        with self._critical():
            if arm == "d":
                self._stop_handle()
                a["calls"] = self._rows()
                counts = [r[k] for r in a["calls"] for k in ("input_tokens", "output_tokens")]
                if any(_is_int(v) for v in counts):
                    for field, key in (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens")):
                        a[field] = sum(r[key] for r in a["calls"] if _is_int(r[key]))
            else:
                self._release_claude()
                if self.c_launched:
                    reserved = self.c_reserved
                    a["calls"] = [{
                        "reservation": self.c_reservation_id,
                        "request": 1, "try": 1, "started_at": a["started_at"],
                        "elapsed_ms": self.c_agent_ms, "status": "session", "http_status": None,
                        "prompt_bytes": None, "max_tokens": None, "input_tokens": None,
                        "output_tokens": None, "reserved_microusd": reserved,
                        "known_microusd": self.c_known, "unknown_microusd": self.c_unknown,
                    }]
            a["finished_at"] = self._ts()
            a["elapsed_ms"] = self._ms(self.t0[arm])
            if self.current == arm:
                self.current = None
            money = self._money_public()
            with self.lock:
                self._apply_money(money)

    def _mark_attempt(self, code: str, cancelled: bool = False) -> None:
        arm = self.current
        if arm is None:
            return
        a = self.rec[_NAME[arm]]
        if a["status"] == "running":
            if cancelled:
                a["status"] = "cancelled"
            else:
                a["status"] = {"accounting_error": "accounting_error",
                               "budget_exhausted": "budget_limit"}.get(code, "infra_error")
        if a["test"]["status"] == "running":
            a["test"]["status"] = "cancelled" if cancelled else "error"
            a["test"]["exit_code"] = None
        self._close(arm)

    # -------------------------------------------------------------------- flow

    def _flow(self) -> None:
        request = self.request
        self._store()  # the first checkpoint: a failure here prevents all paid work
        use_darkbloom = request.mode != "claude_only"
        if use_darkbloom:
            self._check_cancel()
            if not self.creds.darkbloom:
                raise BloomError("missing_darkbloom_key")
            timeout = float(min(PRICE_TIMEOUT_SECONDS, request.limits.seconds))
            price = self.s.fetch_price(MODEL_D, self.creds.darkbloom, timeout)
            self.price = price
            self.rec["price"] = {
                "model": price.model,
                "input_usd_per_token": format(price.input_usd_per_token, "f"),
                "output_usd_per_token": format(price.output_usd_per_token, "f"),
                "context_tokens": price.context_tokens,
                "max_output_tokens": price.max_output_tokens,
            }
        self._check_cancel()
        self._set_state("ready")
        winner = None  # type: Optional[str]
        if use_darkbloom:
            status = self._attempt("d")
            if status == "accepted":
                winner = "d"
            elif request.mode == "cascade" and self.creds.anthropic:
                if self._claude(status) == "accepted":
                    winner = "c"
        else:
            if not self.creds.anthropic:
                raise BloomError("agent_launch_failed")
            if self._claude(None) == "accepted":
                winner = "c"
        if winner is None:
            self.result, self.exit = "unresolved", 1
            return
        self._deliver(winner)

    def _workspace(self, arm: str) -> Any:
        with self._critical():
            ws = self.s.create_workspace(self.repo, self.run_dir, arm)
            self.ws[arm] = ws
        self._check_cancel()
        return ws

    def _attempt(self, arm: str) -> str:
        s, request = self.s, self.request
        a = self.rec[_NAME[arm]]
        if arm == "d":
            self._check_cancel()
            self._begin("d", "darkbloom")
            self._notice("starting Darkbloom.")
        ws = self._workspace(arm)
        handle = None
        if arm == "d":
            with self._critical():
                handle = s.start_bridge(self.creds.darkbloom, self.price, self.spend,
                                        self.deadline["d"], s.monotonic)
                self.handle = handle
                self.handles.append(handle)
            self._check_cancel()
        else:
            self.c_launched = True
            self.spend.claude_budget_microusd = self.c_allowance
        result = s.run_agent(arm, request, ws, self.creds, handle, self.spend, self.deadline[arm],
                             s.monotonic)
        self._check_cancel()
        a["agent_exit"] = result.exit_code
        a["agent_turns"] = result.turns
        a["agent_elapsed_ms"] = result.elapsed_ms
        if arm == "c":
            self.c_agent_ms = result.elapsed_ms if _is_int(result.elapsed_ms) else 0
            with self._critical():
                self._settle_claude(result.reported_microusd)
        status = result.status
        if status == "cancelled":
            raise KeyboardInterrupt()
        if status == "accounting_error":
            raise BloomError("accounting_error")
        if status == "budget_limit":
            raise BloomError("budget_exhausted")
        if status == "completed" and arm == "d" and getattr(handle, "leak_detected", False) is True:
            status = "tool_leak"
        if status in _AGENT_RED:
            a["status"] = status
        elif status == "completed":
            a["status"] = self._judge(arm, ws, a)
        else:
            raise BloomError("internal_error")
        self._close(arm)
        self._store()
        return a["status"]

    def _judge(self, arm: str, ws: Any, a: Dict[str, Any]) -> str:
        s = self.s
        try:
            candidate = s.capture_candidate(self.repo, ws)
        except BloomError as exc:
            if exc.code == "candidate_invalid":
                return "agent_error"
            raise
        self._check_cancel()
        patch = candidate.patch
        for key in (self.creds.darkbloom, self.creds.anthropic):
            if key and isinstance(patch, (bytes, bytearray)) and key.encode("utf-8") in patch:
                raise BloomError("secret_detected")
        self.candidates[arm] = candidate
        a["changed_files"] = len(candidate.paths)
        a["source_files"] = len(candidate.source_paths)
        self._store()
        if not candidate.source_paths:
            return "no_source"
        a["test"] = {"status": "running", "exit_code": None, "elapsed_ms": 0}
        self._store()
        outcome = s.run_test(self.request.test, ws, self.deadline[arm], s.monotonic)
        self._check_cancel()
        a["test"] = {"status": outcome.status, "exit_code": outcome.exit_code,
                     "elapsed_ms": outcome.elapsed_ms}
        if outcome.status == "cancelled":
            raise KeyboardInterrupt()
        if outcome.status == "error":
            raise BloomError("test_launch_failed")
        if outcome.status not in _TEST_STATUS:
            raise BloomError("internal_error")
        return _TEST_STATUS[outcome.status]

    def _claude(self, reason: Optional[str]) -> str:
        s = self.s
        self._check_cancel()
        first, maximum = s.claude_allowance(self.spend.available())
        if not _is_int(maximum) or maximum <= 0:
            raise BloomError("spend_unavailable")
        c = self.rec["claude"]
        start = s.monotonic()
        c["status"] = "running"
        c["started_at"] = self._ts()
        self.rec["handoff_reason"] = reason
        try:
            reservation = self.spend.reserve("c", maximum)
        except BaseException:
            c["status"] = "not_started"
            c["started_at"] = None
            self.rec["handoff_reason"] = None
            raise
        self.c_res, self.c_reservation_id, self.c_reserved = reservation, reservation, maximum
        self.c_allowance = first
        self.t0["c"] = start
        self.deadline["c"] = start + self.request.limits.seconds
        self.current = "c"
        if reason is not None:
            self._set_state("handoff")
            self._notice("handing off to Claude: %s." % _REASONS[reason])
        self._set_state("claude")
        return self._attempt("c")

    def _deliver(self, arm: str) -> None:
        s = self.s
        self._check_cancel()
        candidate = self.candidates[arm]
        self._set_state("saving")
        with self._critical():
            try:
                s.store_patch(self.run_dir, candidate.patch)
            except BloomError:
                raise
            except Exception:
                raise BloomError("storage_failed") from None
            self.rec["patch"] = {"path": "change.patch",
                                 "sha256": hashlib.sha256(candidate.patch).hexdigest(),
                                 "bytes": len(candidate.patch), "applied": False}
            self.rec["winner"] = _NAME[arm]
        self._store()
        self.result, self.exit = "resolved", 0
        if not self.request.apply:
            return
        self._set_state("applying")
        self._notice("applying the winning patch.")
        with self._critical():
            try:
                s.apply_candidate(self.repo, candidate)
            except Exception as exc:
                if self.signum is not None:
                    raise KeyboardInterrupt() from None
                code = exc.code if isinstance(exc, BloomError) else "apply_failed"
                if code not in ("checkout_changed", "apply_failed"):
                    code = "apply_failed"
                self.result, self.error, self.exit = "apply_failed", code, ERRORS[code][0]
                return
            self.rec["patch"]["applied"] = True
        self._store()

    # ------------------------------------------------------------- error paths

    def _cancel(self) -> None:
        self.interruptible = False
        self._mark_attempt("cancelled", cancelled=True)
        self.result, self.error = "cancelled", "cancelled"
        self.exit = 143 if self.signum == signal.SIGTERM else 130

    def _error(self, code: str) -> None:
        self.interruptible = False
        if code == "cancelled":
            self._cancel()
            return
        if code not in ERRORS:
            code = "internal_error"
        self._mark_attempt(code)
        if self.error is None:
            self.error = code
            self.exit = ERRORS[code][0]
            self.result = ("budget_exhausted" if self.exit == 4
                           else "accounting_error" if code == "accounting_error" else "error")

    def run(self) -> None:
        try:
            self.interruptible = True
            try:
                self._flow()
            except KeyboardInterrupt:
                self._cancel()
            except BloomError as exc:
                self._error("cancelled" if self.signum is not None else exc.code)
            except Exception:
                self._error("cancelled" if self.signum is not None else "internal_error")
        finally:
            self._finalize()

    # ---------------------------------------------------------------- finalize

    def _finalize(self) -> None:
        self.interruptible = False
        with self._critical():
            self._stop_handle()
            for arm in ("d", "c"):
                try:
                    self._close(arm)
                except Exception:
                    pass
            self._release_claude()
            failed = False
            for arm in reversed(list(self.ws)):
                if arm in self.removed:
                    continue
                self.removed.add(arm)
                try:
                    self.s.remove_workspace(self.repo, self.ws[arm])
                except Exception:
                    failed = True
            if failed and self.error is None:
                self.error, self.exit = "cleanup_failed", ERRORS["cleanup_failed"][0]
            if self.exit is None:
                self.error = self.error or "internal_error"
                self.exit = ERRORS[self.error][0]
                self.result = "error" if self.result == "running" else self.result
            try:
                money = self._money_public()
                money = {name: (k, u + a, 0) for name, (k, u, a) in money.items()}
            except Exception:
                money = None
            with self.lock:
                self._apply_money(money)
                self.rec["state"] = "finished"
                self.rec["finished_at"] = self._ts()
                self.rec["result"] = self.result
                self.rec["cleanup"] = "failed" if failed else "complete"
                self.rec["error"] = self.error
                self.rec["exit_code"] = self.exit
                try:
                    self._write()
                except Exception:
                    if self.error is None:
                        self.error, self.exit = "storage_failed", ERRORS["storage_failed"][0]
                        self.rec["error"], self.rec["exit_code"] = self.error, self.exit
                record = copy.deepcopy(self.rec) if self.durable else None
            self.outcome = Outcome(exit_code=int(self.exit), record=record, error=self.error)


def execute(request: Request, repo: Repository, credentials: Credentials, run_dir: Any,
            services: Services, notify: Optional[Callable[[str], None]] = None) -> Outcome:
    """Own the state machine, the handoff decision and the final accounting."""
    run = _Run(request, repo, credentials, run_dir, services, notify)
    previous = {}  # type: Dict[int, Any]
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                previous[signum] = signal.signal(signum, run.handler)
            except (ValueError, OSError):
                pass  # not the main thread: no handler, no cancellation by signal
        run.run()
    finally:
        for signum, old in previous.items():
            try:
                signal.signal(signum, old if old is not None else signal.SIG_DFL)
            except (ValueError, OSError):
                pass
    assert run.outcome is not None
    return run.outcome
