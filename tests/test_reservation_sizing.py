"""Ruling 61: a Darkbloom request reserves money by the request, not by the model.

    reservation = price_usage(price, min(price.context_tokens, len(upstream body bytes)),
                              clamped max_tokens)

The harness (scripted loopback upstream, SpendGuard, bridge) is the one in test_bridge.py.
Expected figures are computed in each test from the exact bytes the scripted server received.
"""
import json
from decimal import Decimal

import pytest

from .test_bridge import (  # noqa: F401  (make_env is a pytest fixture)
    GOOD, Hang, RealClock, Reply, anth, contracts, make_env, make_price, post, upstream_bytes,
    _accounting)


def expected(price, data):
    sent = json.loads(data)
    return _accounting.price_usage(price, min(price.context_tokens, len(data)), sent["max_tokens"])


def spy_on_reservations(env):
    """Record every amount the bridge asks the guard to reserve."""
    asked = []
    real = env.guard.reserve

    def reserve(arm, maximum):
        asked.append(maximum)
        return real(arm, maximum)

    env.guard.reserve = reserve
    return asked


NO_USAGE = {"choices": GOOD["choices"]}  # the reservation then stays as unknown spend


def test_small_body_reserves_its_own_byte_count_not_the_context(make_env):
    price = make_price(context_tokens=1000, max_output_tokens=500)
    env = make_env([Reply(200, NO_USAGE)], price=price)
    asked = spy_on_reservations(env)
    post(env, anth(max_tokens=100))
    data = env.stub.requests[0]["body"]
    assert len(data) < price.context_tokens
    assert asked == [_accounting.price_usage(price, len(data), 100)]
    assert asked == [expected(price, data)]
    assert env.guard.totals() == (0, asked[0])
    assert asked[0] < _accounting.price_usage(price, price.context_tokens, 100)


def test_body_longer_than_the_context_is_bounded_by_the_context(make_env):
    price = make_price(context_tokens=2000, max_output_tokens=500)
    env = make_env([Reply(200, NO_USAGE)], price=price)
    asked = spy_on_reservations(env)
    post(env, anth(max_tokens=100, messages=[{"role": "user", "content": "x" * 6000}]))
    data = env.stub.requests[0]["body"]
    sent_max = json.loads(data)["max_tokens"]
    assert len(data) > price.context_tokens
    assert asked == [_accounting.price_usage(price, price.context_tokens, sent_max)]
    assert asked != [_accounting.price_usage(price, len(data), sent_max)]
    assert env.guard.totals() == (0, asked[0])


def test_multibyte_body_is_counted_in_bytes_not_characters(make_env):
    price = make_price(context_tokens=20000, max_output_tokens=500)
    text = "\U0001F600\u65e5\u00e9" * 100  # 300 characters
    env = make_env([Reply(200, NO_USAGE)], price=price)
    asked = spy_on_reservations(env)
    post(env, anth(max_tokens=100, messages=[{"role": "user", "content": text}]))
    data = env.stub.requests[0]["body"]
    assert len(data) > 3 * len(text)  # several bytes per character on the wire
    assert len(data) < price.context_tokens
    assert asked == [_accounting.price_usage(price, len(data), 100)]
    # The bridge escapes non-ASCII as \\uXXXX, so the wire body is ASCII and its byte and character
    # counts coincide; the meaningful comparison is against the length of the original text.
    assert asked != [_accounting.price_usage(price, len(text), 100)]


def test_a_retry_reserves_by_its_own_body_again(make_env):
    price = make_price(context_tokens=1000, max_output_tokens=500)
    env = make_env([Reply(429, {"error": "slow"}), Reply(200, GOOD)], price=price)
    asked = spy_on_reservations(env)
    assert post(env)[0] == 200
    assert len(env.stub.requests) == 2
    first, second = (r["body"] for r in env.stub.requests)
    assert asked == [expected(price, first), expected(price, second)]
    assert len(asked) == 2 and asked[0] < _accounting.price_usage(price, price.context_tokens, 100)
    # the 429 keeps only its request-sized reservation; the retry settles at its usage
    assert env.guard.totals() == (100, asked[0])


