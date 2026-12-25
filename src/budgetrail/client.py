"""Anthropic clients that record every call, with its cost, and enforce a budget."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal

from budgetrail.errors import BudgetExceeded, UnknownPriceError
from budgetrail.pricing import PriceTable, TokenUsage
from budgetrail.store import CallRecord, SQLiteStore, Store
from budgetrail.tracing import Run, Span, Tracer, describe, locate, now

if TYPE_CHECKING:
    from collections.abc import Mapping

    import anthropic
    from anthropic.types import Message, Usage
    from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
    from typing_extensions import Unpack

    class CreateParams(MessageCreateParamsNonStreaming, total=False):
        """What `anthropic.Anthropic().messages.create` accepts, without streaming."""

        extra_headers: Mapping[str, str] | None
        extra_query: Mapping[str, object] | None
        extra_body: object | None
        timeout: float | anthropic.Timeout | None


logger = logging.getLogger("budgetrail")

OnOverBudget = Literal["stop", "warn"]

# Left out of the stored request: they are not part of the prompt and can hold credentials
_NOT_STORED = frozenset({"extra_headers", "extra_query", "extra_body", "timeout"})


class _Recorder:
    """What the sync and async clients share: everything except the request itself."""

    def __init__(
        self,
        project: str,
        budget_usd_per_run: Decimal | float | str | None,
        on_over_budget: OnOverBudget,
        store: Store | None,
        prices: PriceTable | None,
    ) -> None:
        if on_over_budget not in ("stop", "warn"):
            raise ValueError("on_over_budget must be 'stop' or 'warn'")
        # str() first, so that a budget of 0.1 is exactly 0.1
        self.budget = None if budget_usd_per_run is None else Decimal(str(budget_usd_per_run))
        if self.budget is not None and not (self.budget.is_finite() and self.budget >= 0):
            raise ValueError("budget_usd_per_run must be zero or more")
        self.stops = on_over_budget == "stop"
        self.prices = PriceTable.default() if prices is None else prices
        self.tracer = Tracer(project, SQLiteStore() if store is None else store)
        self._warned: set[str] = set()

    def begin(self, params: dict[str, Any], prompt_version: str | None) -> _Call:
        unset = (_sdk().Omit, _sdk().NotGiven)
        for name in [name for name, value in params.items() if isinstance(value, unset)]:
            del params[name]
        if params.get("stream"):
            raise NotImplementedError(
                "Budgetrail does not trace streamed responses yet. Leave out `stream`, or stream "
                "through the untraced client at `.anthropic`."
            )
        for name in ("messages", "system", "tools"):
            # The SDK takes any iterable; reading a generator here would leave it empty for the SDK
            if name in params and not isinstance(params[name], (str, list, tuple)):
                params[name] = list(params[name])
        model = str(params.get("model"))
        run, span = locate(self.tracer)
        self._check_before(run, model)
        # Copied now because callers often append to the same list of messages afterwards
        messages = _to_json(params.get("messages"))
        settings = _to_json(
            {k: v for k, v in params.items() if k != "messages" and k not in _NOT_STORED}
        )
        return _Call(
            recorder=self,
            run=run,
            span=span,
            model=model,
            prompt_version=prompt_version,
            # Joined as text so that a long prompt is turned into JSON only once
            request=messages and settings and f'{{"messages": {messages}, "settings": {settings}}}',
            messages_hash=messages and hashlib.sha256(messages.encode()).hexdigest(),
            started_at=now(),
            clock=time.perf_counter(),
        )

    def _check_before(self, run: Run, model: str) -> None:
        if self.budget is None or not self.stops:
            return
        if run.cost_usd >= self.budget:
            raise BudgetExceeded(run.name, run.cost_usd, self.budget)
        if self.prices.find(model) is None:
            raise UnknownPriceError(
                f"no price for model {model!r}, so its budget cannot be enforced. "
                "Add one with `prices=PriceTable.default().with_models({...})`."
            )
        if run.unpriced_calls:
            raise UnknownPriceError(
                f"run {run.name!r} has {run.unpriced_calls} call(s) with no known price, "
                "so its budget cannot be enforced"
            )

    def check_after(self, run: Run, response: Message) -> None:
        if self.budget is None or run.cost_usd <= self.budget:
            return
        error = BudgetExceeded(run.name, run.cost_usd, self.budget, response)
        if self.stops:
            raise error
        self.warn_once(f"over budget {run.id}", str(error))

    def warn_once(self, key: str, message: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            logger.warning(message)


@dataclass(frozen=True)
class _Call:
    """A request that has been sent and not answered yet."""

    recorder: _Recorder
    run: Run
    span: Span | None
    model: str
    prompt_version: str | None
    request: str | None
    messages_hash: str | None
    started_at: datetime
    clock: float

    def fail(self, error: BaseException) -> None:
        self._save(status="error", error=describe(error))

    def finish(self, response: Message) -> None:
        """Record the response, then raise `BudgetExceeded` if it took the run over budget."""
        latency_ms = self._elapsed_ms()
        cost: Decimal | None = None
        details: dict[str, Any] = {}
        try:
            usage = _read_usage(response.usage)
            prices = self.recorder.prices
            cost = prices.cost(response.model, usage)
            if cost is None and prices.find(response.model) is None:
                cost = prices.cost(self.model, usage)
            details = {
                "response_model": response.model,
                "output": _to_json(response.content),
                "stop_reason": response.stop_reason,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cache_read_tokens": usage.cache_read_tokens,
                "cache_write_5m_tokens": usage.cache_write_5m_tokens,
                "cache_write_1h_tokens": usage.cache_write_1h_tokens,
                "cost_usd": cost,
                "price_version": None if cost is None else prices.version,
            }
        except Exception:
            # The caller has paid for this response, so it is returned whatever happens here
            logger.exception("Could not read a response for its trace")
        self.run.add_cost(cost)
        self._save(status="ok", latency_ms=latency_ms, **details)
        if cost is None:
            self.recorder.warn_once(
                f"unpriced {self.model}",
                f"No price for a call to {self.model!r}, so it is missing from the run's cost",
            )
        self.recorder.check_after(self.run, response)

    def _elapsed_ms(self) -> float:
        return (time.perf_counter() - self.clock) * 1000

    def _save(self, **details: Any) -> None:
        details.setdefault("latency_ms", self._elapsed_ms())
        self.run.tracer.writer.save(
            CallRecord(
                id=secrets.token_hex(8),
                run_id=self.run.id,
                span_id=None if self.span is None else self.span.id,
                provider="anthropic",
                model=self.model,
                started_at=self.started_at,
                prompt_version=self.prompt_version,
                request=self.request,
                messages_hash=self.messages_hash,
                **details,
            )
        )


class Messages:
    """The traced part of the Messages API."""

    def __init__(self, recorder: _Recorder, anthropic_client: anthropic.Anthropic) -> None:
        self._recorder = recorder
        self._anthropic = anthropic_client

    def create(
        self, *, prompt_version: str | None = None, **params: Unpack[CreateParams]
    ) -> Message:
        """Call `messages.create` and record it. Takes the SDK's parameters, returns its response.

        `prompt_version` is your own label for the prompt. It is stored and not sent.
        """
        arguments: dict[str, Any] = dict(params)
        call = self._recorder.begin(arguments, prompt_version)
        try:
            response: Message = self._anthropic.messages.create(**arguments)
        except BaseException as error:
            call.fail(error)
            raise
        call.finish(response)
        return response


class AsyncMessages:
    """The traced part of the Messages API, for async code."""

    def __init__(self, recorder: _Recorder, anthropic_client: anthropic.AsyncAnthropic) -> None:
        self._recorder = recorder
        self._anthropic = anthropic_client

    async def create(
        self, *, prompt_version: str | None = None, **params: Unpack[CreateParams]
    ) -> Message:
        """The async form of `Messages.create`."""
        arguments: dict[str, Any] = dict(params)
        call = self._recorder.begin(arguments, prompt_version)
        try:
            response: Message = await self._anthropic.messages.create(**arguments)
        except BaseException as error:  # includes cancellation
            call.fail(error)
            raise
        call.finish(response)
        return response


class _BaseClient:
    def __init__(self, recorder: _Recorder) -> None:
        self._recorder = recorder

    @property
    def store(self) -> Store:
        """Where the traces are. Call `flush()` before you read from it."""
        return self._recorder.tracer.store

    def run(self, name: str) -> Run:
        """Start a run: `with client.run("answer-question") as run: ...`.

        The budget applies to each run on its own. Calls made outside any run share one run, which
        lasts as long as the client. That includes calls from threads you start inside the run,
        unless you start them with `contextvars.copy_context().run`. Async tasks need nothing.
        """
        return Run(self._recorder.tracer, name)

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until the traces so far are saved. False if that took longer than `timeout`."""
        return self._recorder.tracer.writer.flush(timeout)


