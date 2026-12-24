"""Regression tests for the five findings of the Opus review of the Claude relay (RULINGS 80).

Everything is offline: scripted loopback servers on 127.0.0.1 stand in for Anthropic.
The fake upstream, rig and helpers come from tests/test_claude_relay.py.
"""
import http.client
import json
import os
import sys
import time
from urllib.parse import urlparse

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests.test_claude_relay import (  # noqa: E402
    REAL_KEY, Reply, Rig, Upstream, credentials, jreply, make_workspace, message_json, private_home, relay_stub,
    relay, req, rig, runner, sse, sse_reply)

_ = (private_home, rig)  # fixtures, imported so pytest finds them


def _client(r):
    return http.client.HTTPConnection("127.0.0.1", r.port, timeout=30)


def _headers(r):
    return {"content-type": "application/json", "anthropic-version": "2023-06-01",
            "x-api-key": r.handle.client_key}


def _post(conn, r, path, body):
    conn.request("POST", path, body=json.dumps(body).encode(), headers=_headers(r))
    resp = conn.getresponse()
    data = resp.read()
    return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data


# ------------------------------------------------------------------ 1. malformed last delta

LAST_DELTA = b', "usage": {"output_tokens": 300}'
BREAKS = {
    "string_count": lambda b: b.replace(b'"output_tokens": 300', b'"output_tokens": "300"'),
    "negative": lambda b: b.replace(b'"output_tokens": 300', b'"output_tokens": -5'),
    "null": lambda b: b.replace(b'"output_tokens": 300', b'"output_tokens": null'),
    "usage_absent": lambda b: b.replace(LAST_DELTA, b""),
}


@pytest.mark.parametrize("kind", sorted(BREAKS))
def test_a_malformed_last_message_delta_makes_the_whole_stream_unknown(rig, kind):
    r = rig(10_000_000)
    good = sse(output_tokens=300)
    body = BREAKS[kind](good)
    assert body != good, "the probe did not alter the stream"
    r.up.default = lambda b: Reply(200, body, "text/event-stream")
    assert r.send().status == 200
    row = r.rows(1)[0]
    assert row["output_tokens"] is None, "settled on the early delta's 7 tokens"
    assert row["known_microusd"] == 0
    assert row["unknown_microusd"] == row["reserved_microusd"] > 0


# ------------------------------------------------------------------ 2. stop() and Connection: close


def test_a_request_on_an_open_keepalive_connection_after_stop_gets_529_and_is_not_forwarded(rig):
    r = rig(10_000_000)
    r.up.default = lambda b: jreply(200, message_json())
    conn = _client(r)
    status, _h, _d = _post(conn, r, "/v1/messages", req(stream=False))
    assert status == 200
    sent = len(r.up.everything())
    r.handle.stop()
    # Ruling 80: every reply closes its connection, and stop() closes the port (test_stop_closes_the_port),
    # so a request after stop() cannot reach the relay at all, kept-alive or not.
    try:
        status, hdrs, _d = _post(conn, r, "/v1/messages", req(stream=False))
    except (http.client.HTTPException, OSError):
        status, hdrs = None, {}
    finally:
        conn.close()
    assert status in (None, 529)
    if status == 529:
        assert hdrs.get("connection", "").lower() == "close"
    assert len(r.up.everything()) == sent, "the request reached the upstream after stop()"


def _every_reply(r):
    """One reply of each kind the relay can send: (label, status, headers)."""
    out = []
    r.up.set_count(2000)

    def one(label, method, path, body, key="client", expect=None):
        resp = r.request(method, path, body, key=key)
        out.append((label, resp.status, resp.headers))

    r.up.default = lambda b: jreply(200, message_json())
    one("json 200", "POST", "/v1/messages", req(stream=False))
    r.up.default = lambda b: sse_reply()
    one("stream 200", "POST", "/v1/messages", req())
    r.up.default = lambda b: jreply(429, {"type": "error"})
    one("upstream 429", "POST", "/v1/messages", req())
    one("count_tokens", "POST", "/v1/messages/count_tokens", req())
    one("bad key", "POST", "/v1/messages", req(), key="wrong")
    one("bad json", "POST", "/v1/messages", b"{not json")
    one("bad model", "POST", "/v1/messages", req(model="gpt-9"))
    one("unknown path", "POST", "/v1/other", req())
    one("GET", "GET", "/v1/messages", None)
    return out


