"""Anthropic Messages to Darkbloom (OpenAI chat) bridge, moved in from Experiment 2.

Python 3.9 standard library only. Every upstream request is reserved through the
injected spend guard first. No provider error body and no key reaches a client
response, a log line or an exception message.
"""
import hmac
import json
import secrets
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional, Tuple

from .accounting import price_usage
from .contracts import BloomError, Price
from .leak import leaks_tool_markup

DEFAULT_BASE_URL = "https://api.darkbloom.dev/v1"
OUTPUT_CEILING = 32768
RETRY_DELAY = 2.0
SERVER_TOOL = lambda tool: bool(tool.get("type")) and tool.get("type") != "custom"  # noqa: E731

# ---- to_openai (Anthropic body to OpenAI body) ----

_IMAGE = "[image omitted]"


def _text_of(blocks, sep):
    """Join text (and image placeholders) of a block list."""
    parts = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(block.get("text") or "")
        elif block.get("type") == "image":
            parts.append(_IMAGE)
    return sep.join(parts)


def _tool_result_text(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return _text_of(content, "\n")


def to_openai(body, model):
    """Translate an Anthropic Messages request body to an OpenAI chat body."""
    messages = []

    system = body.get("system")
    if isinstance(system, list):
        system = "\n\n".join(
            b.get("text") or "" for b in system
            if isinstance(b, dict) and b.get("type") == "text")
    if system:
        messages.append({"role": "system", "content": system})

    for msg in body.get("messages") or []:
        role = msg.get("role")
        content = msg.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        content = content or []
        if role == "assistant":
            text = _text_of(content, "\n")
            calls = [{
                "id": b.get("id"), "type": "function",
                "function": {"name": b.get("name"),
                             "arguments": json.dumps(b.get("input") or {})},
            } for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
            out = {"role": "assistant", "content": text}
            if calls:
                out["content"] = text if text else None
                out["tool_calls"] = calls
            messages.append(out)
        else:
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    messages.append({"role": "tool", "tool_call_id": b.get("tool_use_id"),
                                     "content": _tool_result_text(b.get("content"))})
            rest = [b for b in content
                    if isinstance(b, dict) and b.get("type") in ("text", "image")]
            if rest:
                messages.append({"role": role, "content": _text_of(rest, "\n")})

    out = {"model": model, "messages": messages}
    if "max_tokens" in body:
        out["max_tokens"] = body["max_tokens"]
    tools = body.get("tools") or []
    if tools:
        out["tools"] = [{
            "type": "function",
            "function": {"name": t.get("name"), "description": t.get("description", ""),
                         "parameters": t.get("input_schema") or {}},
        } for t in tools]
    return out


def reject_server_tools(body):
    for tool in body.get("tools") or []:
        if isinstance(tool, dict) and SERVER_TOOL(tool):
            return "server tool not supported by the bridge: %s" % (
                tool.get("name") or tool.get("type"))
    return None


def clamp_max_tokens(openai_body, context_len, max_out):
    out = dict(openai_body)
    prompt = len(json.dumps((out.get("messages") or []) + (out.get("tools") or []))) // 3
    requested = out.get("max_tokens") or max_out
    out["max_tokens"] = max(1, min(requested, max_out, context_len - prompt))
    return out


def openai_to_anthropic(resp, model_name, msg_id):
    choice = (resp.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = []
    text = msg.get("content")
    if isinstance(text, str) and text.strip():
        content.append({"type": "text", "text": text})
    n = 0
    for call in msg.get("tool_calls") or []:
        n += 1
        fn = call.get("function") or {}
        args = fn.get("arguments")
        if isinstance(args, dict):
            parsed = args
        else:
            try:
                parsed = json.loads(args)
                if not isinstance(parsed, dict):
                    raise ValueError
            except (TypeError, ValueError):
                parsed = {"_raw_arguments": args}
        suffix = str(msg_id)[4:] if str(msg_id).startswith("msg_") else str(msg_id)
        content.append({"type": "tool_use",
                        "id": call.get("id") or "toolu_bridge_%s_%d" % (suffix, n),
                        "name": fn.get("name"), "input": parsed})
    if not content:
        content.append({"type": "text", "text": ""})
    if any(b["type"] == "tool_use" for b in content):
        stop = "tool_use"
    elif choice.get("finish_reason") == "length":
        stop = "max_tokens"
    else:
        stop = "end_turn"
    usage = resp.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    return {"id": msg_id, "type": "message", "role": "assistant", "model": model_name,
            "content": content, "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": usage.get("prompt_tokens") or 0,
                      "output_tokens": usage.get("completion_tokens") or 0,
                      "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}


def sse_bytes(message):
    parts = []

    def ev(name, data):
        data = dict(data)
        data["type"] = name
        parts.append("event: %s\ndata: %s\n\n" % (name, json.dumps(data)))

    start = dict(message)
    start["content"] = []
    start["usage"] = dict(message.get("usage") or {})
    start["usage"]["output_tokens"] = 0
    ev("message_start", {"message": start})
    for i, block in enumerate(message.get("content") or []):
        if block["type"] == "text":
            ev("content_block_start", {"index": i, "content_block": {"type": "text", "text": ""}})
            ev("content_block_delta", {"index": i, "delta": {"type": "text_delta",
                                                             "text": block["text"]}})
        else:
            ev("content_block_start", {"index": i, "content_block": {
                "type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}})
            ev("content_block_delta", {"index": i, "delta": {
                "type": "input_json_delta", "partial_json": json.dumps(block["input"])}})
        ev("content_block_stop", {"index": i})
    ev("message_delta", {"delta": {"stop_reason": message.get("stop_reason"),
                                   "stop_sequence": message.get("stop_sequence")},
                         "usage": {"output_tokens": (message.get("usage") or {}).get(
                             "output_tokens", 0)}})
    ev("message_stop", {})
    return "".join(parts).encode("utf-8")




class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def _opener():
    return urllib.request.build_opener(_NoRedirect)


def _decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("not a number")
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError("not a usable price")
    return number


def _positive_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("not a positive integer")
    return value


def fetch_price(model: str, key: str, timeout: float, *,
                base_url: str = DEFAULT_BASE_URL) -> Price:
    """Read and validate one model's price and limits from the catalogue."""
    try:
        req = urllib.request.Request(base_url.rstrip("/") + "/models",
                                     headers={"Authorization": "Bearer " + key})
        with _opener().open(req, timeout=timeout) as r:
            catalogue = json.loads(r.read().decode("utf-8"))
        entries = [m for m in catalogue["data"]
                   if isinstance(m, dict) and m.get("id") == model]
        if len(entries) != 1:
            raise ValueError("model not listed exactly once")
        entry = entries[0]
        pricing = entry["pricing"]
        context = _positive_int(entry.get("context_length"))
        max_out = entry.get("max_output_length")
        max_out = OUTPUT_CEILING if max_out is None else _positive_int(max_out)
        return Price(model=model, input_usd_per_token=_decimal(pricing["prompt"]),
                     output_usd_per_token=_decimal(pricing["completion"]),
                     context_tokens=context, max_output_tokens=max_out)
    except BloomError:
        raise
    except (Exception, InvalidOperation):
        raise BloomError("price_unavailable") from None


def _valid_usage(usage: Any) -> Optional[Tuple[int, int]]:
    if not isinstance(usage, dict):
        return None
    p, c = usage.get("prompt_tokens"), usage.get("completion_tokens")
    for v in (p, c):
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            return None
    return p, c


def _usable(resp: Any) -> bool:
    choices = resp.get("choices") if isinstance(resp, dict) else None
    return (isinstance(choices, list) and bool(choices) and isinstance(choices[0], dict)
            and isinstance(choices[0].get("message"), dict))


def _is_leak(resp: dict) -> bool:
    msg = resp["choices"][0]["message"]
    return (not msg.get("tool_calls")) and leaks_tool_markup(msg.get("content"))


def _capability_422(exc: urllib.error.HTTPError) -> bool:
    try:
        data = json.loads(exc.read(4096).decode("utf-8"))
    except Exception:
        return False
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        data = data["error"]
    return isinstance(data, dict) and data.get("code") == "model_capability"


def _is_timeout(exc: BaseException) -> bool:
    import socket
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return True
    return isinstance(exc, urllib.error.URLError) and isinstance(
        exc.reason, (socket.timeout, TimeoutError))


class BridgeHandle(object):
    def __init__(self, url, client_key, server, thread, workers, lock, state):
        self.url = url
        self.client_key = client_key
        self._server, self._thread = server, thread
        self._workers, self._lock, self._state = workers, lock, state
        self._stopped = False

    @property
    def leak_detected(self) -> bool:
        return self._state["leak"]

    @property
    def accounting_error(self) -> bool:
        return self._state["accounting"]

    @property
    def budget_denied(self) -> bool:
        return self._state["denied"]

    @property
    def calls(self) -> list:
        """One row per upstream request, retries included, ordered by request then try."""
        with self._lock:
            rows = [dict(r) for r in self._state["calls"]]
        return sorted(rows, key=lambda r: (r["request"], r["try"]))

    def stop(self) -> None:
        if not self._stopped:
            self._stopped = True
            self._server.shutdown()
            self._server.server_close()
        with self._lock:
            pending = list(self._workers)
        for worker in pending:
            worker.join(60)

    def __repr__(self) -> str:
        return "BridgeHandle(url=%r)" % (self.url,)


PING_AFTER = 20.0
PING_EVERY = 15.0
PING_EVENT = b'event: ping\ndata: {"type": "ping"}\n\n'
_FAIL = "upstream unavailable"


def start_bridge(key: str, price: Price, spend: Any, deadline: float,
                 clock: Callable[[], float], *, base_url: str = DEFAULT_BASE_URL,
                 sleep: Optional[Callable[[float], None]] = None,
                 ping_after: float = PING_AFTER,
                 ping_every: float = PING_EVERY) -> BridgeHandle:
    import time
    sleep = sleep if sleep is not None else time.sleep
    client_key = secrets.token_urlsafe(32)
    opener = _opener()
    url = base_url.rstrip("/") + "/chat/completions"
    max_out = min(price.max_output_tokens, OUTPUT_CEILING)
    state = {"leak": False, "accounting": False, "denied": False, "calls": [], "requests": 0}
    lock = threading.Lock()
    workers = []

    def _latched():
        return state["leak"] or state["accounting"] or state["denied"]

    def attempt(data, reservation_tokens, number, try_no):
        """One physical request. Returns (resp or None, retryable, admitted)."""
        remaining = deadline - clock()
        if remaining <= 0:
            return None, False, False
        # RULINGS 61: no tokeniser yields more tokens than bytes, so the body's length bounds the input.
        size = len(data) if isinstance(data, (bytes, bytearray)) else len(str(data).encode("utf-8"))
        reserved = price_usage(price, min(price.context_tokens, size), reservation_tokens)
        if _latched():
            return None, False, False
        try:
            reservation = spend.reserve("d", reserved)
        except BloomError as exc:
            state["denied" if exc.code == "budget_exhausted" else "accounting"] = True
            raise
        if _latched():  # a latch was set while this request was being reserved
            try:
                spend.settle(reservation, 0)
            except BloomError:
                pass
            return None, False, False
        started = datetime.now(timezone.utc)
        t_start = clock()
        resp, retryable, charge = None, False, None
        tokens_in = tokens_out = None
        status, http_status = "error", None
        try:
            req = urllib.request.Request(url, data=data, method="POST", headers={
                "Content-Type": "application/json", "Authorization": "Bearer " + key})
            # RULINGS 63: upstream is not streamed, so no byte arrives until generation ends.
            # Allow 20 tokens a second for the requested output, below the slowest rate measured.
            allowance = 120 + -(-int(reservation_tokens) // 20)
            with opener.open(req, timeout=min(allowance, remaining)) as r:
                http_status = r.status
                parsed = json.loads(r.read().decode("utf-8"))
            if http_status == 200 and _usable(parsed):
                resp = parsed
                status = "ok"
                usage = _valid_usage(parsed.get("usage"))
                if usage is not None:
                    tokens_in, tokens_out = usage
                    charge = price_usage(price, usage[0], usage[1])
        except urllib.error.HTTPError as exc:
            http_status = exc.code
            retryable = exc.code == 429 or (exc.code == 422 and _capability_422(exc))
        except Exception as exc:
            retryable = _is_timeout(exc)
            if retryable:
                status = "timeout"
        finally:
            try:
                spend.settle(reservation, charge)
            except BloomError:
                resp = None
                retryable = False
                state["accounting"] = True
                if charge is None or charge <= reserved:
                    charge = None
            row = {
                "reservation": reservation, "request": number, "try": try_no,
                "started_at": started.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (started.microsecond // 1000),
                "elapsed_ms": max(0, int((clock() - t_start) * 1000)),
                "status": status, "http_status": http_status, "prompt_bytes": len(data),
                "max_tokens": reservation_tokens,
                "input_tokens": tokens_in if charge is not None else None,
                "output_tokens": tokens_out if charge is not None else None,
                "reserved_microusd": reserved,
                "known_microusd": charge if charge is not None else 0,
                "unknown_microusd": 0 if charge is not None else reserved,
            }
            with lock:
                state["calls"].append(row)
        return resp, retryable, True

    def call(openai_body):
        data = json.dumps(openai_body).encode("utf-8")
        tokens = openai_body["max_tokens"]
        with lock:
            state["requests"] += 1
            number = state["requests"]
        try:
            resp, retryable, _ = attempt(data, tokens, number, 1)
            if resp is None and retryable:
                if deadline - clock() > RETRY_DELAY:
                    sleep(RETRY_DELAY)
                    resp, _, _ = attempt(data, tokens, number, 2)
        except BloomError:
            return None
        except Exception:
            return None
        if _latched() and not state["leak"]:
            return None
        if resp is not None and _is_leak(resp):
            state["leak"] = True
            return None
        return resp

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def parse_request(self):
            orig = self.rfile
            lines = []

            class Tee(object):
                def readline(self_, *a):
                    line = orig.readline(*a)
                    lines.append(line)
                    return line

                def __getattr__(self_, name):
                    return getattr(orig, name)

            self.rfile = Tee()
            try:
                return super().parse_request()
            finally:
                self.rfile = orig
                self.raw_api_keys = []
                for line in lines[1:]:
                    text = line.decode("latin-1").rstrip("\r\n")
                    name, sep, value = text.partition(":")
                    if sep and name.strip().lower() == "x-api-key":
                        self.raw_api_keys.append(value[1:] if value.startswith(" ") else value)

        def send(self, status, data, ctype="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def error(self, status, etype, message):
            self.send(status, json.dumps(
                {"type": "error", "error": {"type": etype, "message": message}}).encode())

        def do_GET(self):
            self.error(404, "not_found_error", "not found")

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            n = int(self.headers.get("Content-Length") or 0)
            if path in ("/v1/messages", "/v1/messages/count_tokens"):
                keys = self.raw_api_keys
                if len(keys) != 1 or not hmac.compare_digest(keys[0].encode("utf-8"),
                                                             client_key.encode("utf-8")):
                    if n:
                        self.rfile.read(n)
                    self.error(401, "authentication_error", "invalid x-api-key")
                    return
            raw = self.rfile.read(n) if n else b""
            if path == "/v1/messages/count_tokens":
                self.send(200, json.dumps({"input_tokens": len(raw) // 4}).encode())
                return
            if path != "/v1/messages":
                self.error(404, "not_found_error", "not found")
                return
            try:
                body = json.loads(raw.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("body must be a JSON object")
            except ValueError:
                self.error(400, "invalid_request_error", "request body is not valid JSON")
                return
            err = reject_server_tools(body)
            if err:
                self.error(400, "invalid_request_error", err)
                return
            openai_body = clamp_max_tokens(to_openai(body, price.model),
                                           price.context_tokens, max_out)
            stream = body.get("stream") is True
            box = {}
            done = threading.Event()

            def run():
                try:
                    box["r"] = call(openai_body)
                except Exception:
                    box["r"] = None
                finally:
                    done.set()

            worker = threading.Thread(target=run, daemon=True)
            with lock:
                workers.append(worker)
            worker.start()
            pinged = False
            if not done.wait(ping_after if stream else None):
                pinged = True
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    while not done.wait(0):
                        self.wfile.write(PING_EVENT)
                        self.wfile.flush()
                        done.wait(ping_every)
                except OSError:
                    done.wait()
                    self.close_connection = True
                    return
            resp = box.get("r")
            if resp is None:
                if pinged:
                    data = {"type": "error", "error": {"type": "overloaded_error",
                                                       "message": _FAIL}}
                    self._finish_stream(("event: error\ndata: %s\n\n" % json.dumps(data)).encode())
                else:
                    self.error(529, "overloaded_error", _FAIL)
                return
            msg = openai_to_anthropic(resp, body.get("model") or price.model,
                                      "msg_bridge_" + uuid.uuid4().hex[:20])
            if pinged:
                self._finish_stream(sse_bytes(msg))
            elif stream:
                self.send(200, sse_bytes(msg), "text/event-stream")
            else:
                self.send(200, json.dumps(msg).encode())

        def _finish_stream(self, data):
            self.close_connection = True
            try:
                self.wfile.write(data)
                self.wfile.flush()
            except OSError:
                pass

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    except OSError:
        raise BloomError("bridge_failed") from None
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    return BridgeHandle("http://127.0.0.1:%d" % server.server_address[1], client_key,
                        server, thread, workers, lock, state)
