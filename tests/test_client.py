from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import anthropic
import httpx2
import pytest
from anthropic.types import Message, TextBlock
from conftest import HELLO, MODEL, FakeAPI, reply

from budgetrail import AsyncClient, CallRecord, Client, PriceTable, SQLiteStore, span
from budgetrail.store import Record

HELLO_STORED = {
    "messages": HELLO["messages"],
    "settings": {"model": MODEL, "max_tokens": 100},
}
MakeClient = Callable[..., Client]
MakeAsyncClient = Callable[..., AsyncClient]


def check_hello(response: Message, call: CallRecord) -> None:
    assert isinstance(response, Message)
    assert isinstance(response.content[0], TextBlock)
    assert response.content[0].text == "Hi there"
    assert (call.provider, call.model, call.response_model) == ("anthropic", MODEL, MODEL)
    assert (call.status, call.error, call.stop_reason) == ("ok", None, "end_turn")
    assert (call.input_tokens, call.output_tokens) == (1000, 100)
    assert call.latency_ms > 0
    assert call.request is not None and json.loads(call.request) == HELLO_STORED
    assert call.output is not None and json.loads(call.output)[0]["text"] == "Hi there"
    assert call.cost_usd == Decimal("0.006")
    assert call.price_version == PriceTable.default().version


def test_sync_call(make_client: MakeClient, api: FakeAPI, store: SQLiteStore) -> None:
    llm = make_client()
    with llm.run("hello") as run:
        response = llm.messages.create(**HELLO)
    assert llm.flush()
    [call] = store.list_calls(run.id)
    check_hello(response, call)
    assert api.requests == [HELLO]


def test_async_call(make_async_client: MakeAsyncClient, store: SQLiteStore) -> None:
    async def main() -> tuple[str, Message]:
        async with make_async_client() as llm:
            with llm.run("hello") as run:
                response = await llm.messages.create(**HELLO)
            await llm.anthropic.close()
            return run.id, response

    run_id, response = asyncio.run(main())
    [call] = store.list_calls(run_id)
    check_hello(response, call)


def test_an_api_error_is_recorded_and_raised(
    make_client: MakeClient, api: FakeAPI, store: SQLiteStore
) -> None:
    api.respond = lambda: reply(status=400)
    llm = make_client()
    with pytest.raises(anthropic.BadRequestError), llm.run("bad") as run:
        llm.messages.create(**HELLO)
    llm.flush()
    [call] = store.list_calls(run.id)
    assert call.status == "error"
    assert call.error is not None and call.error.startswith("BadRequestError: ")
    assert (call.output, call.cost_usd) == (None, None)
    assert run.unpriced_calls == 0
    saved = store.get_run(run.id)
    assert saved is not None and saved.status == "error"


def test_a_cancelled_async_call_is_recorded(
    make_async_client: MakeAsyncClient, store: SQLiteStore
) -> None:
    async def hang(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(60)
        return reply()

    async def main() -> str:
        http = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(hang))
        sdk = anthropic.AsyncAnthropic(api_key="test", http_client=http)
        async with sdk, make_async_client(anthropic_client=sdk) as llm:
            with llm.run("slow") as run, pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(llm.messages.create(**HELLO), timeout=0.05)
            return run.id

    [call] = store.list_calls(asyncio.run(main()))
    assert call.status == "error"
    assert call.error is not None and call.error.startswith("CancelledError")


def test_the_prompt_is_recorded_as_it_was_sent(make_client: MakeClient, store: SQLiteStore) -> None:
    llm = make_client()
    messages: list[Any] = [{"role": "user", "content": "Hello"}]
    with llm.run("chat") as run:
        first = llm.messages.create(
            model=MODEL,
            max_tokens=100,
            messages=messages,
            prompt_version="v2",
            extra_headers={"x-secret": "hunter2"},
        )
        # The usual way to continue a chat: the same list, with the SDK's own objects in it
        messages.append({"role": "assistant", "content": first.content})
        messages.append({"role": "user", "content": "And again"})
        llm.messages.create(model=MODEL, max_tokens=100, messages=messages)
        llm.messages.create(**HELLO)
    llm.flush()
    one, two, three = store.list_calls(run.id)
    assert one.request is not None and two.request is not None
    assert "hunter2" not in one.request
    assert one.prompt_version == "v2"
    assert len(json.loads(one.request)["messages"]) == 1
    assert json.loads(two.request)["messages"][1]["content"][0]["text"] == "Hi there"
    assert one.messages_hash == three.messages_hash != two.messages_hash


