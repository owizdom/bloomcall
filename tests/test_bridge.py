"""Track 3 acceptance tests: bloomcall/bridge.py and bloomcall/leak.py.

Spec 0009 sections 4 and 5 (AT25, AT26, AT27, AT30), draft 1 sections 4.3, 4.9 and
4.10, draft 2 part A. The bridge is the Experiment 2 bridge moved in; the cases of
hearth/exp2/test_bridge.py are ported to the new seam:

    fetch_price(model, key, timeout, *, base_url=...) -> Price
    start_bridge(key, price, spend, deadline, clock, *, base_url=..., sleep=...,
                 ping_after=..., ping_every=...) -> BridgeHandle(url, client_key, stop())

Everything is offline: a scripted loopback HTTP server stands in for Darkbloom.
"""
import http.client
import http.server
import inspect
import json
import logging
import os
import sys
import threading
import time
import traceback
from decimal import Decimal
from urllib.parse import urlparse

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "provider")

class _Lazy(object):
    """Import on first attribute access, so a missing module fails the test, not collection."""

    def __init__(self, name):
        self._name = name

    def __getattr__(self, attr):
        import importlib
        return getattr(importlib.import_module(self._name), attr)

bridge = _Lazy("bloomcall.bridge")
leak = _Lazy("bloomcall.leak")
limits = _Lazy("bloomcall.limits")
contracts = _Lazy("bloomcall.contracts")
_accounting = _Lazy("bloomcall.accounting")


def fixture(name):
    with open(os.path.join(FIXTURES, name)) as fh:
        return json.load(fh)


DARK_KEY = "sk-dark-SENTINEL-7f3a9c1e5b4d"
ANTHROPIC_SENTINEL = "sk-ant-SENTINEL-2d8e4b6a90c1"

