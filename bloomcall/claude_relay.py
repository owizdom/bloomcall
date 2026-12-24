"""A metered loopback relay between Claude Code and the Anthropic API (spec 0012).

Python 3.9 standard library only. Claude Code talks to this relay and never to Anthropic. The
real key lives in this module's closure: it is not in the agent's environment, a row, a log line
or an exception message. Every POST /v1/messages is priced at its worst case before it is sent,
reserved through the injected spend guard, shrunk or refused when it does not fit, and settled on
the usage Anthropic returns. Streaming bytes reach the agent unchanged while usage is read from
them.
"""
import hmac
import json
import math
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple

from .contracts import BloomError

DEFAULT_UPSTREAM = "https://api.anthropic.com"
PATH_MESSAGES = "/v1/messages"
PATH_COUNT = "/v1/messages/count_tokens"
MIN_OUTPUT_TOKENS = 1024
COUNT_TIMEOUT = 60.0
MAX_REQUEST_BYTES = 64 * 1024 * 1024
MAX_ERROR_BYTES = 1024 * 1024

# Micro-dollars per million tokens, from the Anthropic price list cached 2026-11-03.
# Haiku 5.5 is priced at its higher above-100K rates. Its cache-read price is set to its input
# price on purpose: an upper bound, since the cached list gives none (RULINGS 77).
PRICES = {
    "claude-opus-5-5": {"input": 4_000_000, "output": 20_000_000, "cache_read": 200_000,
                        "cache_write_5m": 5_000_000, "cache_write_1h": 8_000_000},
    "claude-haiku-5-5": {"input": 500_000, "output": 2_500_000, "cache_read": 500_000,
                         "cache_write_5m": 625_000, "cache_write_1h": 1_000_000},
}  # type: Dict[str, Dict[str, int]]

_COUNT_FIELDS = ("model", "system", "messages", "tools", "tool_choice", "thinking")
_DROP_HEADERS = frozenset((
    "host", "content-length", "connection", "keep-alive", "transfer-encoding", "te", "trailer",
    "upgrade", "proxy-authorization", "proxy-connection", "x-api-key", "authorization",
    "accept-encoding", "cookie", "expect"))
