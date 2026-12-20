"""Track 3 acceptance tests: bloomcall/accounting.py and bloomcall/limits.py.

Spec 0009 section 4 (Money), draft 1 sections 4.3 and 4.10, draft 2 AT25.
All amounts are integer microdollars. Offline, standard library plus pytest.
"""
import os
import random
import sys
import threading
from decimal import Decimal

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

class _Lazy(object):
    """Import on first attribute access, so a missing module fails the test, not collection."""

    def __init__(self, name):
        self._name = name

    def __getattr__(self, attr):
        import importlib
        return getattr(importlib.import_module(self._name), attr)

accounting = _Lazy("bloomcall.accounting")
limits = _Lazy("bloomcall.limits")
contracts = _Lazy("bloomcall.contracts")


def price(inp="0.000001", out="0.000002", context=1000, max_out=500):
    return contracts.Price(model="dark-model", input_usd_per_token=Decimal(inp),
                 output_usd_per_token=Decimal(out), context_tokens=context,
                 max_output_tokens=max_out)


def noop():
    return None


def guard(limit, checkpoint=noop):
    return limits.SpendGuard(limit, checkpoint)


def code_of(excinfo):
    return excinfo.value.code


# --------------------------------------------------------------------------
# price_usage: one conservative rounding per physical request
# --------------------------------------------------------------------------

class TestPriceUsage:
    def test_exact_amount(self):
        # 1000 * 0.000001 + 200 * 0.000002 = 0.0014 USD = 1400 microdollars
        assert accounting.price_usage(price(), 1000, 200) == 1400

    def test_result_is_a_plain_integer(self):
        r = accounting.price_usage(price(), 1000, 200)
        assert type(r) is int

    def test_zero_tokens_cost_nothing(self):
        assert accounting.price_usage(price(), 0, 0) == 0

    def test_fraction_of_a_microdollar_rounds_up(self):
        # 1 token at 0.0000001 USD = 0.1 microdollar
        assert accounting.price_usage(price(inp="0.0000001", out="0"), 1, 0) == 1

    def test_rounds_once_per_request_not_per_component(self):
        # 0.4 + 0.4 = 0.8 microdollar: one ceiling gives 1, two ceilings would give 2
        p = price(inp="0.0000004", out="0.0000004")
        assert accounting.price_usage(p, 1, 1) == 1

    def test_whole_microdollar_is_not_rounded_up(self):
        assert accounting.price_usage(price(inp="0.000001", out="0"), 1000, 0) == 1000

    def test_decimal_arithmetic_not_binary_floats(self):
        # float(0.00000007) * 100 * 1e6 is 7.000000000000001, whose ceiling is 8
        p = price(inp="0.00000007", out="0")
        assert accounting.price_usage(p, 100, 0) == 7
        # float(0.00000035) * 2900 * 1e6 ceilings to 1016; the exact amount is 1015
        p = price(inp="0.00000035", out="0")
        assert accounting.price_usage(p, 2900, 0) == 1015

    def test_output_only_and_input_only(self):
        assert accounting.price_usage(price(), 0, 10) == 20
        assert accounting.price_usage(price(), 10, 0) == 10

    def test_large_counts_stay_exact(self):
        p = price(inp="0.00000007", out="0.00000035")
        # 0.01835008 + 0.0114688 = 0.02981888 USD = 29818.88 microdollars, rounded up
        assert accounting.price_usage(p, 262144, 32768) == 29819


# --------------------------------------------------------------------------
# summarize_ledger
# --------------------------------------------------------------------------

class TestSummarizeLedger:
    def test_empty(self):
        assert accounting.summarize_ledger([]) == (0, 0)

    def test_sums_known_and_unknown_separately(self):
        calls = [
            {"reservation": 1, "status": "ok", "reserved_microusd": 1200,
             "known_microusd": 400, "unknown_microusd": 0},
            {"reservation": 2, "status": "http_error", "reserved_microusd": 1200,
             "known_microusd": 0, "unknown_microusd": 1200},
            {"reservation": 3, "status": "ok", "reserved_microusd": 1200,
             "known_microusd": 250, "unknown_microusd": 0},
        ]
        assert accounting.summarize_ledger(calls) == (650, 1200)

    def test_returns_integers(self):
        known, unknown = accounting.summarize_ledger([
            {"reservation": 1, "status": "ok", "reserved_microusd": 10,
             "known_microusd": 7, "unknown_microusd": 0}])
        assert type(known) is int and type(unknown) is int


