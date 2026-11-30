"""Per-request step timing for /api/* (dev diagnostics).

Enabled when NOSYNABO_TRACE=1, or by default when NOSYNABO_ENV=dev.
Each traced request gets a `Server-Timing` header (visible in browser
DevTools) and one JSON line in data/traces.jsonl.

Privacy: no addresses, names or IPs are stored. `user` is either the
self-chosen `nosy_trace` cookie (set via `?trace_tag=<name>`) or a short
hash of client IP + User-Agent with an in-memory salt that rotates daily,
so anonymous users can be told apart within a day but never identified.
"""
from __future__ import annotations

import contextvars
import functools
import hashlib
import json
import os
import re
import secrets
import threading
import time
from datetime import date, datetime, timezone
from urllib.parse import urlparse

import requests

ENABLED = os.environ.get(
    "NOSYNABO_TRACE", "1" if os.environ.get("NOSYNABO_ENV") == "dev" else "0"
) == "1"
TRACE_PATH = os.environ.get(
    "NOSYNABO_TRACE_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "traces.jsonl"),
)
_MAX_BYTES = 20 * 1024 * 1024
COOKIE = "nosy_trace"
_TAG_RE = re.compile(r"^[a-z0-9-]{1,32}$")

_current: contextvars.ContextVar[dict | None] = contextvars.ContextVar("nosy_trace", default=None)
_write_lock = threading.Lock()
_salt: tuple[date, bytes] = (date.min, b"")


def _add(label: str, wall: float, cpu: float = 0.0) -> None:
    t = _current.get()
    if t is None:
        return
    s = t["steps"].setdefault(label, [0, 0.0, 0.0])
    s[0] += 1
    s[1] += wall
    s[2] += cpu


def _wrap(owner, name: str, label: str) -> None:
    orig = getattr(owner, name)

    @functools.wraps(orig)
    def timed(*a, **kw):
        t0, c0 = time.perf_counter(), time.thread_time()
        try:
            return orig(*a, **kw)
        finally:
            _add(label, time.perf_counter() - t0, time.thread_time() - c0)
    setattr(owner, name, timed)


def install(server) -> None:
    """Wrap the upstream-facing steps of `server` (the running module, which
    may be `__main__`). No-op unless tracing is enabled."""
    if not ENABLED:
        return
    import dafo, nosy_nabo

    orig_send = requests.Session.send

    def send(self, req, **kw):
        t0 = time.perf_counter()
        try:
            return orig_send(self, req, **kw)
        finally:
            _add("http." + (urlparse(req.url).hostname or "?"), time.perf_counter() - t0)
    requests.Session.send = send

    _wrap(nosy_nabo, "_solve_altcha", "tl.altcha")
    for m in ("search_property", "get_tingbog", "search_andelsbolig",
              "get_andelsboligbog", "_find_tingbog_by_matrikel"):
        _wrap(nosy_nabo.TinglysningClient, m, "tl." + m.strip("_"))
    _wrap(nosy_nabo, "get_loan_type_info", "loan_type")
    _wrap(dafo, "gql", "dafo.gql")
    _wrap(server, "resolve_address", "resolve")
    _wrap(server, "get_sales_history", "boligsiden")


def _user(request) -> str:
    global _salt
    tag = request.cookies.get(COOKIE, "")
    if _TAG_RE.match(tag):
        return tag
    today = date.today()
    if _salt[0] != today:
        _salt = (today, secrets.token_bytes(16))
    ip = (request.headers.get("cf-connecting-ip")
          or request.headers.get("x-real-ip")
          or (request.client.host if request.client else ""))
    ua = request.headers.get("user-agent", "")
    return "anon-" + hashlib.sha256(_salt[1] + ip.encode() + ua.encode()).hexdigest()[:6]


def _write(rec: dict) -> None:
    line = json.dumps(rec, separators=(",", ":")) + "\n"
    with _write_lock:
        os.makedirs(os.path.dirname(TRACE_PATH), exist_ok=True)
        try:
            if os.path.getsize(TRACE_PATH) > _MAX_BYTES:
                os.replace(TRACE_PATH, TRACE_PATH + ".1")
        except FileNotFoundError:
            pass
        with open(TRACE_PATH, "a", encoding="utf-8") as f:
            f.write(line)


async def middleware(request, call_next):
    tag = request.query_params.get("trace_tag")
    if not ENABLED or not request.url.path.startswith("/api/"):
        response = await call_next(request)
        if ENABLED and tag is not None and _TAG_RE.match(tag):
            response.set_cookie(COOKIE, tag, max_age=365 * 86400,
                                httponly=True, secure=True, samesite="lax")
        return response

    trace = {"steps": {}}
    _current.set(trace)
    t0 = time.perf_counter()
    response = await call_next(request)
    total = time.perf_counter() - t0
    steps = trace["steps"]
    net = sum(v[1] for k, v in steps.items() if k.startswith("http."))

    timing = [f"total;dur={total * 1000:.1f}", f"net;dur={net * 1000:.1f}"]
    timing += [f'{re.sub(r"[^A-Za-z0-9_-]", "_", k)};dur={v[1] * 1000:.1f};desc="{v[0]}x"'
               for k, v in sorted(steps.items(), key=lambda kv: -kv[1][1])]
    response.headers["Server-Timing"] = ", ".join(timing)

    _write({
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "user": _user(request),
        "path": request.url.path,
        "status": response.status_code,
        "total_ms": round(total * 1000, 1),
        "net_ms": round(net * 1000, 1),
        "steps": {k: {"n": v[0], "ms": round(v[1] * 1000, 1), "cpu_ms": round(v[2] * 1000, 1)}
                  for k, v in steps.items()},
    })
    return response
