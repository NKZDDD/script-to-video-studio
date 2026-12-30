"""Upstream observations from one isolated adapter process. Only allowlisted fields leave it."""

import json
import re
import socket
import ssl
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from urllib.parse import urlsplit
from uuid import uuid4

import requests
from urllib3 import exceptions as transport_errors


def error_category(exc, status):
    pending, seen = [exc], set()
    connection_error = False
    while pending:
        error = pending.pop()
        if not isinstance(error, BaseException) or id(error) in seen:
            continue
        seen.add(id(error))
        if isinstance(error, (requests.exceptions.SSLError, ssl.SSLError, transport_errors.SSLError)):
            return "tls"
        if isinstance(error, (requests.Timeout, TimeoutError, transport_errors.TimeoutError)) and not isinstance(
            error, transport_errors.NewConnectionError
        ):
            return "timeout"
        if isinstance(error, socket.gaierror):
            return "dns"
        if isinstance(error, (requests.ConnectionError, requests.exceptions.ChunkedEncodingError, ConnectionError)):
            connection_error = True
        pending.extend((error.__cause__, error.__context__, getattr(error, "reason", None), *error.args))
    if status >= 400:
        return "http"
    if connection_error:
        return "connection"
    return "unknown" if exc else "none"


def identifier(value):
    value = str(value or "")
    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) and not re.search(
        r"sk-|bearer|secret|password|cfat_|^AKIA|^LTAI", value, re.I
    ):
        return value
    return ""


class UpstreamTrace:
    def __init__(self, folder, *, clock=time.monotonic):
        self.clock = clock
        self.path = folder / "upstream-events.jsonl"
        self.active = ContextVar("upstream_operation", default=None)
        self.submitted = False
        self.last_stage = "request"
        self.last_error = False

    def stage(self, method, url, body=None, *, adapter=False):
        path = urlsplit(str(url)).path.lower()
        if method == "PUT" or re.search(r"/(?:upload[^/]*|assets|presign[^/]*)(?:/|$)", path):
            return "references"
        if method in ("HEAD", "PROPFIND") or re.search(r"/(?:query[^/]*|status|poll|fetch|result)(?:/|$)", path):
            return "query"
        if isinstance(body, dict) and any(k in body for k in ("taskId", "task_id", "taskIds")):
            return "query"
        if method == "GET":
            if adapter:
                return "query"
            return "download" if self.submitted else "references"
        return "submit" if method == "POST" else "request"

    def observe(self, info, response):
        info["status"] = response.status_code
        for name in ("x-request-id", "request-id", "x-tt-logid", "x-amz-request-id", "x-oss-request-id"):
            value = identifier(response.headers.get(name))
            if value:
                info["upstream_request_id"] = value
                break

    def finish(self, stage, started, info, exc=None):
        try:
            status = info.get("status", 0)
            self.last_stage = stage
            self.last_error = bool(exc is not None or status >= 400)
            row = dict(info, stage=stage, event_id=str(uuid4()), at=int(time.time()),
                       duration_ms=round((self.clock() - started) * 1000),
                       category=error_category(exc, status))
            with self.path.open("ab") as out:
                out.write(json.dumps(row, separators=(",", ":")).encode("ascii") + b"\n")
        except (OSError, ValueError, TypeError):
            pass  # A diagnostics failure must never retry or interrupt production.

    def adapter_error(self, exc):
        if not self.last_error:
            self.finish(self.last_stage, self.clock(), {"attempts": 0, "scope": "adapter"}, exc)

    def wrapped(self, fn, download=False):
        @wraps(fn)
        def call(session, *args, **kw):
            stage = "download" if download else self.stage(
                (args[0] if args else kw["method"]).upper(),
                args[1] if len(args) > 1 else kw["path"], kw.get("json_body"), adapter=True)
            info = {"attempts": 0}
            token = self.active.set(info)
            start = self.clock()
            error = None
            try:
                result = fn(session, *args, **kw)
                if stage == "submit":
                    self.submitted = True
                return result
            except Exception as exc:
                error = exc
                raise
            finally:
                self.active.reset(token)
                self.finish(stage, start, info, error)
        return call

    @contextmanager
    def transport(self):
        original = requests.Session.request

        @wraps(original)
        def request(session, method, url, *args, **kw):
            outer = self.active.get()
            if outer is not None:
                outer.update(attempts=outer["attempts"] + 1, status=0, upstream_request_id="")
                response = original(session, method, url, *args, **kw)
                self.observe(outer, response)
                return response
            stage = self.stage(method.upper(), url, kw.get("json"))
            info, start = {"attempts": 1}, self.clock()
            try:
                response = original(session, method, url, *args, **kw)
                self.observe(info, response)
            except Exception as exc:
                self.finish(stage, start, info, exc)
                raise
            if stage == "submit" and response.ok:
                self.submitted = True
            if not kw.get("stream") or not response.ok:
                self.finish(stage, start, info)
                return response
            # A streaming GET can return 200 and then lose TLS halfway through the file.
            iterator = response.iter_content
            def measured(*args, **kwargs):
                try:
                    yield from iterator(*args, **kwargs)
                except Exception as exc:
                    self.finish(stage, start, info, exc)
                    raise
                else:
                    self.finish(stage, start, info)
            response.iter_content = measured
            return response

        requests.Session.request = request
        try:
            yield
        finally:
            requests.Session.request = original
