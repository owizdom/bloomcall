"""The shared spending cap and the Claude session allowance."""
import threading
from typing import Callable, Dict, Optional, Tuple

from .contracts import BloomError

MIN_CLAUDE_ALLOWANCE = 10000  # microdollars


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class SpendGuard:
    """Known charges + unresolved + active reservations never exceed the limit."""

    def __init__(self, limit_microusd: int, checkpoint: Callable[[], None]) -> None:
        self._limit = int(limit_microusd)
        self._checkpoint = checkpoint
        self._lock = threading.Lock()
        self._next = 1
        self._active: Dict[int, Tuple[str, int]] = {}
        self._known: Dict[str, int] = {}
        self._unknown: Dict[str, int] = {}

    def _held(self) -> int:
        return (sum(self._known.values()) + sum(self._unknown.values())
                + sum(amount for _, amount in self._active.values()))

    def available(self) -> int:
        with self._lock:
            return self._limit - self._held()

    def reserve(self, arm: str, maximum_microusd: int) -> int:
        if not _is_int(maximum_microusd) or maximum_microusd < 0:
            raise BloomError("accounting_error")
        with self._lock:
            if maximum_microusd > self._limit - self._held():
                raise BloomError("budget_exhausted")
            number = self._next
            self._active[number] = (arm, maximum_microusd)
            try:
                self._checkpoint()
            except Exception:
                del self._active[number]
                raise BloomError("accounting_error") from None
            self._next += 1
            return number

    def settle(self, reservation: int, actual_microusd: Optional[int]) -> None:
        with self._lock:
            entry = self._active.pop(reservation, None)
            if entry is None:
                raise BloomError("accounting_error")
            arm, reserved = entry
            if actual_microusd is None:
                self._unknown[arm] = self._unknown.get(arm, 0) + reserved
                return
            if not _is_int(actual_microusd) or actual_microusd < 0:
                self._unknown[arm] = self._unknown.get(arm, 0) + reserved
                raise BloomError("accounting_error")
            if actual_microusd > reserved:
                self._known[arm] = self._known.get(arm, 0) + reserved
                raise BloomError("accounting_error")
            self._known[arm] = self._known.get(arm, 0) + actual_microusd

    def totals(self, arm: Optional[str] = None) -> Tuple[int, int]:
        with self._lock:
            if arm is None:
                return sum(self._known.values()), sum(self._unknown.values())
            return self._known.get(arm, 0), self._unknown.get(arm, 0)


def claude_allowance(available_microusd: int) -> Tuple[int, int]:
    """(CLI budget, maximum session charge) for the Claude attempt."""
    if available_microusd < MIN_CLAUDE_ALLOWANCE:
        raise BloomError("budget_exhausted")
    return available_microusd, available_microusd