# --------------------------------------------------------------------------
# SpendGuard
# --------------------------------------------------------------------------

class TestSpendGuardBasics:
    def test_starts_with_the_full_limit_available(self):
        g = guard(5000)
        assert g.available() == 5000
        assert g.totals() == (0, 0)

    def test_reserve_returns_unique_positive_integers(self):
        g = guard(100000)
        numbers = [g.reserve("d", 10) for _ in range(20)]
        assert len(set(numbers)) == 20
        assert all(type(n) is int and n > 0 for n in numbers)

    def test_reserve_reduces_available_immediately(self):
        g = guard(5000)
        g.reserve("d", 1200)
        assert g.available() == 3800

    def test_exact_fit_is_admitted(self):
        g = guard(1200)
        g.reserve("d", 1200)
        assert g.available() == 0

    def test_one_microdollar_over_is_refused_with_budget_exhausted(self):
        g = guard(1200)
        with pytest.raises(contracts.BloomError) as e:
            g.reserve("d", 1201)
        assert code_of(e) == "budget_exhausted"
        assert str(e.value) == "budget_exhausted"
        assert g.available() == 1200
        assert g.totals() == (0, 0)

    def test_refused_request_does_not_reach_the_checkpoint(self):
        calls = []
        g = guard(1000, lambda: calls.append(1))
        with pytest.raises(contracts.BloomError):
            g.reserve("d", 1001)
        assert calls == []

    def test_admitted_request_reaches_the_checkpoint_before_returning(self):
        calls = []
        g = guard(1000, lambda: calls.append(1))
        g.reserve("d", 10)
        assert len(calls) >= 1

    def test_failed_checkpoint_prevents_admission(self):
        def broken():
            raise RuntimeError("disk full")
        g = guard(1000, broken)
        with pytest.raises(Exception):
            g.reserve("d", 10)
        assert g.available() == 1000
        assert g.totals() == (0, 0)

    def test_settle_below_reservation_releases_the_difference(self):
        g = guard(5000)
        r = g.reserve("d", 1200)
        g.settle(r, 400)
        assert g.totals() == (400, 0)
        assert g.available() == 4600

    def test_settle_at_exactly_the_reservation(self):
        g = guard(5000)
        r = g.reserve("d", 1200)
        g.settle(r, 1200)
        assert g.totals() == (1200, 0)
        assert g.available() == 3800

    def test_settle_none_keeps_the_whole_reservation_as_unknown(self):
        g = guard(5000)
        r = g.reserve("d", 1200)
        g.settle(r, None)
        assert g.totals() == (0, 1200)
        assert g.available() == 3800

    def test_settle_zero_is_a_known_zero_charge(self):
        g = guard(5000)
        r = g.reserve("d", 1200)
        g.settle(r, 0)
        assert g.totals() == (0, 0)
        assert g.available() == 5000

    def test_charge_above_reservation_is_an_accounting_error(self):
        g = guard(5000)
        r = g.reserve("d", 1200)
        with pytest.raises(contracts.BloomError) as e:
            g.settle(r, 1201)
        assert code_of(e) == "accounting_error"

    def test_unknown_reservation_blocks_later_requests_that_would_not_fit(self):
        g = guard(2000)
        r = g.reserve("d", 1200)
        g.settle(r, None)            # failed call: reservation is kept
        with pytest.raises(contracts.BloomError) as e:
            g.reserve("d", 1200)     # 1200 + 1200 > 2000
        assert code_of(e) == "budget_exhausted"
        g.reserve("d", 800)          # 1200 + 800 == 2000 fits

    def test_known_charges_block_later_requests_that_would_not_fit(self):
        g = guard(2000)
        r = g.reserve("d", 1200)
        g.settle(r, 1200)
        with pytest.raises(contracts.BloomError):
            g.reserve("d", 801)
        g.reserve("d", 800)

    def test_active_reservation_blocks_a_concurrent_request(self):
        g = guard(2000)
        g.reserve("d", 1200)         # still in flight
        with pytest.raises(contracts.BloomError):
            g.reserve("d", 1200)

    def test_totals_are_integers(self):
        g = guard(5000)
        g.settle(g.reserve("d", 100), 50)
        known, unknown = g.totals()
        assert type(known) is int and type(unknown) is int
        assert type(g.available()) is int