class Client(_BaseClient):
    """An Anthropic client that traces every call and keeps each run within a budget.

        llm = Client(project="attestly", budget_usd_per_run=0.50)
        with llm.run("answer-question") as run:
            llm.messages.create(model="claude-opus-5-6", max_tokens=16000, messages=[...])
        print(run.cost_usd)

    A run that goes over its budget raises `BudgetExceeded` after the call that crossed the limit,
    or logs a warning if `on_over_budget` is "warn". Calls that are already in flight at that point
    still finish, so parallel calls can overshoot by what they cost.

    Prompts and outputs are stored in plain text in `store`, a local SQLite file by default.
    """

    def __init__(
        self,
        project: str = "default",
        *,
        budget_usd_per_run: Decimal | float | str | None = None,
        on_over_budget: OnOverBudget = "stop",
        store: Store | None = None,
        prices: PriceTable | None = None,
        anthropic_client: anthropic.Anthropic | None = None,
    ) -> None:
        self.anthropic = anthropic_client or _sdk().Anthropic()
        """The Anthropic client underneath. Calls made on it directly are not traced."""
        self._owns_anthropic = anthropic_client is None
        super().__init__(
            _Recorder(project, budget_usd_per_run, on_over_budget, store, prices),
        )
        self.messages = Messages(self._recorder, self.anthropic)

    def close(self) -> None:
        """Save the remaining traces and close the store."""
        self._recorder.tracer.close()
        if self._owns_anthropic:
            self.anthropic.close()

    def __enter__(self) -> Client:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


