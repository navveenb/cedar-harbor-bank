"""Traces: a small span model in the shape of OpenTelemetry (V7, Part 31).

A **trace** is one piece of work across every process it touches, for
example one payment: the API request, the ledger hold, the outbox event,
the worker, the call to the rail gateway, its webhook back, and the capture.
A **span** is one timed step of it, with a parent, so the steps form a tree.

How the pieces map to OpenTelemetry (no OpenTelemetry package is installed
here; this module follows its model so the mapping is direct):

| Here                           | OpenTelemetry                                  |
|--------------------------------|------------------------------------------------|
| ``Tracer(service, exporter)``  | ``TracerProvider`` + ``Resource(service.name)``|
| ``tracer.span(name, kind=...)``| ``tracer.start_as_current_span(name, kind=...)``|
| ``Span.set_attribute``, events | the same                                       |
| ``Span.record_error``          | ``span.record_exception`` + ``Status(ERROR)``  |
| ``traceparent`` header         | ``TraceContextTextMapPropagator`` (W3C)        |
| ``JsonlExporter(path)``        | ``BatchSpanProcessor`` + an OTLP exporter      |
| the ``current_span`` contextvar| ``opentelemetry.context``                      |

Between processes the trace travels in the W3C ``traceparent`` header:
``00-<trace id, 32 hex>-<parent span id, 16 hex>-<flags>``. Through the
outbox it travels in the event row (the ``traceparent`` column), the way
messaging systems carry it in message headers.

Spans carry ids and technical facts only, never names, emails or amounts
typed by a customer.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Iterator, Protocol

TRACEPARENT = "traceparent"
SERVER, CLIENT, INTERNAL, PRODUCER, CONSUMER = "server", "client", "internal", "producer", "consumer"
_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


@dataclass(frozen=True)
class SpanContext:
    trace_id: str
    span_id: str
    sampled: bool = True

    def traceparent(self) -> str:
        return f"00-{self.trace_id}-{self.span_id}-{'01' if self.sampled else '00'}"


def parse_traceparent(value: str | None) -> SpanContext | None:
    """A valid W3C traceparent, or None (then the receiver starts a new trace)."""
    if not value:
        return None
    match = _TRACEPARENT.match(value.strip())
    if not match:
        return None
    trace_id, span_id, flags = match.groups()
    if trace_id == "0" * 32 or span_id == "0" * 16:
        return None
    return SpanContext(trace_id, span_id, bool(int(flags, 16) & 1))


def new_trace_id() -> str:
    return secrets.token_hex(16)


def new_span_id() -> str:
    return secrets.token_hex(8)


@dataclass
class Span:
    name: str
    context: SpanContext
    parent_span_id: str | None
    kind: str
    service: str
    start_ns: int = field(default_factory=time.time_ns)
    end_ns: int | None = None
    attributes: dict = field(default_factory=dict)
    events: list[dict] = field(default_factory=list)
    status: str = "ok"
    status_message: str = ""
    tracer: "Tracer | None" = field(default=None, repr=False)

    def set_attribute(self, key: str, value) -> None:
        self.attributes[key] = value

    def add_event(self, name: str, **attributes) -> None:
        self.events.append({"name": name, "time_ns": time.time_ns(), "attributes": attributes})

    def record_error(self, exc: BaseException) -> None:
        self.status = "error"
        self.status_message = f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"[:200]

    @property
    def duration_ms(self) -> float:
        return ((self.end_ns or time.time_ns()) - self.start_ns) / 1e6

    def to_dict(self) -> dict:
        return {"trace_id": self.context.trace_id, "span_id": self.context.span_id,
                "parent_span_id": self.parent_span_id, "name": self.name, "kind": self.kind,
                "service": self.service, "start_ns": self.start_ns, "end_ns": self.end_ns,
                "duration_ms": round(self.duration_ms, 3), "attributes": self.attributes,
                "events": self.events, "status": self.status,
                "status_message": self.status_message}


class Exporter(Protocol):
    def export(self, span: Span) -> None: ...


class NoopExporter:
    """Spans still get ids (logs show them); nothing is stored."""

    def export(self, span: Span) -> None:
        return None


@dataclass
class MemoryExporter:
    """For tests."""

    spans: list[dict] = field(default_factory=list)

    def export(self, span: Span) -> None:
        self.spans.append(span.to_dict())


class JsonlExporter:
    """One JSON line per finished span, appended to a file several processes share.

    Each line is written with a single write() on a file opened for append, so
    lines from different processes do not interleave. A real system sends spans
    in batches to a collector (OTLP) instead; a lost span must never fail a request.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()

    def export(self, span: Span) -> None:
        line = (json.dumps(span.to_dict(), default=str) + "\n").encode()
        try:
            with self._lock:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
                try:
                    os.write(fd, line)
                finally:
                    os.close(fd)
        except OSError:
            pass