class TestSpendGuardInvariant:
    def test_random_sequence_never_exceeds_the_cap(self):
        rng = random.Random(20261220)
        limit = 50_000
        g = guard(limit)
        active = {}
        known = unknown = 0
        for _ in range(2000):
            op = rng.random()
            if op < 0.5 or not active:
                want = rng.randint(1, 9000)
                headroom = limit - known - unknown - sum(active.values())
                if want <= headroom:
                    r = g.reserve("d", want)
                    active[r] = want
                else:
                    with pytest.raises(contracts.BloomError) as e:
                        g.reserve("d", want)
                    assert code_of(e) == "budget_exhausted"
            else:
                r = rng.choice(sorted(active))
                reserved = active.pop(r)
                kind = rng.random()
                if kind < 0.3:
                    g.settle(r, None)
                    unknown += reserved
                else:
                    actual = rng.randint(0, reserved)
                    g.settle(r, actual)
                    known += actual
            assert g.totals() == (known, unknown)
            assert g.available() == limit - known - unknown - sum(active.values())
            assert g.available() >= 0

    def test_concurrent_reservations_never_overshoot(self):
        g = guard(10_000)
        admitted, refused = [], []
        lock = threading.Lock()
        barrier = threading.Barrier(50)

        def worker():
            barrier.wait()
            try:
                n = g.reserve("d", 1000)
                with lock:
                    admitted.append(n)
            except contracts.BloomError as exc:
                with lock:
                    refused.append(exc.code)

        threads = [threading.Thread(target=worker) for _ in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert len(admitted) == 10
        assert refused == ["budget_exhausted"] * 40
        assert len(set(admitted)) == 10
        assert g.available() == 0


class TestSharedCapAcrossProviders:
    def test_per_arm_totals_and_overall_totals(self):
        g = guard(3_000_000)
        r1 = g.reserve("d", 1_000_000)
        g.settle(r1, 900_000)
        r2 = g.reserve("d", 500_000)
        g.settle(r2, None)
        assert g.totals("d") == (900_000, 500_000)
        assert g.totals("c") == (0, 0)
        assert g.totals() == (900_000, 500_000)

    def test_claude_draws_on_what_darkbloom_left_after_a_handoff(self):
        cap = 3_000_000
        g = guard(cap)
        r1 = g.reserve("d", 1_200_000)
        g.settle(r1, 1_000_000)       # known
        r2 = g.reserve("d", 500_000)
        g.settle(r2, None)            # failed call: reservation kept
        left = g.available()
        assert left == cap - 1_000_000 - 500_000

        budget, maximum = limits.claude_allowance(left)
        assert 0 < budget <= maximum <= left
        r3 = g.reserve("c", maximum)
        assert g.available() == left - maximum
        # nothing bigger than the remainder can start on either side
        with pytest.raises(contracts.BloomError) as e:
            g.reserve("c", g.available() + 1)
        assert code_of(e) == "budget_exhausted"
        with pytest.raises(contracts.BloomError) as e:
            g.reserve("d", g.available() + 1)
        assert code_of(e) == "budget_exhausted"

        g.settle(r3, maximum // 2)
        known, unknown = g.totals()
        assert known + unknown <= cap
        assert g.totals("d") == (1_000_000, 500_000)
        assert g.totals("c") == (maximum // 2, 0)

    def test_darkbloom_cannot_spend_what_claude_session_holds(self):
        g = guard(1_000_000)
        g.reserve("c", 900_000)
        with pytest.raises(contracts.BloomError) as e:
            g.reserve("d", 200_000)
        assert code_of(e) == "budget_exhausted"
        g.reserve("d", 100_000)

    def test_claude_session_is_refused_when_remaining_budget_is_below_any_allowance(self):
        with pytest.raises(contracts.BloomError) as e:
            limits.claude_allowance(1)
        assert code_of(e) in ("budget_exhausted", "spend_unavailable")

    def test_claude_allowance_of_nothing_is_refused(self):
        with pytest.raises(contracts.BloomError) as e:
            limits.claude_allowance(0)
        assert code_of(e) in ("budget_exhausted", "spend_unavailable")