class AsyncClient(_BaseClient):
    """The async form of `Client`. `run()` and `span()` are used with a plain `with`."""

    def __init__(
        self,
        project: str = "default",
        *,
        budget_usd_per_run: Decimal | float | str | None = None,
        on_over_budget: OnOverBudget = "stop",
        store: Store | None = None,
        prices: PriceTable | None = None,
        anthropic_client: anthropic.AsyncAnthropic | None = None,
    ) -> None:
        self.anthropic = anthropic_client or _sdk().AsyncAnthropic()
        """The Anthropic client underneath. Calls made on it directly are not traced."""
        self._owns_anthropic = anthropic_client is None
        super().__init__(
            _Recorder(project, budget_usd_per_run, on_over_budget, store, prices),
        )
        self.messages = AsyncMessages(self._recorder, self.anthropic)

    async def close(self) -> None:
        """Save the remaining traces and close the store."""
        await asyncio.to_thread(self._recorder.tracer.close)
        if self._owns_anthropic:
            await self.anthropic.close()

    async def __aenter__(self) -> AsyncClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()


def _sdk() -> Any:
    try:
        import anthropic
    except ImportError as error:
        raise ImportError(
            "Budgetrail's client needs the Anthropic SDK: install the `anthropic` extra"
        ) from error
    return anthropic


def _read_usage(usage: Usage) -> TokenUsage:
    written = usage.cache_creation_input_tokens or 0
    written_1h = usage.cache_creation.ephemeral_1h_input_tokens if usage.cache_creation else 0
    return TokenUsage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_input_tokens or 0,
        cache_write_5m_tokens=written - written_1h,
        cache_write_1h_tokens=written_1h,
        web_searches=usage.server_tool_use.web_search_requests if usage.server_tool_use else 0,
        fast=usage.speed == "fast",
        us_only=usage.inference_geo == "us",
    )


def _to_json(value: Any) -> str | None:
    try:
        return json.dumps(value, default=_jsonable, sort_keys=True)
    except Exception:
        logger.exception("Could not copy a request or response for its trace")
        return None


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):  # content blocks from an earlier response
        return value.model_dump(mode="json", exclude_none=True)
    return repr(value)