def test_a_timed_out_request_leaves_only_its_request_sized_reservation_as_unknown(make_env):
    price = make_price(context_tokens=1000, max_output_tokens=500)
    env = make_env([Hang(8.0)], clock=RealClock(), deadline_in=1.0, price=price)
    post(env)
    data = env.stub.requests[0]["body"]
    want = expected(price, data)
    assert want < _accounting.price_usage(price, price.context_tokens, 100)
    assert env.guard.totals() == (0, want)
    row = env.handle.calls[0]
    assert row["status"] == "timeout"
    assert row["reserved_microusd"] == want and row["unknown_microusd"] == want
    assert row["known_microusd"] == 0


def test_a_charge_above_the_request_sized_reservation_still_sets_the_accounting_latch(make_env):
    price = make_price(context_tokens=1000, max_output_tokens=500)
    over = dict(GOOD, usage={"prompt_tokens": 300, "completion_tokens": 50})  # 400 microdollars
    env = make_env([Reply(200, over), Reply(200, GOOD)], price=price)
    post(env)
    data = env.stub.requests[0]["body"]
    assert _accounting.price_usage(price, 300, 50) > expected(price, data)
    assert env.handle.accounting_error is True
    assert post(env)[0] >= 400
    assert len(env.stub.requests) == 1  # nothing more goes upstream


def test_a_charge_inside_the_request_sized_reservation_sets_no_latch(make_env):
    price = make_price(context_tokens=1000, max_output_tokens=500)
    env = make_env([Reply(200, GOOD)], price=price)
    assert post(env)[0] == 200
    assert _accounting.price_usage(price, 60, 20) <= expected(price, env.stub.requests[0]["body"])
    assert env.handle.accounting_error is False


# ---- the real price of nvidia-nemotron-3.5-super

NEMOTRON = dict(model="nvidia-nemotron-3.5-super", input_usd_per_token=Decimal("0.00000006"),
                output_usd_per_token=Decimal("0.00000035"), context_tokens=262144,
                max_output_tokens=131072)


def anthropic_body_of_upstream_size(price, size, max_tokens):
    """An Anthropic body whose upstream translation is exactly `size` bytes."""
    def build(pad):
        return anth(model="m", max_tokens=max_tokens,
                    messages=[{"role": "user", "content": "x" * pad}])
    base = len(upstream_bytes(price, build(0)))
    body = build(size - base)
    assert len(upstream_bytes(price, body)) == size
    return body


def test_a_16000_byte_body_on_nemotron_reserves_under_3000_microdollars(make_env):
    price = contracts.Price(**NEMOTRON)
    body = anthropic_body_of_upstream_size(price, 16000, 4096)
    env = make_env([Reply(200, NO_USAGE)], price=price)
    asked = spy_on_reservations(env)
    post(env, body)
    data = env.stub.requests[0]["body"]
    assert len(data) == 16000 and json.loads(data)["max_tokens"] == 4096
    # 16000 * 0.00000006 + 4096 * 0.00000035 = 0.0023936 USD, rounded up
    assert asked == [_accounting.price_usage(price, 16000, 4096)] == [2394]
    assert asked[0] < 3000
    assert _accounting.price_usage(price, price.context_tokens, 4096) > 17000  # the old rule
    assert env.guard.totals() == (0, 2394)


def test_a_budget_that_covers_only_the_request_sized_reservation_sends_the_request(make_env):
    price = contracts.Price(**NEMOTRON)
    body = anthropic_body_of_upstream_size(price, 16000, 4096)
    env = make_env([Reply(200, NO_USAGE)], price=price, limit=3000)
    assert post(env, body)[0] == 200
    assert len(env.stub.requests) == 1
    assert env.handle.budget_denied is False


def test_a_budget_below_the_request_sized_reservation_denies_it(make_env):
    price = contracts.Price(**NEMOTRON)
    body = anthropic_body_of_upstream_size(price, 16000, 4096)
    env = make_env([Reply(200, NO_USAGE)], price=price, limit=2393)
    assert post(env, body)[0] >= 400
    assert env.stub.requests == []
    assert env.handle.budget_denied is True