def exporter_from_env(path: str | None) -> Exporter:
    return JsonlExporter(path) if path else NoopExporter()


_current: ContextVar[Span | None] = ContextVar("current_span", default=None)


class Tracer:
    def __init__(self, service: str, exporter: Exporter | None = None) -> None:
        self.service = service
        self.exporter = exporter or NoopExporter()

    @contextmanager
    def span(self, name: str, kind: str = INTERNAL, parent: SpanContext | str | None = None,
             attributes: dict | None = None) -> Iterator[Span]:
        """Start a span as the current one; end and export it when the block ends.

        The parent is, in order: ``parent`` (a SpanContext or a traceparent
        string from another process), else the current span, else none (a new trace).
        """
        if isinstance(parent, str):
            parent = parse_traceparent(parent)
        if parent is None and _current.get() is not None:
            parent = _current.get().context
        context = SpanContext(parent.trace_id if parent else new_trace_id(), new_span_id(),
                              parent.sampled if parent else True)
        span = Span(name, context, parent.span_id if parent else None, kind, self.service,
                    attributes=dict(attributes or {}), tracer=self)
        token = _current.set(span)
        try:
            yield span
        except BaseException as exc:
            span.record_error(exc)
            raise
        finally:
            _current.reset(token)
            span.end_ns = time.time_ns()
            self.exporter.export(span)


# The process's default tracer, used when no span is current (set by configure()).
_default = Tracer("unknown-service")


def configure(service: str, exporter: Exporter | None = None) -> Tracer:
    """Set this process's default tracer (the worker and scripts call this)."""
    global _default
    _default = Tracer(service, exporter)
    return _default


def default_tracer() -> Tracer:
    return _default


@contextmanager
def span(name: str, kind: str = INTERNAL, parent: SpanContext | str | None = None,
         attributes: dict | None = None) -> Iterator[Span]:
    """A child of the current span, on the same tracer (service) as its parent."""
    current = _current.get()
    tracer = current.tracer if current is not None and current.tracer is not None else _default
    with tracer.span(name, kind, parent, attributes) as new:
        yield new


def current_span() -> Span | None:
    return _current.get()


def current_traceparent() -> str | None:
    current = _current.get()
    return current.context.traceparent() if current else None


def inject(headers: dict[str, str]) -> dict[str, str]:
    """Add the current traceparent to outgoing HTTP headers."""
    value = current_traceparent()
    if value:
        headers[TRACEPARENT] = value
    return headers


def read_spans(path: str) -> list[dict]:
    spans = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        spans.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
    except FileNotFoundError:
        pass
    return spans


def waterfall(spans: list[dict], trace_id: str, width: int = 36) -> list[str]:
    """A trace as text: one line per span, indented by depth, with a time bar."""
    mine = [s for s in spans if s["trace_id"] == trace_id]
    if not mine:
        return [f"no spans for trace {trace_id}"]
    by_parent: dict[str | None, list[dict]] = {}
    ids = {s["span_id"] for s in mine}
    for s in mine:
        parent = s["parent_span_id"] if s["parent_span_id"] in ids else None
        by_parent.setdefault(parent, []).append(s)
    start = min(s["start_ns"] for s in mine)
    end = max(s["end_ns"] or s["start_ns"] for s in mine)
    total = max(end - start, 1)
    lines: list[str] = []

    def walk(parent: str | None, depth: int) -> None:
        for s in sorted(by_parent.get(parent, []), key=lambda x: x["start_ns"]):
            left = int((s["start_ns"] - start) / total * width)
            length = max(1, int(((s["end_ns"] or s["start_ns"]) - s["start_ns"]) / total * width))
            bar = " " * left + "#" * min(length, width - left)
            flag = " ERROR" if s["status"] == "error" else ""
            label = f"{'  ' * depth}{s['name']}"
            lines.append(f"{label:<46.46} {s['service']:<13.13} {s['duration_ms']:>8.1f} ms"
                         f" |{bar:<{width}}|{flag}")
            walk(s["span_id"], depth + 1)

    walk(None, 0)
    return lines