_PASS_BACK = ("content-type", "request-id", "x-request-id", "retry-after")
_FAIL = "upstream unavailable"


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _cost(rates: Dict[str, int], tokens: Dict[str, int]) -> int:
    """One ceiling over the exact sum of tokens times rate, divided by one million."""
    numerator = sum(rates[name] * count for name, count in tokens.items())
    return -(-numerator // 1_000_000)


def _cache_controls(node: Any, found: List[Any]) -> None:
    if isinstance(node, dict):
        control = node.get("cache_control")
        if isinstance(control, dict):
            found.append(control)
        for value in node.values():
            _cache_controls(value, found)
    elif isinstance(node, list):
        for value in node:
            _cache_controls(value, found)


def _input_rate_name(body: Dict[str, Any]) -> str:
    """The highest input rate the body can incur."""
    found = []  # type: List[Any]
    _cache_controls(body, found)
    if any(c.get("ttl") == "1h" for c in found):
        return "cache_write_1h"
    if found:
        return "cache_write_5m"
    return "input"


def _usage_tokens(usage: Any, with_output: bool) -> Optional[Dict[str, int]]:
    """Token counts by rate name from a usage object, or None when it cannot be read."""
    if not isinstance(usage, dict):
        return None
    plain = usage.get("input_tokens")
    if not _is_count(plain):
        return None
    out = {"input": plain, "cache_read": 0, "cache_write_5m": 0, "cache_write_1h": 0}
    read = usage.get("cache_read_input_tokens")
    if read is not None:
        if not _is_count(read):
            return None
        out["cache_read"] = read
    total = usage.get("cache_creation_input_tokens")
    if total is not None and not _is_count(total):
        return None
    split = usage.get("cache_creation")
    five = hour = 0
    if split is not None:
        if not isinstance(split, dict):
            return None
        for name in ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"):
            if split.get(name) is not None and not _is_count(split.get(name)):
                return None
        five = split.get("ephemeral_5m_input_tokens") or 0
        hour = split.get("ephemeral_1h_input_tokens") or 0
    if split is None and total is not None:
        hour = total  # no split: priced at the 1-hour rate
    elif total is not None and total > five + hour:
        hour += total - five - hour  # an unsplit remainder is priced at the 1-hour rate
    out["cache_write_5m"], out["cache_write_1h"] = five, hour
    if with_output:
        generated = usage.get("output_tokens")
        if not _is_count(generated):
            return None
        out["output"] = generated
    return out


def _json_usage(data: bytes) -> Optional[Dict[str, int]]:
    try:
        obj = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    return _usage_tokens(obj.get("usage"), True)


class _SseUsage(object):
    """Reads usage out of a Messages event stream as its bytes go by."""

    def __init__(self) -> None:
        self._pending = b""
        self.start = None  # type: Optional[Dict[str, int]]
        self.start_seen = False
        self.output = None  # type: Optional[int]
        self.bad_delta = False

    def feed(self, chunk: bytes) -> None:
        self._pending += chunk
        *lines, self._pending = self._pending.split(b"\n")
        for line in lines:
            self._line(line.rstrip(b"\r"))
        if len(self._pending) > 4 * 1024 * 1024:  # a line that never ends is not an event
            self._pending = b""

    def _line(self, line: bytes) -> None:
        if not line.startswith(b"data:"):
            return
        if b"message_start" not in line and b"message_delta" not in line:
            return
        try:
            event = json.loads(line[5:].decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(event, dict):
            return
        if event.get("type") == "message_start" and not self.start_seen:
            self.start_seen = True
            message = event.get("message")
            usage = message.get("usage") if isinstance(message, dict) else None
            self.start = _usage_tokens(usage, False)
        elif event.get("type") == "message_delta":
            usage = event.get("usage")
            if isinstance(usage, dict) and _is_count(usage.get("output_tokens")):
                self.output = usage["output_tokens"]
            else:
                self.bad_delta = True  # RULINGS 80: the whole stream's usage is unreadable

    def tokens(self) -> Optional[Dict[str, int]]:
        if self.bad_delta or self.start is None or self.output is None:
            return None
        return dict(self.start, output=self.output)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


class RelayHandle(object):
    def __init__(self, url, client_key, server, thread, lock, state):
        self.url = url
        self.client_key = client_key
        self._server, self._thread = server, thread
        self._lock, self._state = lock, state
        self._stopped = False

    @property
    def leak_detected(self) -> bool:
        return False

    @property
    def accounting_error(self) -> bool:
        return self._state["accounting"]

    @property
    def budget_denied(self) -> bool:
        return self._state["denied"]

    @property
    def calls(self) -> list:
        """One row per metered request, ordered by request number."""
        with self._lock:
            rows = [dict(r) for r in self._state["calls"]]
        return sorted(rows, key=lambda r: r["request"])

    def stop(self) -> None:
        self._state["stopped"] = True
        if not self._stopped:
            self._stopped = True
            self._server.shutdown()
            self._server.server_close()
        end = time.monotonic() + 60
        with self._state["idle"]:
            while self._state["inflight"] > 0 and time.monotonic() < end:
                self._state["idle"].wait(0.1)

    def __repr__(self) -> str:
        return "RelayHandle(url=%r)" % (self.url,)


def start_claude_relay(key: str, spend: Any, deadline: float, *,
                       upstream: str = DEFAULT_UPSTREAM,
                       opener: Any = None,
                       clock: Callable[[], float] = time.monotonic) -> RelayHandle:
    client_key = secrets.token_urlsafe(32)
    if opener is None:
        opener = urllib.request.build_opener(_NoRedirect)
    base = upstream.rstrip("/")
    lock = threading.Lock()
    reserve_lock = threading.Lock()
    state = {"accounting": False, "denied": False, "calls": [], "requests": 0, "inflight": 0,
             "stopped": False,
             "idle": threading.Condition(threading.Lock())}  # type: Dict[str, Any]

    def latched() -> bool:
        return state["accounting"] or state["denied"] or state["stopped"]

    def enter() -> None:
        with state["idle"]:
            state["inflight"] += 1

    def leave() -> None:
        with state["idle"]:
            state["inflight"] -= 1
            state["idle"].notify_all()

    def upstream_headers(incoming: Any) -> Dict[str, str]:
        out = {}
        for name, value in incoming.items():
            if name.lower() not in _DROP_HEADERS:
                out[name] = value
        out["Content-Type"] = "application/json"
        out["Accept-Encoding"] = "identity"
        out["x-api-key"] = key
        return out

    def open_upstream(path: str, data: bytes, incoming: Any, timeout: float) -> Any:
        req = urllib.request.Request(base + path, data=data, method="POST",
                                     headers=upstream_headers(incoming))
        return opener.open(req, timeout=timeout)

    def count_input_tokens(body: Dict[str, Any], incoming: Any) -> Optional[int]:
        remaining = deadline - clock()
        if remaining <= 0:
            return None
        payload = {name: body[name] for name in _COUNT_FIELDS if name in body}
        try:
            with open_upstream(PATH_COUNT, json.dumps(payload).encode("utf-8"), incoming,
                               min(COUNT_TIMEOUT, remaining)) as r:
                if r.status != 200:
                    return None
                answer = json.loads(r.read(1024 * 1024).decode("utf-8"))
        except Exception:
            return None
        tokens = answer.get("input_tokens") if isinstance(answer, dict) else None
        return tokens if _is_count(tokens) else None

    def scrub(data: bytes) -> bytes:
        return data.replace(key.encode("utf-8"), b"[redacted]")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        # ---------------------------------------------------------------- replies

        def send(self, status, data, ctype="application/json", extra=None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.close_connection = True
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def error(self, status, etype, message):
            self.send(status, json.dumps(
                {"type": "error", "error": {"type": etype, "message": message}}).encode())

        # ---------------------------------------------------------------- reading

        def read_body(self) -> Optional[bytes]:
            """The request body, or None when it is too large or malformed."""
            if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                parts, total = [], 0
                while True:
                    size_line = self.rfile.readline(1024).split(b";")[0].strip()
                    try:
                        size = int(size_line, 16)
                    except ValueError:
                        return None
                    if size == 0:
                        while self.rfile.readline(1024).strip():
                            pass
                        return b"".join(parts)
                    total += size
                    if total > MAX_REQUEST_BYTES:
                        return None
                    parts.append(self.rfile.read(size))
                    self.rfile.readline(8)
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            if n < 0 or n > MAX_REQUEST_BYTES:
                return None
            return self.rfile.read(n) if n else b""

        def key_ok(self) -> bool:
            keys = self.headers.get_all("x-api-key") or []
            return len(keys) == 1 and hmac.compare_digest(
                keys[0].strip().encode("utf-8"), client_key.encode("utf-8"))

        # ---------------------------------------------------------------- routes

        def do_GET(self):
            self.error(404, "not_found_error", "not found")

        do_PUT = do_DELETE = do_PATCH = do_GET

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            raw = self.read_body()
            if raw is None:
                self.close_connection = True
                self.error(400, "invalid_request_error", "request body is not usable")
                return
            if path not in (PATH_MESSAGES, PATH_COUNT):
                self.error(404, "not_found_error", "not found")
                return
            if not self.key_ok():
                self.error(401, "authentication_error", "invalid x-api-key")
                return
            if latched():
                self.error(529, "overloaded_error", _FAIL)
                return
            enter()
            try:
                if path == PATH_COUNT:
                    self.count_tokens(raw)
                else:
                    self.messages(raw)
            finally:
                leave()

        def count_tokens(self, raw):
            remaining = deadline - clock()
            if remaining <= 0 or latched():
                self.error(529, "overloaded_error", _FAIL)
                return
            try:
                with open_upstream(PATH_COUNT, raw, self.headers, min(COUNT_TIMEOUT, remaining)) as r:
                    status, ctype, data = r.status, r.headers.get("Content-Type"), r.read(
                        MAX_ERROR_BYTES)
            except urllib.error.HTTPError as exc:
                status, ctype = exc.code, exc.headers.get("Content-Type")
                data = scrub(exc.read(MAX_ERROR_BYTES))
            except Exception:
                self.error(502, "api_error", _FAIL)
                return
            self.send(status, data, ctype or "application/json")

        def messages(self, raw):
            try:
                body = json.loads(raw.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("body must be a JSON object")
            except (ValueError, UnicodeDecodeError):
                self.error(400, "invalid_request_error", "request body is not valid JSON")
                return
            model = body.get("model")
            if not isinstance(model, str) or model not in PRICES:
                self.error(400, "invalid_request_error", "model is not allowed")
                return
            if body.get("speed") == "fast":
                self.error(400, "invalid_request_error", "speed fast is not allowed")
                return
            max_tokens = body.get("max_tokens")
            if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
                self.error(400, "invalid_request_error", "max_tokens is required")
                return
            if latched() or deadline - clock() <= 0:
                self.error(529, "overloaded_error", _FAIL)
                return
            tokens = count_input_tokens(body, self.headers)
            if tokens is None:
                self.error(502, "api_error", "could not price the request")
                return
            rates = PRICES[model]
            in_rate = rates[_input_rate_name(body)]
            with reserve_lock:
                if latched():
                    self.error(529, "overloaded_error", _FAIL)
                    return
                # Largest max_tokens whose worst case fits in what is left.
                base_cost = tokens * in_rate
                room = spend.available() * 1_000_000 - base_cost
                fit = room // rates["output"] if room >= 0 else -1
                lowered = max_tokens
                if base_cost + max_tokens * rates["output"] > spend.available() * 1_000_000:
                    lowered = min(max_tokens, fit)
                    if lowered < MIN_OUTPUT_TOKENS:
                        state["denied"] = True
                        self.error(400, "invalid_request_error",
                                   "the budget left cannot cover this request")
                        return
                reserved = -(-(base_cost + lowered * rates["output"]) // 1_000_000)
                try:
                    reservation = spend.reserve("c", reserved)
                except BloomError as exc:
                    state["denied" if exc.code == "budget_exhausted" else "accounting"] = True
                    if exc.code == "budget_exhausted":
                        self.error(400, "invalid_request_error",
                                   "the budget left cannot cover this request")
                    else:
                        self.error(529, "overloaded_error", _FAIL)
                    return
                if latched():  # latched since the check above: settle at zero, send nothing
                    try:
                        spend.settle(reservation, 0)
                    except BloomError:
                        state["accounting"] = True
                    self.error(529, "overloaded_error", _FAIL)
                    return
                with lock:
                    state["requests"] += 1
                    number = state["requests"]
            data = json.dumps(dict(body, max_tokens=lowered)).encode("utf-8")
            self.forward(data, model, lowered, reserved, reservation, number, bool(
                body.get("stream") is True))

        # ---------------------------------------------------------------- forwarding

        def forward(self, data, model, max_tokens, reserved, reservation, number, streaming):
            started = datetime.now(timezone.utc)
            t_start = clock()
            charge = None  # type: Optional[int]
            counts = None  # type: Optional[Dict[str, int]]
            status, http_status = "error", None
            try:
                timeout = max(1.0, min(deadline - clock(), 120 + math.ceil(max_tokens / 20)))
                try:
                    resp = open_upstream(PATH_MESSAGES, data, self.headers, timeout)
                except urllib.error.HTTPError as exc:
                    # Not billed by Anthropic: passed on unchanged, settled at zero (RULINGS 75).
                    http_status = exc.code
                    body = scrub(exc.read(MAX_ERROR_BYTES))
                    charge = 0
                    ctype = exc.headers.get("Content-Type") or "application/json"
                    extra = {n: exc.headers[n] for n in _PASS_BACK[1:] if exc.headers.get(n)}
                    try:
                        self.send(exc.code, body, ctype, extra)
                    except OSError:
                        self.close_connection = True
                    return
                except Exception as exc:
                    status = "timeout" if _is_timeout(exc) else "error"
                    try:
                        self.error(529, "overloaded_error", _FAIL)
                    except OSError:
                        self.close_connection = True
                    return
                with resp:
                    http_status = resp.status
                    ctype = resp.headers.get("Content-Type") or "application/json"
                    extra = {n: resp.headers[n] for n in _PASS_BACK[1:] if resp.headers.get(n)}
                    if "text/event-stream" in ctype.lower():
                        counts = self.pass_stream(resp, ctype, extra)
                    else:
                        payload = resp.read()
                        counts = _json_usage(payload) if 200 <= resp.status < 300 else None
                        try:
                            self.send(resp.status, payload, ctype, extra)
                        except OSError:
                            self.close_connection = True
                    status = "ok"
                    if 200 <= http_status < 300 and counts is not None:
                        charge = _cost(PRICES[model], counts)
            except Exception:
                charge, counts = None, None
            finally:
                tokens_in = tokens_out = None
                try:
                    spend.settle(reservation, charge)
                except BloomError:
                    state["accounting"] = True
                    if charge is None or charge <= reserved:
                        charge = None
                if charge is not None and counts is not None:
                    tokens_in = (counts["input"] + counts["cache_read"] + counts["cache_write_5m"]
                                 + counts["cache_write_1h"])
                    tokens_out = counts["output"]
                row = {
                    "kind": "relay", "reservation": reservation, "request": number, "try": 1,
                    "started_at": started.strftime("%Y-%m-%dT%H:%M:%S.")
                    + "%03dZ" % (started.microsecond // 1000),
                    "elapsed_ms": max(0, int((clock() - t_start) * 1000)),
                    "status": status, "http_status": http_status, "prompt_bytes": len(data),
                    "max_tokens": max_tokens, "input_tokens": tokens_in,
                    "output_tokens": tokens_out, "reserved_microusd": reserved,
                    "known_microusd": charge if charge is not None else 0,
                    "unknown_microusd": 0 if charge is not None else reserved,
                }
                with lock:
                    state["calls"].append(row)

        def pass_stream(self, resp, ctype, extra) -> Optional[Dict[str, int]]:
            """Send the upstream bytes on unchanged, reading usage on the way. If the agent
            goes away the stream is still drained, so the charge is read."""
            usage = _SseUsage()
            alive = True
            try:
                self.send_response(resp.status)
                self.send_header("Content-Type", ctype)
                for name, value in extra.items():
                    self.send_header(name, value)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.flush()
            except OSError:
                alive = False
            self.close_connection = True
            reader = getattr(resp, "read1", None) or resp.read
            while True:
                chunk = reader(65536)
                if not chunk:
                    break
                usage.feed(chunk)
                if alive:
                    try:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except OSError:
                        alive = False
            return usage.tokens()

    def _handle_error(request, client_address):  # no traceback output: it could carry headers
        pass

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    except OSError:
        raise BloomError("bridge_failed") from None
    server.daemon_threads = True
    server.handle_error = _handle_error  # type: ignore
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    return RelayHandle("http://127.0.0.1:%d" % server.server_address[1], client_key, server,
                       thread, lock, state)


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return True
    return isinstance(exc, urllib.error.URLError) and isinstance(
        exc.reason, (socket.timeout, TimeoutError))


__all__ = ["PRICES", "start_claude_relay", "RelayHandle"]