def test_every_relay_reply_carries_connection_close(rig):
    r = rig(10_000_000)
    missing = [(label, status) for label, status, hdrs in _every_reply(r)
               if hdrs.get("connection", "").lower() != "close"]
    assert missing == []


# ------------------------------------------------------------------ 3. count_tokens after a latch


def test_count_tokens_after_accounting_error_gets_529_and_is_not_forwarded(rig):
    r = rig(10_000_000)
    r.up.set_count(10)
    r.up.default = lambda b: sse_reply(input_tokens=10, output_tokens=999999)
    r.send(req(max_tokens=2000))
    r.rows(1)
    assert r.handle.accounting_error
    before = len(r.up.everything())
    resp = r.post("/v1/messages/count_tokens", req())
    assert resp.status == 529
    assert len(r.up.everything()) == before, "count_tokens was forwarded after the latch"


def test_count_tokens_after_budget_denied_gets_529_and_is_not_forwarded(rig):
    r = rig(1_000)  # too small for even 1,024 output tokens
    r.up.set_count(10)
    r.send(req(max_tokens=2000))
    assert r.handle.budget_denied
    before = len(r.up.everything())
    resp = r.post("/v1/messages/count_tokens", req())
    assert resp.status == 529
    assert len(r.up.everything()) == before, "count_tokens was forwarded after the latch"


# ------------------------------------------------------------------ 4. latch before forwarding


def test_a_latch_set_between_reservation_and_forwarding_stops_the_send(rig):
    from bloomcall.limits import SpendGuard

    holder = {}

    class LatchingGuard(SpendGuard):
        def reserve(self, arm, maximum_microusd):
            number = SpendGuard.reserve(self, arm, maximum_microusd)
            holder["rig"].handle._state["accounting"] = True  # another request latched meanwhile
            return number

    r = Rig.__new__(Rig)
    r.up = Upstream()
    r.reserves = []
    r.guard = LatchingGuard(10_000_000, lambda: None)
    r.handle = relay.start_claude_relay(REAL_KEY, r.guard, time.monotonic() + 120,
                                        upstream=r.up.url)
    r.port = urlparse(r.handle.url).port
    holder["rig"] = r
    try:
        r.up.set_count(2000)
        resp = r.send()
        assert resp.status == 529
        assert r.up.msgs() == [], "the request was sent after the latch was set"
        assert r.guard.available() == 10_000_000, "the reservation was left held"
        assert r.guard.totals("c") == (0, 0), "the reservation was not settled at zero"
    finally:
        r.handle.stop()
        r.up.stop()


# ------------------------------------------------------------------ 5. duplicate keys


def test_a_body_with_duplicate_keys_is_forwarded_as_the_reserialised_priced_body(rig):
    r = rig(10_000_000)
    raw = (b'{"model":"claude-opus-5-5","max_tokens":128000,'
           b'"messages":[{"role":"user","content":"hi"}],"stream":true,"max_tokens":1024}')
    priced = json.loads(raw.decode("utf-8"))
    assert priced["max_tokens"] == 1024
    assert r.post("/v1/messages", raw).status == 200
    r.rows(1)
    sent = r.up.msgs()[0]
    assert sent.raw.count(b'"max_tokens"') == 1, "duplicate max_tokens key reached the upstream"
    assert b"128000" not in sent.raw
    assert sent.body["max_tokens"] == 1024
    assert sent.body == priced


# ------------------------------------------------------------------ 6. small model pins


def test_claude_agent_env_pins_the_small_models_to_haiku(tmp_path, private_home):
    env = runner._agent_env("c", make_workspace(tmp_path), credentials(), relay_stub())
    assert env.get("ANTHROPIC_SMALL_FAST_MODEL") == "claude-haiku-5-5"
    assert env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL") == "claude-haiku-5-5"