# Ruling 61: a request reserves price_usage(price, min(context_tokens, upstream body bytes),
# clamped max_tokens). RESERVED, below, is that figure for the default anth() request on this
# model, computed from the exact upstream body the bridge builds for it.
GOOD = {"id": "c1", "choices": [{"message": {"role": "assistant", "content": "ok"},
                                 "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 60, "completion_tokens": 20}}
GOOD_CHARGE = 100  # 60 * 0.000001 + 20 * 0.000002 = 0.0001 USD, below the request-sized reservation


def make_price(**kw):
    args = dict(model="dark-model", input_usd_per_token=Decimal("0.000001"),
                output_usd_per_token=Decimal("0.000002"), context_tokens=1000,
                max_output_tokens=500)
    args.update(kw)
    return contracts.Price(**args)


def openai_resp(content=None, tool_calls=None, finish="stop", usage=None, **extra_msg):
    msg = {"role": "assistant", "content": content}
    if tool_calls is not None:
        msg["tool_calls"] = tool_calls
    msg.update(extra_msg)
    return {"id": "chatcmpl-1",
            "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
            "usage": usage if usage is not None else {"prompt_tokens": 11, "completion_tokens": 7}}


def tcall(name, args, call_id="call_1"):
    c = {"type": "function", "function": {"name": name, "arguments": args}}
    if call_id is not None:
        c["id"] = call_id
    return c


def parse_sse(raw):
    events = []
    for chunk in raw.decode("utf-8").split("\n\n"):
        if not chunk.strip():
            continue
        name, data = None, None
        for line in chunk.split("\n"):
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        events.append((name, data))
    return events


def text_of_events(events):
    return "".join(d["delta"]["text"] for n, d in events
                   if n == "content_block_delta" and d["delta"]["type"] == "text_delta")


# --------------------------------------------------------------------------
# pure functions carried over from exp2/bridge.py
# --------------------------------------------------------------------------

class TestRejectServerTools:
    def test_web_search_type_rejected(self):
        err = bridge.reject_server_tools(
            {"tools": [{"type": "web_search_20250305", "name": "web_search"}]})
        assert isinstance(err, str) and err

    def test_plain_tools_pass(self):
        body = {"tools": [{"name": "Read", "description": "d", "input_schema": {"type": "object"}}]}
        assert bridge.reject_server_tools(body) is None

    def test_custom_type_passes(self):
        assert bridge.reject_server_tools(
            {"tools": [{"type": "custom", "name": "Read", "input_schema": {}}]}) is None

    def test_no_tools_key_passes(self):
        assert bridge.reject_server_tools({"messages": []}) is None

    def test_one_server_tool_among_plain_rejected(self):
        body = {"tools": [{"name": "Read", "input_schema": {}},
                          {"type": "web_search_20250305", "name": "web_search"}]}
        assert isinstance(bridge.reject_server_tools(body), str)


class TestClampMaxTokens:
    def body(self, **kw):
        b = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
        b.update(kw)
        return b

    def test_requested_above_max_out_is_clamped(self):
        assert bridge.clamp_max_tokens(self.body(max_tokens=64000), 262144, 32768)["max_tokens"] == 32768

    def test_requested_below_max_out_kept(self):
        assert bridge.clamp_max_tokens(self.body(max_tokens=100), 262144, 32768)["max_tokens"] == 100

    def test_missing_uses_max_out(self):
        assert bridge.clamp_max_tokens(self.body(), 262144, 32768)["max_tokens"] == 32768

    def test_huge_prompt_shrinks_below_requested(self):
        b = self.body(max_tokens=5000)
        b["messages"] = [{"role": "user", "content": "x" * 15000}]
        b["tools"] = []
        room = 8000 - len(json.dumps(b["messages"] + b["tools"])) // 3
        assert 1 < room < 5000
        assert bridge.clamp_max_tokens(b, 8000, 32768)["max_tokens"] == room

    def test_tools_count_toward_prompt(self):
        b = self.body(max_tokens=5000)
        b["messages"] = [{"role": "user", "content": "x" * 3000}]
        b["tools"] = [{"type": "function", "function": {"name": "t", "parameters": {"d": "y" * 6000}}}]
        room = 7000 - len(json.dumps(b["messages"] + b["tools"])) // 3
        assert 1 < room < 5000
        assert bridge.clamp_max_tokens(b, 7000, 32768)["max_tokens"] == room

    def test_never_below_one(self):
        b = self.body(max_tokens=5000)
        b["messages"] = [{"role": "user", "content": "x" * 9000}]
        assert bridge.clamp_max_tokens(b, 100, 32768)["max_tokens"] == 1

    def test_other_keys_preserved(self):
        b = self.body(max_tokens=10, temperature=0.5)
        out = bridge.clamp_max_tokens(b, 262144, 32768)
        assert out["model"] == "m"
        assert out["messages"] == b["messages"]
        assert out["temperature"] == 0.5


class TestOpenAIToAnthropic:
    def conv(self, resp):
        return bridge.openai_to_anthropic(resp, "claude-opus-5-5", "msg_test_1")

    def test_text_only(self):
        m = self.conv(openai_resp("hello there"))
        assert m["id"] == "msg_test_1"
        assert m["type"] == "message"
        assert m["role"] == "assistant"
        assert m["model"] == "claude-opus-5-5"
        assert m["content"] == [{"type": "text", "text": "hello there"}]
        assert m["stop_reason"] == "end_turn"
        assert m["stop_sequence"] is None
        assert m["usage"] == {"input_tokens": 11, "output_tokens": 7,
                              "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}

    def test_single_tool_call(self):
        m = self.conv(openai_resp(None, [tcall("Read", '{"path": "a.py"}', "call_abc")], "tool_calls"))
        assert m["content"] == [{"type": "tool_use", "id": "call_abc", "name": "Read",
                                 "input": {"path": "a.py"}}]
        assert m["stop_reason"] == "tool_use"

    def test_text_then_tool_call_order(self):
        m = self.conv(openai_resp("let me look", [tcall("Read", "{}")], "tool_calls"))
        assert [b["type"] for b in m["content"]] == ["text", "tool_use"]
        assert m["content"][0]["text"] == "let me look"

    def test_two_parallel_tool_calls(self):
        calls = [tcall("Read", '{"p": 1}', "call_1"), tcall("Bash", '{"cmd": "ls"}', "call_2")]
        m = self.conv(openai_resp(None, calls, "tool_calls"))
        assert [b["type"] for b in m["content"]] == ["tool_use", "tool_use"]
        assert [b["id"] for b in m["content"]] == ["call_1", "call_2"]
        assert [b["name"] for b in m["content"]] == ["Read", "Bash"]
        assert m["content"][1]["input"] == {"cmd": "ls"}
        assert m["stop_reason"] == "tool_use"

    def test_generated_ids_when_missing(self):
        m = self.conv(openai_resp(None, [tcall("Read", "{}", None), tcall("Bash", "{}", None)],
                                  "tool_calls"))
        ids = [b["id"] for b in m["content"]]
        assert all(i.startswith("toolu_bridge_") for i in ids)
        assert len(set(ids)) == 2

    def test_invalid_json_arguments(self):
        m = self.conv(openai_resp(None, [tcall("Read", "{not json")], "tool_calls"))
        assert m["content"][0]["input"] == {"_raw_arguments": "{not json"}
        assert m["stop_reason"] == "tool_use"

    def test_non_object_json_arguments(self):
        m = self.conv(openai_resp(None, [tcall("Read", "[1, 2]")], "tool_calls"))
        assert m["content"][0]["input"] == {"_raw_arguments": "[1, 2]"}

    def test_finish_length_is_max_tokens(self):
        assert self.conv(openai_resp("cut off", finish="length"))["stop_reason"] == "max_tokens"

    def test_tool_use_wins_over_length(self):
        assert self.conv(openai_resp(None, [tcall("Read", "{}")], "length"))["stop_reason"] == "tool_use"

    def test_empty_reply_is_one_empty_text_block(self):
        for content in (None, "", "  \n "):
            m = self.conv(openai_resp(content))
            assert m["content"] == [{"type": "text", "text": ""}], repr(content)
            assert m["stop_reason"] == "end_turn"

    def test_blank_text_with_tool_call_has_no_text_block(self):
        m = self.conv(openai_resp("  ", [tcall("Read", "{}")], "tool_calls"))
        assert [b["type"] for b in m["content"]] == ["tool_use"]

    def test_reasoning_content_dropped(self):
        m = self.conv(openai_resp("answer", reasoning_content="SECRET-THOUGHTS"))
        assert "SECRET-THOUGHTS" not in json.dumps(m)
        assert m["content"] == [{"type": "text", "text": "answer"}]

    def test_dict_arguments_kept_unchanged(self):
        args = {"path": "a.py", "n": [1, {"k": "v"}]}
        m = self.conv(openai_resp(None, [tcall("Read", args)], "tool_calls"))
        assert m["content"][0]["input"] == args
        assert m["stop_reason"] == "tool_use"

    def test_generated_ids_unique_across_messages(self):
        def calls():
            return [tcall("Read", "{}", None), tcall("Bash", "{}", None)]
        m1 = bridge.openai_to_anthropic(openai_resp(None, calls(), "tool_calls"), "m", "msg_A")
        m2 = bridge.openai_to_anthropic(openai_resp(None, calls(), "tool_calls"), "m", "msg_B")
        ids = [b["id"] for b in m1["content"] + m2["content"]]
        assert all(i.startswith("toolu_bridge_") for i in ids)
        assert len(set(ids)) == 4


class TestSseBytes:
    def msg(self, content, stop="end_turn", out=7):
        return {"id": "msg_1", "type": "message", "role": "assistant", "model": "m",
                "content": content, "stop_reason": stop, "stop_sequence": None,
                "usage": {"input_tokens": 11, "output_tokens": out,
                          "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}

    def test_text_event_order_and_reassembly(self):
        events = parse_sse(bridge.sse_bytes(self.msg([{"type": "text", "text": "hello world"}])))
        assert [n for n, _ in events] == ["message_start", "content_block_start",
                                          "content_block_delta", "content_block_stop",
                                          "message_delta", "message_stop"]
        for n, d in events:
            assert d["type"] == n
        start = events[0][1]["message"]
        assert start["content"] == []
        assert start["usage"]["output_tokens"] == 0
        assert start["id"] == "msg_1"
        assert events[1][1]["content_block"]["type"] == "text"
        assert events[2][1]["delta"] == {"type": "text_delta", "text": "hello world"}
        assert events[4][1]["delta"]["stop_reason"] == "end_turn"
        assert events[4][1]["usage"]["output_tokens"] == 7

    def test_tool_use_and_text_blocks(self):
        inp = {"path": "a/b.py", "n": [1, 2, {"k": "v"}]}
        content = [{"type": "text", "text": "looking"},
                   {"type": "tool_use", "id": "call_9", "name": "Read", "input": inp}]
        events = parse_sse(bridge.sse_bytes(self.msg(content, stop="tool_use", out=33)))
        assert [n for n, _ in events] == [
            "message_start", "content_block_start", "content_block_delta", "content_block_stop",
            "content_block_start", "content_block_delta", "content_block_stop",
            "message_delta", "message_stop"]
        assert text_of_events(events) == "looking"
        starts = [d for n, d in events if n == "content_block_start"]
        assert [s["index"] for s in starts] == [0, 1]
        assert starts[1]["content_block"]["id"] == "call_9"
        assert starts[1]["content_block"]["name"] == "Read"
        parts = [d for n, d in events
                 if n == "content_block_delta" and d["delta"]["type"] == "input_json_delta"]
        assert parts and all(p["index"] == 1 for p in parts)
        assert json.loads("".join(p["delta"]["partial_json"] for p in parts)) == inp
        assert events[-2][1]["delta"]["stop_reason"] == "tool_use"
        assert events[-2][1]["usage"]["output_tokens"] == 33

    def test_two_tool_blocks_indexes(self):
        content = [{"type": "tool_use", "id": "a", "name": "X", "input": {}},
                   {"type": "tool_use", "id": "b", "name": "Y", "input": {"q": 1}}]
        events = parse_sse(bridge.sse_bytes(self.msg(content, stop="tool_use")))
        assert [d["index"] for n, d in events if n == "content_block_stop"] == [0, 1]
        assert events[0][0] == "message_start"
        assert events[-1][0] == "message_stop"


class TestToOpenAIInlined:
    def test_bridge_no_longer_imports_shadow(self):
        import importlib
        src = inspect.getsource(importlib.import_module("bloomcall.bridge"))
        assert "from shadow" not in src
        assert "import shadow" not in src
        assert callable(bridge.to_openai)

    def test_system_string_and_list(self):
        out = bridge.to_openai({"system": "be brief", "messages": []}, "m")
        assert out["messages"] == [{"role": "system", "content": "be brief"}]
        out = bridge.to_openai({"system": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
                                "messages": []}, "m")
        assert out["messages"] == [{"role": "system", "content": "a\n\nb"}]

    def test_tool_use_and_tool_result_round_trip(self):
        body = {"model": "x", "max_tokens": 50, "messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "reading"},
                {"type": "tool_use", "id": "t1", "name": "Read", "input": {"p": "a"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "file body"}]}],
            "tools": [{"name": "Read", "description": "d", "input_schema": {"type": "object"}}]}
        out = bridge.to_openai(body, "dark-model")
        assert out["model"] == "dark-model"
        assert out["max_tokens"] == 50
        assert out["messages"][1]["tool_calls"][0]["function"] == {
            "name": "Read", "arguments": json.dumps({"p": "a"})}
        assert out["messages"][2] == {"role": "tool", "tool_call_id": "t1", "content": "file body"}
        assert out["tools"] == [{"type": "function", "function": {
            "name": "Read", "description": "d", "parameters": {"type": "object"}}}]


# --------------------------------------------------------------------------
# leak.py (AT27)
# --------------------------------------------------------------------------

class TestLeakDetector:
    def content(self, name):
        return fixture(name)["choices"][0]["message"]["content"]

    def test_real_leaked_harmony_string_is_flagged(self):
        text = self.content("harmony_leak_response.json")
        assert "to=functions.read" in text and "<|constrain|>" in text  # fixture sanity
        assert leak.leaks_tool_markup(text) is True

    @pytest.mark.parametrize("text", [
        '<tool_call>{"name": "read", "arguments": {"path": "a.py"}}</tool_call>',
        'I will read it now.\n<tool_call>\n{"name": "shell", "arguments": {"cmd": "ls"}}\n</tool_call>',
        '<function=read><parameter=path>src/api.py</parameter></function>',
        'to=functions.shell<|constrain|>json<|message|>{"cmd":"pytest -q"}',
        '<|channel|>commentary to=functions.edit <|constrain|>json<|message|>{"path":"a.py"}',
    ])
    def test_tool_call_markup_is_flagged(self, text):
        assert leak.leaks_tool_markup(text) is True

    @pytest.mark.parametrize("name", ["prose_response.json", "prose_mentions_tokens_response.json"])
    def test_ordinary_prose_is_not_flagged(self, name):
        assert leak.leaks_tool_markup(self.content(name)) is False

    @pytest.mark.parametrize("text", [
        "",
        "Done. The tests pass.",
        "I renamed the function and updated every call site in src/ and tests/.",
        "The agent's tool_call field was empty, so I read the file by hand and fixed the typo.",
        "Use functions.read from the helper module; the channel and message arguments are strings.",
    ])
    def test_plain_sentences_are_not_flagged(self, text):
        assert leak.leaks_tool_markup(text) is False

    def test_returns_a_bool(self):
        assert leak.leaks_tool_markup("hello") is False


# --------------------------------------------------------------------------
# scripted loopback upstream and clocks
# --------------------------------------------------------------------------

class Reply(object):
    def __init__(self, status, body, headers=None, delay=0.0):
        self.status, self.body, self.headers, self.delay = status, body, headers, delay


class Hang(object):
    """Accept the request, send nothing, drop the connection after `seconds`."""

    def __init__(self, seconds=3.0):
        self.seconds = seconds


class Stub(object):
    """OpenAI-compatible server. script entries are used in order; the last one repeats.
    GET .../models answers `models` (fixtures/provider/models.json by default)."""

    def __init__(self, script, models=None):
        self.script = script
        self.models = models if models is not None else fixture("models.json")
        self.requests = []
        self.gets = []
        self.release = threading.Event()
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def respond(self, entry):
                if isinstance(entry, Hang):
                    outer.release.wait(entry.seconds)
                    self.close_connection = True
                    return
                if entry.delay:
                    time.sleep(entry.delay)
                data = entry.body if isinstance(entry.body, bytes) else json.dumps(entry.body).encode()
                try:
                    self.send_response(entry.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    for k, v in (entry.headers or {}).items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self):
                outer.gets.append({"path": self.path, "headers": dict(self.headers.items())})
                m = outer.models
                self.respond(m if isinstance(m, (Reply, Hang)) else Reply(200, m))

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                outer.requests.append({"path": self.path, "headers": dict(self.headers.items()),
                                       "body": raw})
                i = min(len(outer.requests) - 1, len(outer.script) - 1)
                self.respond(outer.script[i])

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True).start()

    @property
    def base_url(self):
        return "http://127.0.0.1:%d/v1" % self.port

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


class FakeClock(object):
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class RealClock(object):
    def __call__(self):
        return time.monotonic()

    def advance(self, seconds):
        pass


class StagedClock(object):
    """Reports 0.5 s left until 0.3 s of real time have passed, then 60 s left. A request
    that hangs therefore times out after 0.5 s, and a retry then fits inside the deadline."""
    DEADLINE = 1000.0

    def __init__(self):
        self.t0 = time.monotonic()

    def __call__(self):
        left = 0.5 if time.monotonic() - self.t0 < 0.3 else 60.0
        return self.DEADLINE - left

    def advance(self, seconds):
        pass


class Env(object):
    pass


@pytest.fixture
def make_env():
    cleanups = []

    def make(script, limit=1_000_000, clock=None, deadline_in=1000.0, price=None, models=None,
             **bridge_kw):
        env = Env()
        env.stub = Stub(script, models)
        cleanups.append(env.stub.close)
        env.clock = clock if clock is not None else FakeClock()
        env.limit = limit
        env.price = price or make_price()
        env.sleeps = []
        env.checkpoints = []  # upstream request count seen at each checkpoint

        def checkpoint():
            env.checkpoints.append(len(env.stub.requests))

        def sleep(seconds):
            env.sleeps.append(seconds)
            env.clock.advance(seconds)

        env.guard = limits.SpendGuard(limit, checkpoint)
        deadline = env.clock() + deadline_in
        env.handle = bridge.start_bridge(
            DARK_KEY, env.price, env.guard, deadline, env.clock,
            base_url=env.stub.base_url, sleep=sleep, **bridge_kw)
        cleanups.append(env.handle.stop)
        parsed = urlparse(env.handle.url)
        env.host, env.port = parsed.hostname, parsed.port
        return env

    yield make
    for fn in reversed(cleanups):
        try:
            fn()
        except Exception:
            pass


def anth(**kw):
    b = {"model": "claude-opus-5-5", "max_tokens": 100,
         "messages": [{"role": "user", "content": "hi"}]}
    b.update(kw)
    return b


def upstream_bytes(price, anthropic_body):
    """The exact bytes the bridge sends upstream for this Anthropic body."""
    max_out = min(price.max_output_tokens, 32768)
    openai_body = bridge.clamp_max_tokens(bridge.to_openai(anthropic_body, price.model),
                                          price.context_tokens, max_out)
    return json.dumps(openai_body).encode("utf-8")


def reserved_for_bytes(price, data):
    """Ruling 61, computed from the bytes sent: min(context, len(bytes)) in, clamped max_tokens out."""
    sent = json.loads(data)
    return _accounting.price_usage(price, min(price.context_tokens, len(data)), sent["max_tokens"])


def reserved_for(price, anthropic_body):
    return reserved_for_bytes(price, upstream_bytes(price, anthropic_body))


def reserved_of(env, index=0):
    """Reservation of the index-th upstream request the scripted server actually received."""
    return reserved_for_bytes(env.price, env.stub.requests[index]["body"])


RESERVED = reserved_for(make_price(), {"model": "claude-opus-5-5", "max_tokens": 100,
                                       "messages": [{"role": "user", "content": "hi"}]})


def leak_fixture():
    """The leaked-markup reply, billed at GOOD's usage so the charge stays inside the
    request-sized reservation (ruling 61); an over-reservation charge would latch instead."""
    resp = fixture("harmony_leak_response.json")
    resp["usage"] = dict(GOOD["usage"])
    return resp


def billed_like_good(name):
    """A reply fixture billed at GOOD's usage, so its charge stays inside the request-sized
    reservation (ruling 61) and the test exercises what it is about, not the over-charge latch."""
    resp = fixture(name)
    resp["usage"] = dict(GOOD["usage"])
    return resp


def post(env, body=None, path="/v1/messages", raw=None, headers=None, authed=True, timeout=20):
    conn = http.client.HTTPConnection(env.host, env.port, timeout=timeout)
    try:
        data = raw if raw is not None else json.dumps(body if body is not None else anth()).encode()
        hdrs = {"Content-Type": "application/json"}
        if authed:
            hdrs["x-api-key"] = env.handle.client_key
        hdrs.update(headers or {})
        conn.request("POST", path, body=data, headers=hdrs)
        r = conn.getresponse()
        return r.status, r.getheader("Content-Type") or "", r.read(), dict(r.getheaders())
    finally:
        conn.close()


def get(env, path):
    conn = http.client.HTTPConnection(env.host, env.port, timeout=10)
    try:
        conn.request("GET", path, headers={"x-api-key": env.handle.client_key})
        r = conn.getresponse()
        return r.status, r.read()
    finally:
        conn.close()


def assert_overloaded(status, raw):
    assert status == 529
    err = json.loads(raw)
    assert err["type"] == "error"
    assert err["error"]["type"] == "overloaded_error"


# --------------------------------------------------------------------------
# fetch_price
# --------------------------------------------------------------------------

class TestFetchPrice:
    def fetch(self, stub, model="dark-model", key=DARK_KEY, timeout=5.0):
        return bridge.fetch_price(model, key, timeout, base_url=stub.base_url)

    def test_reads_the_selected_models_price_and_limits(self, request):
        s = Stub([Reply(200, GOOD)])
        request.addfinalizer(s.close)
        p = self.fetch(s)
        assert p.model == "dark-model"
        assert p.input_usd_per_token == Decimal("0.00000007")
        assert p.output_usd_per_token == Decimal("0.00000035")
        assert isinstance(p.input_usd_per_token, Decimal)
        assert isinstance(p.output_usd_per_token, Decimal)
        assert p.context_tokens == 262144
        assert p.max_output_tokens == 32768

    def test_asks_the_models_endpoint_with_the_bearer_key(self, request):
        s = Stub([Reply(200, GOOD)])
        request.addfinalizer(s.close)
        self.fetch(s)
        assert len(s.gets) == 1
        assert s.gets[0]["path"].split("?")[0].endswith("/models")
        auth = [v for k, v in s.gets[0]["headers"].items() if k.lower() == "authorization"]
        assert auth == ["Bearer " + DARK_KEY]

    def test_other_models_price_is_never_substituted(self, request):
        s = Stub([Reply(200, GOOD)])
        request.addfinalizer(s.close)
        p = self.fetch(s, model="other-model")
        assert p.model == "other-model"
        assert p.input_usd_per_token == Decimal("0.000009")
        assert p.context_tokens == 8192
        with pytest.raises(contracts.BloomError) as e:
            self.fetch(s, model="not-listed")
        assert e.value.code == "price_unavailable"

    def entry(self, **over):
        e = {"id": "dark-model", "object": "model", "context_length": 262144,
             "max_output_length": 32768,
             "pricing": {"prompt": "0.00000007", "completion": "0.00000035", "image": "0",
                         "request": "0", "input_cache_read": "0.00000001"}}
        for k, v in over.items():
            if v is None:
                e.pop(k, None)
            else:
                e[k] = v
        return e

    def bad_variants(self):
        def pr(**kw):
            p = {"prompt": "0.00000007", "completion": "0.00000035"}
            p.update(kw)
            return p
        return {
            "negative input": [self.entry(pricing=pr(prompt="-0.00000007"))],
            "negative output": [self.entry(pricing=pr(completion="-1"))],
            "nan": [self.entry(pricing=pr(prompt="NaN"))],
            "infinity": [self.entry(pricing=pr(completion="Infinity"))],
            "not a number": [self.entry(pricing=pr(prompt="cheap"))],
            "missing prompt": [self.entry(pricing={"completion": "0.00000035"})],
            "missing completion": [self.entry(pricing={"prompt": "0.00000007"})],
            "no pricing": [self.entry(pricing=None)],
            "no context": [self.entry(context_length=None)],
            "zero context": [self.entry(context_length=0)],
            "duplicate id": [self.entry(), self.entry()],
            "model absent": [self.entry(id="someone-else")],
        }

    def test_unusable_pricing_is_refused_with_price_unavailable(self, request):
        for label, data in self.bad_variants().items():
            s = Stub([Reply(200, GOOD)], {"object": "list", "data": data})
            request.addfinalizer(s.close)
            with pytest.raises(contracts.BloomError) as e:
                self.fetch(s)
            assert e.value.code == "price_unavailable", label
            assert str(e.value) == "price_unavailable", label

    @pytest.mark.parametrize("models", [
        Reply(401, {"error": "unauthorized"}),
        Reply(500, {"error": "boom"}),
        Reply(200, b"<html>not json</html>"),
        Reply(200, {"object": "list"}),
        Reply(200, [1, 2, 3]),
    ])
    def test_unusable_response_is_price_unavailable(self, models, request):
        s = Stub([Reply(200, GOOD)], models)
        request.addfinalizer(s.close)
        with pytest.raises(contracts.BloomError) as e:
            self.fetch(s)
        assert e.value.code == "price_unavailable"

    def test_slow_catalogue_times_out(self, request):
        s = Stub([Reply(200, GOOD)], Hang(5.0))
        request.addfinalizer(s.close)
        t0 = time.monotonic()
        with pytest.raises(contracts.BloomError) as e:
            self.fetch(s, timeout=0.5)
        assert e.value.code == "price_unavailable"
        assert time.monotonic() - t0 < 4.0

    def test_error_text_from_the_provider_never_crosses_the_seam(self, request):
        body = {"error": "bad key %s and %s" % (DARK_KEY, ANTHROPIC_SENTINEL)}
        s = Stub([Reply(200, GOOD)], Reply(401, body))
        request.addfinalizer(s.close)
        with pytest.raises(contracts.BloomError) as e:
            self.fetch(s)
        shown = "".join(traceback.format_exception(type(e.value), e.value, e.value.__traceback__))
        for secret in (DARK_KEY, ANTHROPIC_SENTINEL):
            assert secret not in shown
            assert secret not in repr(e.value)
            assert secret not in str(e.value)


# --------------------------------------------------------------------------
# the bridge end to end (ported from MakeBridge)
# --------------------------------------------------------------------------

class TestBridgeProtocol:
    def test_handle_shape(self, make_env):
        env = make_env([Reply(200, GOOD)])
        parsed = urlparse(env.handle.url)
        assert parsed.scheme == "http"
        assert parsed.hostname == "127.0.0.1"
        assert parsed.port and parsed.port != 0
        assert isinstance(env.handle.client_key, str) and len(env.handle.client_key) >= 16
        assert DARK_KEY not in env.handle.client_key
        assert env.handle.client_key not in DARK_KEY

    def test_non_stream_json_reply(self, make_env):
        env = make_env([Reply(200, openai_resp("hello"))])
        status, ctype, raw, _ = post(env)
        assert status == 200
        assert "application/json" in ctype
        msg = json.loads(raw)
        assert msg["type"] == "message" and msg["role"] == "assistant"
        assert msg["content"] == [{"type": "text", "text": "hello"}]
        assert msg["stop_reason"] == "end_turn"
        assert msg["id"]
        assert msg["model"] == "claude-opus-5-5"
        assert len(env.stub.requests) == 1

    def test_tool_call_reply(self, make_env):
        env = make_env([Reply(200, openai_resp(None, [tcall("Read", '{"p": "x"}', "call_7")],
                                               "tool_calls"))])
        status, _, raw, _ = post(env, anth(tools=[
            {"name": "Read", "description": "d", "input_schema": {"type": "object"}}]))
        assert status == 200
        msg = json.loads(raw)
        assert msg["stop_reason"] == "tool_use"
        assert msg["content"][0]["input"] == {"p": "x"}
        sent = json.loads(env.stub.requests[0]["body"])
        assert sent["tools"][0]["function"]["name"] == "Read"

    def test_stream_reply_is_sse(self, make_env):
        env = make_env([Reply(200, openai_resp("streamed text"))])
        status, ctype, raw, _ = post(env, anth(stream=True))
        assert status == 200
        assert "text/event-stream" in ctype
        events = parse_sse(raw)
        assert events[0][0] == "message_start"
        assert events[-1][0] == "message_stop"
        assert text_of_events(events) == "streamed text"

    def test_query_string_accepted(self, make_env):
        env = make_env([Reply(200, openai_resp("hello"))])
        status, _, raw, _ = post(env, path="/v1/messages?beta=true")
        assert status == 200
        assert json.loads(raw)["type"] == "message"

    def test_server_tool_rejected_400_without_a_provider_call(self, make_env):
        env = make_env([Reply(200, GOOD)])
        status, _, raw, _ = post(env, anth(tools=[{"type": "web_search_20250305", "name": "web_search"}]))
        assert status == 400
        err = json.loads(raw)
        assert err["type"] == "error"
        assert err["error"]["type"] == "invalid_request_error"
        assert err["error"]["message"]
        assert env.stub.requests == []
        assert env.guard.totals() == (0, 0)

    def test_bad_json_400_without_a_provider_call(self, make_env):
        env = make_env([Reply(200, GOOD)])
        status, _, raw, _ = post(env, raw=b"{not json")
        assert status == 400
        assert json.loads(raw)["error"]["type"] == "invalid_request_error"
        assert env.stub.requests == []
        assert env.guard.totals() == (0, 0)

    def test_count_tokens_needs_no_provider_call_and_no_money(self, make_env):
        env = make_env([Reply(200, GOOD)])
        payload = json.dumps(anth()).encode()
        status, _, raw, _ = post(env, raw=payload, path="/v1/messages/count_tokens")
        assert status == 200
        assert json.loads(raw) == {"input_tokens": len(payload) // 4}
        assert env.stub.requests == []
        assert env.guard.totals() == (0, 0)
        assert env.guard.available() == env.limit

    def test_unknown_paths_404(self, make_env):
        env = make_env([Reply(200, GOOD)])
        assert post(env, path="/v1/nope")[0] == 404
        assert get(env, "/v1/models")[0] == 404
        assert get(env, "/v1/messages")[0] == 404
        assert env.stub.requests == []

    def test_provider_request_shape(self, make_env):
        env = make_env([Reply(200, GOOD)])
        post(env, anth(max_tokens=64000, system="be brief"))
        req = env.stub.requests[0]
        assert req["path"].split("?")[0].endswith("/chat/completions")
        auth = [v for k, v in req["headers"].items() if k.lower() == "authorization"]
        assert auth == ["Bearer " + DARK_KEY]
        sent = json.loads(req["body"])
        assert sent["model"] == "dark-model"
        assert sent["messages"][0] == {"role": "system", "content": "be brief"}
        assert sent["messages"][-1] == {"role": "user", "content": "hi"}
        # price.max_output_tokens is 500 here, below the 32768 ceiling
        assert sent["max_tokens"] == 500

    def test_output_never_exceeds_32768_whatever_the_model_allows(self, make_env):
        env = make_env([Reply(200, GOOD)], price=make_price(context_tokens=262144,
                                                            max_output_tokens=100000))
        post(env, anth(max_tokens=64000))
        assert json.loads(env.stub.requests[0]["body"])["max_tokens"] == 32768

    def test_missing_max_tokens_uses_the_model_limit(self, make_env):
        env = make_env([Reply(200, GOOD)])
        b = anth()
        del b["max_tokens"]
        post(env, b)
        assert json.loads(env.stub.requests[0]["body"])["max_tokens"] == 500

    def test_small_context_shrinks_max_tokens(self, make_env):
        env = make_env([Reply(200, GOOD)], price=make_price(context_tokens=3000, max_output_tokens=32768))
        post(env, anth(max_tokens=20000, messages=[{"role": "user", "content": "x" * 6000}]))
        sent = json.loads(env.stub.requests[0]["body"])
        expect = 3000 - len(json.dumps(sent["messages"] + sent.get("tools", []))) // 3
        assert sent["max_tokens"] == max(1, expect)
        assert sent["max_tokens"] < 20000

    def test_the_provider_key_only_travels_in_the_authorization_header(self, make_env):
        env = make_env([Reply(200, GOOD)])
        post(env, anth(system="hello"))
        req = env.stub.requests[0]
        assert DARK_KEY.encode() not in req["body"]
        assert DARK_KEY not in req["path"]
        for k, v in req["headers"].items():
            if k.lower() != "authorization":
                assert DARK_KEY not in v, k
                assert env.handle.client_key not in v, k


class TestBridgeClientKey:
    def assert_401(self, status, raw):
        assert status == 401
        err = json.loads(raw)
        assert err["type"] == "error"
        assert err["error"]["type"] == "authentication_error"
        assert err["error"]["message"]

    def test_rejects_missing_wrong_and_guessable_keys(self, make_env):
        env = make_env([Reply(200, openai_resp("hello"))])
        payload = json.dumps(anth()).encode()
        key = env.handle.client_key
        wrong = [None, "", "wrong", "bridge", DARK_KEY, key + "2", key[:-1], " " + key]
        for path in ("/v1/messages", "/v1/messages?beta=true", "/v1/messages/count_tokens"):
            for value in wrong:
                hdrs = {} if value is None else {"x-api-key": value}
                if value is None:
                    status, _, raw, _ = post(env, raw=payload, path=path, authed=False)
                else:
                    status, _, raw, _ = post(env, raw=payload, path=path, headers=hdrs, authed=False)
                self.assert_401(status, raw)
        assert env.stub.requests == []
        assert env.guard.totals() == (0, 0)

    def test_accepts_the_handle_key_on_both_endpoints_and_streams(self, make_env):
        env = make_env([Reply(200, openai_resp("hello"))])
        status, _, raw, _ = post(env)
        assert status == 200
        assert json.loads(raw)["content"] == [{"type": "text", "text": "hello"}]
        payload = json.dumps(anth()).encode()
        assert post(env, raw=payload, path="/v1/messages/count_tokens")[0] == 200
        status, ctype, _, _ = post(env, anth(stream=True))
        assert status == 200 and "text/event-stream" in ctype

    def test_auth_is_checked_before_body_validation(self, make_env):
        env = make_env([Reply(200, GOOD)])
        status, _, raw, _ = post(env, raw=b"{not json", authed=False)
        self.assert_401(status, raw)
        status, _, raw, _ = post(env, anth(tools=[{"type": "web_search_20250305", "name": "w"}]),
                                 authed=False)
        self.assert_401(status, raw)
        assert env.stub.requests == []

    def test_two_bridges_get_different_client_keys(self, make_env):
        a = make_env([Reply(200, GOOD)])
        b = make_env([Reply(200, GOOD)])
        assert a.handle.client_key != b.handle.client_key
        assert a.handle.url != b.handle.url


# --------------------------------------------------------------------------
# failures that the bridge reports as an agent error (ported from MakeCaller)
# --------------------------------------------------------------------------

class TestBridgeUpstreamFailures:
    def test_400_is_final(self, make_env):
        env = make_env([Reply(400, {"error": "bad request"}), Reply(200, GOOD)])
        status, _, raw, _ = post(env)
        assert_overloaded(status, raw)
        assert len(env.stub.requests) == 1
        assert env.sleeps == []

    def test_redirect_not_followed(self, make_env):
        env = make_env([Reply(302, {"moved": True}, {"Location": "/elsewhere"}), Reply(200, GOOD)])
        status, _, raw, _ = post(env)
        assert_overloaded(status, raw)
        assert len(env.stub.requests) == 1
        assert not any(r["path"] == "/elsewhere" for r in env.stub.requests)

    def test_200_with_invalid_json_is_not_retried(self, make_env):
        env = make_env([Reply(200, b"<html>not json</html>"), Reply(200, GOOD)])
        status, _, raw, _ = post(env)
        assert_overloaded(status, raw)
        assert len(env.stub.requests) == 1

    @pytest.mark.parametrize("bad", [
        {"error": {"message": "x"}}, {"choices": []}, {"choices": [{"message": "not a dict"}]},
        {"choices": [{"finish_reason": "stop"}]}])
    def test_200_without_usable_choices_is_not_retried(self, make_env, bad):
        env = make_env([Reply(200, bad), Reply(200, GOOD)])
        status, _, raw, _ = post(env)
        assert_overloaded(status, raw)
        assert len(env.stub.requests) == 1

    def test_stream_request_that_fails_fast_is_529(self, make_env):
        env = make_env([Reply(400, {"error": "nope"})])
        status, _, raw, _ = post(env, anth(stream=True))
        assert_overloaded(status, raw)


# --------------------------------------------------------------------------
# retry rules (AT26)
# --------------------------------------------------------------------------

class TestRetryRules:
    def test_429_is_retried_once_and_the_second_try_can_win(self, make_env):
        env = make_env([Reply(429, {"error": "slow down"}), Reply(200, GOOD)])
        status, _, raw, _ = post(env)
        assert status == 200
        assert json.loads(raw)["content"] == [{"type": "text", "text": "ok"}]
        assert len(env.stub.requests) == 2
        assert len(env.sleeps) == 1 and env.sleeps[0] > 0

    def test_429_twice_stops_after_one_retry_and_is_an_agent_error(self, make_env):
        env = make_env([Reply(429, {"error": "slow"}), Reply(429, {"error": "slow"}),
                        Reply(200, GOOD)])
        status, _, raw, _ = post(env)
        assert_overloaded(status, raw)
        assert len(env.stub.requests) == 2
        assert len(env.sleeps) <= 1

    def test_documented_model_capability_422_is_retried_once(self, make_env):
        env = make_env([Reply(422, fixture("error_422_model_capability.json")), Reply(200, GOOD)])
        status, _, _, _ = post(env)
        assert status == 200
        assert len(env.stub.requests) == 2
        assert len(env.sleeps) == 1

    def test_model_capability_422_twice_stops_after_one_retry(self, make_env):
        env = make_env([Reply(422, fixture("error_422_model_capability.json")),
                        Reply(422, fixture("error_422_model_capability.json")),
                        Reply(200, GOOD)])
        status, _, raw, _ = post(env)
        assert_overloaded(status, raw)
        assert len(env.stub.requests) == 2

    def test_any_other_422_is_never_retried(self, make_env):
        env = make_env([Reply(422, fixture("error_422_other.json")), Reply(200, GOOD)])
        status, _, raw, _ = post(env)
        assert_overloaded(status, raw)
        assert len(env.stub.requests) == 1
        assert env.sleeps == []

    def test_unparseable_422_is_never_retried(self, make_env):
        env = make_env([Reply(422, b"model_capability"), Reply(200, GOOD)])
        status, _, raw, _ = post(env)
        assert_overloaded(status, raw)
        assert len(env.stub.requests) == 1

    def test_transport_timeout_is_retried_once(self, make_env):
        env = make_env([Hang(3.0), Reply(200, GOOD)], clock=StagedClock(), deadline_in=0.5)
        t0 = time.monotonic()
        status, _, _, _ = post(env)
        assert status == 200
        assert len(env.stub.requests) == 2
        assert len(env.sleeps) == 1
        assert time.monotonic() - t0 < 10

    def test_a_timeout_then_another_failure_is_not_retried_again(self, make_env):
        env = make_env([Hang(3.0), Reply(429, {"error": "slow"}), Reply(200, GOOD)],
                       clock=StagedClock(), deadline_in=0.5)
        status, _, raw, _ = post(env)
        assert_overloaded(status, raw)
        assert len(env.stub.requests) == 2

    def test_connection_refused_is_retried_at_most_once(self, make_env):
        env = make_env([Reply(200, GOOD)])
        env.stub.close()  # nothing listens at the provider address any more
        status, _, raw, _ = post(env)
        assert_overloaded(status, raw)
        assert len(env.sleeps) <= 1

    def test_retry_sleep_that_does_not_fit_the_deadline_is_not_started(self, make_env):
        env = make_env([Reply(429, {"error": "slow"}), Reply(200, GOOD)], deadline_in=0.25)
        status, _, raw, _ = post(env)
        assert_overloaded(status, raw)
        assert len(env.stub.requests) == 1
        assert env.sleeps == []

    def test_retry_delay_is_bounded_by_the_remaining_time(self, make_env):
        env = make_env([Reply(429, {"error": "slow"}), Reply(200, GOOD)], deadline_in=50.0)
        status, _, _, _ = post(env)
        assert status == 200
        assert 0 < env.sleeps[0] < 50.0



# --------------------------------------------------------------------------
# attempt deadline
# --------------------------------------------------------------------------

class TestDeadline:
    def test_a_passed_deadline_starts_nothing(self, make_env):
        env = make_env([Reply(200, GOOD)], deadline_in=-1.0)
        status, _, _, _ = post(env)
        assert status >= 400
        assert env.stub.requests == []
        assert env.guard.totals() == (0, 0)
        assert env.guard.available() == env.limit

    def test_a_hanging_provider_is_cut_at_the_deadline_not_at_120_seconds(self, make_env):
        env = make_env([Hang(8.0), Reply(200, GOOD)], clock=RealClock(), deadline_in=1.0)
        t0 = time.monotonic()
        status, _, raw, _ = post(env)
        elapsed = time.monotonic() - t0
        assert_overloaded(status, raw)
        assert elapsed < 5.0
        assert len(env.stub.requests) == 1
        # the interrupted request has no trustworthy usage: its reservation stays
        assert env.guard.totals() == (0, reserved_of(env))


# --------------------------------------------------------------------------
# reservations and the cap (AT25)
# --------------------------------------------------------------------------

class TestBridgeMoney:
    def test_success_settles_at_the_priced_usage(self, make_env):
        env = make_env([Reply(200, GOOD)])
        assert post(env)[0] == 200
        assert env.guard.totals() == (GOOD_CHARGE, 0)
        assert env.guard.available() == env.limit - GOOD_CHARGE

    def test_reservation_is_written_before_the_request_is_sent(self, make_env):
        env = make_env([Reply(200, GOOD)])
        post(env)
        assert len(env.checkpoints) >= 1
        assert env.checkpoints[0] == 0

    def test_reservation_is_sized_by_the_upstream_body_bytes_plus_clamped_output(self, make_env):
        env = make_env([Reply(200, {"choices": GOOD["choices"]})])  # no usage at all
        post(env)
        sent = env.stub.requests[0]["body"]
        assert len(sent) < env.price.context_tokens  # the byte count is the bound here
        assert env.guard.totals() == (0, _accounting.price_usage(env.price, len(sent), 100))
        assert env.guard.totals() == (0, RESERVED)

    def test_reservation_uses_the_clamped_output_limit(self, make_env):
        env = make_env([Reply(200, {"choices": GOOD["choices"]})])
        post(env, anth(max_tokens=64000))
        # output is clamped to the model limit of 500, input is bounded by the body bytes
        sent = env.stub.requests[0]["body"]
        assert json.loads(sent)["max_tokens"] == 500
        assert env.guard.totals() == (0, _accounting.price_usage(env.price, len(sent), 500))

    @pytest.mark.parametrize("weird", ["oops", [1, 2], 7, {"prompt_tokens": "x"},
                                       {"prompt_tokens": -5, "completion_tokens": 1}])
    def test_absent_or_invalid_usage_keeps_the_whole_reservation(self, make_env, weird):
        resp = dict(GOOD)
        resp["usage"] = weird
        env = make_env([Reply(200, resp)])
        post(env)  # must not raise inside the bridge
        assert env.guard.totals() == (0, reserved_of(env))

    def test_failed_call_keeps_its_reservation(self, make_env):
        env = make_env([Reply(400, {"error": "bad"})])
        post(env)
        assert env.guard.totals() == (0, reserved_of(env))
        assert env.guard.available() == env.limit - reserved_of(env)

    def test_every_physical_request_has_its_own_reservation(self, make_env):
        env = make_env([Reply(429, {"error": "slow"}), Reply(200, GOOD)])
        assert post(env)[0] == 200
        # the 429 keeps its reservation, the 200 settles at its usage
        assert env.guard.totals() == (GOOD_CHARGE, reserved_of(env, 0))
        assert env.checkpoints[:1] == [0]
        assert env.checkpoints.count(1) >= 1  # the retry was reserved after the first request went out

    def test_request_that_cannot_fit_never_starts(self, make_env):
        env = make_env([Reply(200, GOOD)], limit=RESERVED - 1)
        status, _, _, _ = post(env)
        assert status >= 400
        assert env.stub.requests == []
        assert env.guard.totals() == (0, 0)
        assert env.checkpoints == []

    def test_request_that_exactly_fits_starts(self, make_env):
        env = make_env([Reply(200, GOOD)], limit=RESERVED)
        assert post(env)[0] == 200
        assert len(env.stub.requests) == 1

    def test_second_request_is_refused_when_unknown_exposure_leaves_no_room(self, make_env):
        # room for one request and half of another
        env = make_env([Reply(400, {"error": "bad"}), Reply(200, GOOD)],
                       limit=RESERVED + RESERVED // 2)
        post(env)  # fails, its request-sized reservation stays
        status, _, _, _ = post(env)
        assert status >= 400
        assert len(env.stub.requests) == 1
        assert env.guard.totals() == (0, reserved_of(env))

    def test_retry_that_does_not_fit_the_budget_is_not_sent(self, make_env):
        env = make_env([Reply(429, {"error": "slow"}), Reply(200, GOOD)],
                       limit=RESERVED + RESERVED // 2)
        status, _, _, _ = post(env)
        assert status >= 400
        assert len(env.stub.requests) == 1
        assert env.guard.totals() == (0, reserved_of(env))

    def test_known_plus_reserved_never_exceeds_the_cap_over_many_requests(self, make_env):
        limit = 9 * GOOD_CHARGE + RESERVED
        env = make_env([Reply(200, GOOD)], limit=limit)
        for _ in range(12):
            post(env)
            known, unknown = env.guard.totals()
            assert known + unknown <= limit
            assert env.guard.available() >= 0
        # each success costs GOOD_CHARGE but needs RESERVED headroom:
        # request k (from 0) starts only if GOOD_CHARGE * k + RESERVED <= limit, so k runs 0..9
        assert len(env.stub.requests) == 10
        assert env.guard.totals() == (10 * GOOD_CHARGE, 0)

    def test_handoff_shares_the_cap(self, make_env):
        env = make_env([Reply(400, {"error": "bad"})], limit=5000)
        post(env)  # Darkbloom side leaves its request-sized reservation unknown
        # the Claude session holds all but 100 microdollars of what is left
        env.guard.reserve("c", env.guard.available() - 100)
        status, _, _, _ = post(env)
        assert status >= 400
        assert len(env.stub.requests) == 1  # the second Darkbloom request never started
        assert env.guard.available() == 100


# --------------------------------------------------------------------------
# leaked tool-call markup (AT27)
# --------------------------------------------------------------------------

class TestBridgeLeak:
    def test_leaked_markup_is_never_turned_into_a_tool_call(self, make_env):
        env = make_env([Reply(200, leak_fixture()), Reply(200, GOOD)])
        status, _, raw, _ = post(env, anth(tools=[
            {"name": "read", "description": "d", "input_schema": {"type": "object"}}]))
        assert status >= 400
        text = raw.decode()
        assert "tool_use" not in text
        assert "functions.read" not in text
        assert len(env.stub.requests) == 1  # not retried, not re-asked

    def test_leaked_markup_on_a_stream_request_is_never_a_tool_call(self, make_env):
        env = make_env([Reply(200, leak_fixture())])
        status, _, raw, _ = post(env, anth(stream=True, tools=[
            {"name": "read", "description": "d", "input_schema": {"type": "object"}}]))
        text = raw.decode()
        assert "tool_use" not in text
        assert "input_json_delta" not in text
        assert "functions.read" not in text
        assert status >= 400 or "event: error" in text
        assert len(env.stub.requests) == 1

    def test_a_leaked_reply_with_usage_is_a_paid_known_call(self, make_env):
        env = make_env([Reply(200, leak_fixture())])
        post(env)
        assert env.guard.totals() == (GOOD_CHARGE, 0)

    def test_the_handle_reports_the_leak_so_the_attempt_can_end_as_agent_error(self, make_env):
        env = make_env([Reply(200, leak_fixture())])
        assert env.handle.leak_detected is False
        post(env)
        assert env.handle.leak_detected is True

    def test_ordinary_prose_passes_through_and_is_not_flagged(self, make_env):
        env = make_env([Reply(200, billed_like_good("prose_response.json"))])
        status, _, raw, _ = post(env)
        assert status == 200
        assert json.loads(raw)["content"][0]["text"].startswith("I renamed get_user")
        assert env.handle.leak_detected is False

    def test_prose_that_mentions_the_tokens_passes_through(self, make_env):
        env = make_env([Reply(200, billed_like_good("prose_mentions_tokens_response.json"))])
        status, _, raw, _ = post(env)
        assert status == 200
        assert "<|channel|>" in json.loads(raw)["content"][0]["text"]
        assert env.handle.leak_detected is False

    def test_a_real_structured_tool_call_is_not_a_leak(self, make_env):
        resp = openai_resp("to=functions.read<|constrain|>json<|message|>{}",
                           [tcall("read", '{"path": "a.py"}', "call_5")], "tool_calls")
        env = make_env([Reply(200, resp)])
        status, _, raw, _ = post(env)
        assert status == 200
        assert json.loads(raw)["stop_reason"] == "tool_use"
        assert env.handle.leak_detected is False

    def test_empty_tool_calls_list_with_markup_is_a_leak(self, make_env):
        resp = leak_fixture()
        resp["choices"][0]["message"]["tool_calls"] = []
        env = make_env([Reply(200, resp)])
        status, _, raw, _ = post(env)
        assert status >= 400
        assert "tool_use" not in raw.decode()


# --------------------------------------------------------------------------
# credentials never leak (AT30)
# --------------------------------------------------------------------------

SECRET_BODY = {"error": {"message": "Incorrect API key provided: %s. Also saw %s." % (
    DARK_KEY, ANTHROPIC_SENTINEL), "code": "invalid_api_key"}}
SECRET_422_MC = {"code": "model_capability",
                 "message": "inference generation failed for %s %s" % (DARK_KEY, ANTHROPIC_SENTINEL)}
SECRET_422_OTHER = {"code": "invalid_request",
                    "message": "bad request from %s %s" % (DARK_KEY, ANTHROPIC_SENTINEL)}


class TestCredentialsNeverLeak:
    @pytest.mark.parametrize("script", [
        [Reply(400, SECRET_BODY)],
        [Reply(401, SECRET_BODY)],
        [Reply(422, SECRET_422_OTHER)],
        [Reply(422, SECRET_422_MC), Reply(422, SECRET_422_MC)],
        [Reply(429, SECRET_BODY), Reply(429, SECRET_BODY)],
        [Reply(500, SECRET_BODY)],
        [Reply(200, openai_resp("done " + DARK_KEY + " " + ANTHROPIC_SENTINEL) | {"usage": "x"})],
    ], ids=["400", "401", "422-other", "422-capability-twice", "429-twice", "500", "200-echo"])
    def test_sentinels_in_provider_errors_reach_nothing(self, make_env, script, capsys, caplog):
        caplog.set_level(logging.DEBUG)
        env = make_env(script)
        outputs = []
        for body in (anth(), anth(stream=True)):
            status, ctype, raw, headers = post(env, body)
            outputs.append(raw.decode("utf-8", "replace"))
            outputs.append(json.dumps(headers))
        env.handle.stop()
        seen = capsys.readouterr()
        outputs += [seen.out, seen.err, caplog.text,
                    json.dumps(env.guard.totals()), repr(env.handle)]
        everything = "\n".join(outputs)
        if script[0].status != 200:
            assert DARK_KEY not in everything
            assert ANTHROPIC_SENTINEL not in everything
        else:
            # an echoing model reply is the model's text, but the provider key still
            # may not appear in anything except what the model itself wrote
            assert DARK_KEY not in seen.out + seen.err + caplog.text + repr(env.handle)
            assert ANTHROPIC_SENTINEL not in seen.out + seen.err + caplog.text + repr(env.handle)

    def test_handle_repr_and_client_key_do_not_contain_the_provider_key(self, make_env):
        env = make_env([Reply(200, GOOD)])
        assert DARK_KEY not in repr(env.handle)
        assert DARK_KEY not in env.handle.url
        assert DARK_KEY not in env.handle.client_key


# --------------------------------------------------------------------------
# keep-alive pings (spec 0007 amendment 8), stop(), carried over
# --------------------------------------------------------------------------

class TestKeepAlive:
    def test_defaults(self):
        assert bridge.PING_AFTER == 20.0
        assert bridge.PING_EVERY == 15.0
        assert bridge.PING_AFTER + bridge.PING_EVERY < 360

    def test_slow_stream_gets_pings_then_full_message(self, make_env):
        env = make_env([Reply(200, openai_resp("hello"), delay=0.7)], ping_after=0.1, ping_every=0.1)
        status, ctype, raw, _ = post(env, anth(stream=True))
        assert status == 200
        assert "text/event-stream" in ctype
        ev = parse_sse(raw)
        names = [n for n, _ in ev]
        assert names.count("ping") >= 2
        first_real = names.index("message_start")
        assert all(n == "ping" for n in names[:first_real])
        assert "ping" not in names[first_real:]
        assert names[-1] == "message_stop"
        assert text_of_events(ev) == "hello"
        for n, d in ev:
            if n == "ping":
                assert d == {"type": "ping"}

    def test_slow_stream_failure_is_an_overloaded_error_event(self, make_env):
        env = make_env([Reply(400, {"error": "late failure"}, delay=0.5)], ping_after=0.1, ping_every=0.1)
        status, _, raw, _ = post(env, anth(stream=True))
        assert status == 200
        ev = parse_sse(raw)
        names = [n for n, _ in ev]
        assert names.count("ping") >= 1
        assert "message_start" not in names
        assert names[-1] == "error"
        assert ev[-1][1]["type"] == "error"
        assert ev[-1][1]["error"]["type"] == "overloaded_error"

    def test_fast_stream_has_no_pings(self, make_env):
        env = make_env([Reply(200, openai_resp("hi"))], ping_after=5, ping_every=5)
        status, _, raw, _ = post(env, anth(stream=True))
        names = [n for n, _ in parse_sse(raw)]
        assert status == 200
        assert "ping" not in names
        assert names[0] == "message_start" and names[-1] == "message_stop"

    def test_slow_non_stream_waits_and_returns_json(self, make_env):
        env = make_env([Reply(200, openai_resp("late"), delay=0.4)], ping_after=0.1, ping_every=0.1)
        status, ctype, raw, _ = post(env)
        assert status == 200
        assert "application/json" in ctype
        assert json.loads(raw)["content"] == [{"type": "text", "text": "late"}]

    def test_client_gone_does_not_kill_the_bridge_and_the_call_is_still_accounted(self, make_env):
        env = make_env([Reply(200, GOOD, delay=0.5)], ping_after=0.05, ping_every=0.05)
        conn = http.client.HTTPConnection(env.host, env.port, timeout=10)
        conn.request("POST", "/v1/messages", body=json.dumps(anth(stream=True)).encode(),
                     headers={"Content-Type": "application/json", "x-api-key": env.handle.client_key})
        conn.getresponse().read(10)
        conn.close()
        time.sleep(1.0)
        assert env.guard.totals() == (GOOD_CHARGE, 0)
        assert post(env)[0] == 200


class TestStop:
    def test_stop_finishes_accounting_for_an_active_call(self, make_env):
        env = make_env([Reply(200, GOOD, delay=0.8)])
        result = {}

        def client():
            try:
                result["r"] = post(env)
            except Exception as exc:  # the connection may be aborted by stop()
                result["e"] = exc

        t = threading.Thread(target=client, daemon=True)
        t.start()
        deadline = time.monotonic() + 5
        while not env.stub.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        assert env.stub.requests, "the request never reached the provider"
        env.handle.stop()
        known, unknown = env.guard.totals()
        assert known + unknown > 0
        assert env.guard.available() == env.limit - known - unknown  # nothing left active
        t.join(10)

    def test_after_stop_no_new_request_is_accepted(self, make_env):
        env = make_env([Reply(200, GOOD)])
        env.handle.stop()
        with pytest.raises(OSError):
            post(env, timeout=3)
        assert env.stub.requests == []