def test_messages_from_a_generator_still_reach_the_api(
    make_client: MakeClient, api: FakeAPI
) -> None:
    make_client().messages.create(**{**HELLO, "messages": (m for m in HELLO["messages"])})
    assert api.requests[0]["messages"] == HELLO["messages"]


def test_parameters_the_sdk_treats_as_unset_are_left_out(
    make_client: MakeClient, api: FakeAPI, store: SQLiteStore
) -> None:
    llm = make_client()
    with llm.run("unset") as run:
        llm.messages.create(
            **HELLO,
            system=anthropic.omit,  # type: ignore[arg-type]
            tools=anthropic.NOT_GIVEN,  # type: ignore[arg-type]
            metadata=anthropic.omit,  # type: ignore[arg-type]
        )
    llm.flush()
    assert api.requests == [HELLO]
    [call] = store.list_calls(run.id)
    assert call.request is not None and json.loads(call.request) == HELLO_STORED


def test_the_same_messages_hash_the_same_as_dicts_and_sdk_objects(
    make_client: MakeClient, store: SQLiteStore
) -> None:
    llm = make_client()
    with llm.run("hashes") as run:
        block = llm.messages.create(**HELLO).content[0]
        for content in ([block], [{"text": "Hi there", "type": "text"}]):
            llm.messages.create(**{**HELLO, "messages": [{"role": "user", "content": content}]})
    llm.flush()
    _, from_sdk, from_dict = store.list_calls(run.id)
    assert from_sdk.messages_hash == from_dict.messages_hash


def test_cached_tokens_are_recorded_and_priced(
    make_client: MakeClient, api: FakeAPI, store: SQLiteStore
) -> None:
    api.respond = lambda: reply(
        cache_read_input_tokens=1_000_000,
        cache_creation_input_tokens=3_000_000,
        cache_creation={
            "ephemeral_5m_input_tokens": 1_000_000,
            "ephemeral_1h_input_tokens": 2_000_000,
        },
        server_tool_use={"web_search_requests": 1, "web_fetch_requests": 0},
        inference_geo="us",
        speed="fast",
    )
    llm = make_client()
    with llm.run("cached") as run:
        llm.messages.create(**HELLO)
    llm.flush()
    [call] = store.list_calls(run.id)
    assert call.cache_read_tokens == 1_000_000
    assert (call.cache_write_5m_tokens, call.cache_write_1h_tokens) == (1_000_000, 2_000_000)
    tokens = Decimal("0.006") + Decimal("0.2") + 5 + 2 * 8
    assert run.cost_usd == call.cost_usd == tokens * 2 * Decimal("1.1") + Decimal("0.01")


def test_streaming_is_refused_and_not_silently_untraced(
    make_client: MakeClient, api: FakeAPI
) -> None:
    with pytest.raises(NotImplementedError, match="stream"):
        make_client().messages.create(**HELLO, stream=True)  # type: ignore[arg-type]
    assert api.requests == []


class BrokenStore(SQLiteStore):
    def save(self, record: Record) -> None:
        raise OSError("disk full")


def test_a_broken_store_does_not_break_calls(
    make_client: MakeClient, caplog: pytest.LogCaptureFixture
) -> None:
    llm = make_client(store=BrokenStore("unused.db"))
    with llm.run("hello") as run, span("step"):
        llm.messages.create(**HELLO)
        llm.messages.create(**HELLO)
    assert llm.flush()
    assert run.cost_usd == Decimal("0.012")
    assert len(caplog.records) == 1
    assert "Could not save a trace" in caplog.text


def test_an_unreadable_response_is_still_returned(
    make_client: MakeClient, api: FakeAPI, store: SQLiteStore
) -> None:
    api.respond = lambda: httpx2.Response(200, json={"content": []})
    llm = make_client()
    with llm.run("odd") as run:
        assert llm.messages.create(**HELLO).content == []
    llm.flush()
    assert [call.status for call in store.list_calls(run.id)] == ["ok"]
    assert run.unpriced_calls == 1
