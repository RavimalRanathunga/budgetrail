"""Runs and spans, and the background thread that saves them."""

from __future__ import annotations

import contextlib
import functools
import inspect
import logging
import queue
import secrets
import threading
import weakref
from collections.abc import Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from types import TracebackType
from typing import Any, TypeVar, cast

from budgetrail.store import Record, RunRecord, SpanRecord, Status, Store

logger = logging.getLogger("budgetrail")

_T = TypeVar("_T")
_F = TypeVar("_F", bound=Callable[..., Any])

_current_run: ContextVar[Run | None] = ContextVar("budgetrail_run", default=None)
_current_span: ContextVar[Span | None] = ContextVar("budgetrail_span", default=None)
_attach_lock = threading.Lock()


def now() -> datetime:
    return datetime.now(timezone.utc)


def describe(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


class BackgroundWriter:
    """Saves records on its own thread, so that a slow or broken store never affects a call."""

    def __init__(self, store: Store) -> None:
        self._store = store
        # A record to save, an event to set once everything before it is saved, or None to stop
        self._queue: queue.SimpleQueue[Record | threading.Event | None] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._failure_logged = False

    def save(self, record: Record) -> None:
        self._queue.put(record)
        self._ensure_thread()

    def flush(self, timeout: float) -> bool:
        """Wait until everything queued so far is saved. False if that took too long."""
        done = threading.Event()
        self._queue.put(done)
        self._ensure_thread()
        return done.wait(timeout)

    def close(self) -> None:
        thread = self._thread
        if thread is not None and thread.is_alive():
            self._queue.put(None)
            if thread is not threading.current_thread():
                thread.join(timeout=5)
        self._store.close()

    def _ensure_thread(self) -> None:
        # Checked on every save because a forked process starts without the thread
        if self._thread is None or not self._thread.is_alive():
            with self._lock:
                if self._thread is None or not self._thread.is_alive():
                    self._thread = threading.Thread(
                        target=self._work, name="budgetrail-writer", daemon=True
                    )
                    self._thread.start()

    def _work(self) -> None:
        while (item := self._queue.get()) is not None:
            if isinstance(item, threading.Event):
                item.set()
                continue
            try:
                self._store.save(item)
            except Exception:
                if not self._failure_logged:
                    self._failure_logged = True
                    logger.exception(
                        "Could not save a trace. Calls still work, but traces are being lost. "
                        "This is logged once."
                    )


class Tracer:
    """What the runs of one client share: the project name, the store and its writer."""

    def __init__(self, project: str, store: Store) -> None:
        self.project = project
        self.store = store
        self.writer = BackgroundWriter(store)
        self._default_run: Run | None = None
        self._lock = threading.Lock()
        # Also runs when the program exits, so the last traces are saved without a close()
        self._finalizer = weakref.finalize(self, self.writer.close)

    def default_run(self) -> Run:
        """The run for calls made outside any run. It lasts until the client is closed."""
        with self._lock:
            if self._default_run is None:
                self._default_run = Run(self, "default")
                self._default_run.start()
            return self._default_run

    def close(self) -> None:
        with self._lock:
            run, self._default_run = self._default_run, None
        if run is not None:
            run.end("ok")
        self.writer.close()


class Run:
    """One run of an app or agent. Use it as a context manager, from `Client.run()`."""

    def __init__(self, tracer: Tracer, name: str) -> None:
        self.id = secrets.token_hex(16)
        self.name = name
        self.tracer = tracer
        self._started_at = now()
        self._lock = threading.Lock()
        self._cost_usd = Decimal(0)
        self._unpriced_calls = 0
        self._tokens: tuple[Token[Run | None], Token[Span | None]] | None = None

    @property
    def cost_usd(self) -> Decimal:
        """What the run has cost so far, without its `unpriced_calls`."""
        return self._cost_usd

    @property
    def unpriced_calls(self) -> int:
        """How many successful calls had no known price."""
        return self._unpriced_calls

    def add_cost(self, cost_usd: Decimal | None) -> None:
        with self._lock:
            if cost_usd is None:
                self._unpriced_calls += 1
            else:
                self._cost_usd += cost_usd

    def start(self) -> None:
        self._started_at = now()
        self._save("running", None)

    def end(self, status: Status) -> None:
        self._save(status, now())

    def _save(self, status: Status, ended_at: datetime | None) -> None:
        self.tracer.writer.save(
            RunRecord(
                id=self.id,
                project=self.tracer.project,
                name=self.name,
                started_at=self._started_at,
                ended_at=ended_at,
                status=status,
            )
        )

    def __enter__(self) -> Run:
        self.start()
        # A run starts a new tree, so spans outside it are not parents of the spans inside it
        self._tokens = (_current_run.set(self), _current_span.set(None))
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._tokens is not None:
            _reset(_current_run, self._tokens[0])
            _reset(_current_span, self._tokens[1])
            self._tokens = None
        self.end("ok" if exc is None else "error")


@dataclass(eq=False)
class Span:
    """A step that is open, or was. `with span(...)` gives you this object."""

    name: str
    attributes: dict[str, Any]
    parent: Span | None
    run: Run | None
    """None until a client is used in this span, if the span was opened outside any run."""
    id: str = field(default_factory=lambda: secrets.token_hex(8))
    started_at: datetime = field(default_factory=now)
    ended_at: datetime | None = None
    status: Status = "running"
    error: str | None = None
    _waiting: list[Span] = field(default_factory=list)

    def end(self, exc: BaseException | None) -> None:
        self.ended_at = now()
        self.status = "ok" if exc is None else "error"
        self.error = None if exc is None else describe(exc)
        self.save()

    def save(self) -> None:
        with _attach_lock:
            if self.run is None and self.parent is not None:
                self.run = self.parent.run
            if self.run is None:
                if self.parent is not None and self.ended_at is not None:
                    self.parent._waiting.append(self)
                elif self.ended_at is not None:
                    logger.warning(
                        "Span %r was not saved: it was opened outside a run and made no LLM call. "
                        "Open it inside `with client.run(...)`.",
                        self.name,
                    )
                return
        self.run.tracer.writer.save(
            SpanRecord(
                id=self.id,
                run_id=self.run.id,
                parent_id=None if self.parent is None else self.parent.id,
                name=self.name,
                started_at=self.started_at,
                ended_at=self.ended_at,
                status=self.status,
                error=self.error,
                attributes=dict(self.attributes),
            )
        )

    def attach(self, run: Run) -> None:
        """Put this span, the spans around it and their finished steps into a run."""
        attached: list[Span] = []
        with _attach_lock:
            span: Span | None = self
            while span is not None and span.run is None:
                pending = [span]
                while pending:
                    item = pending.pop()
                    item.run = run
                    attached.append(item)
                    pending += item._waiting
                    item._waiting = []
                span = span.parent
        for item in attached:
            item.save()


class span:  # lowercase because it is used like a function
    """Group LLM calls and other steps under a name, as a context manager or a decorator.

        with span("verifier", question_id=7):
            llm.messages.create(...)

        @span("retriever")
        async def retrieve(query): ...

    Spans nest. Keyword arguments are stored with the span as its attributes. A thread that you
    start yourself does not know the current span or run; use `contextvars.copy_context().run`.
    """

    def __init__(self, name: str, /, **attributes: Any) -> None:
        self._name = name
        self._attributes = attributes
        self._span: Span | None = None
        self._token: Token[Span | None] | None = None

    def __enter__(self) -> Span:
        parent = _current_span.get()
        run = _current_run.get() or (parent.run if parent is not None else None)
        self._span = Span(self._name, dict(self._attributes), parent, run)
        self._token = _current_span.set(self._span)
        self._span.save()
        return self._span

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._span is not None and self._token is not None:
            _reset(_current_span, self._token)
            self._span.end(exc)

    def __call__(self, function: _F) -> _F:
        if inspect.isgeneratorfunction(function) or inspect.isasyncgenfunction(function):
            raise TypeError("span cannot decorate a generator; use `with span(...)` inside it")
        if inspect.iscoroutinefunction(function):

            @functools.wraps(function)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                with span(self._name, **self._attributes):
                    return await function(*args, **kwargs)

            return cast(_F, async_wrapper)

        @functools.wraps(function)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with span(self._name, **self._attributes):
                return function(*args, **kwargs)

        return cast(_F, wrapper)


def locate(tracer: Tracer) -> tuple[Run, Span | None]:
    """The run and span that a call made now belongs to."""
    current = _current_span.get()
    run = _current_run.get() or (current.run if current is not None else None)
    if run is None:
        run = tracer.default_run()
    if current is not None and current.run is None:
        current.attach(run)
    return run, current


def _reset(variable: ContextVar[_T], token: Token[_T]) -> None:
    # An async generator can be closed in another context, where there is nothing to undo
    with contextlib.suppress(ValueError):
        variable.reset(token)
