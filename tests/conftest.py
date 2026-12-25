from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import anthropic
import httpx2
import pytest

from budgetrail import AsyncClient, Client, SQLiteStore

MODEL = "claude-opus-5-6"
HELLO: Any = {
    "model": MODEL,
    "max_tokens": 100,
    "messages": [{"role": "user", "content": "Hello"}],
}


def reply(model: str = MODEL, status: int = 200, **usage: Any) -> httpx2.Response:
    """An API response. By default it costs 1000 x $4 + 100 x $20 per million: $0.006."""
    if status != 200:
        error = {"type": "invalid_request_error", "message": "bad request"}
        return httpx2.Response(status, json={"type": "error", "error": error})
    return httpx2.Response(
        200,
        json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": "Hi there"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": 100, **usage},
        },
    )


class FakeAPI:
    """The Anthropic API behind real SDK clients. Set `respond` to change what it answers."""

    def __init__(self) -> None:
        self.requests: list[Any] = []
        self.respond: Callable[[], httpx2.Response] = reply

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        return self.respond()

    def sync_sdk(self) -> anthropic.Anthropic:
        http = anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(self.handle))
        return anthropic.Anthropic(api_key="test", max_retries=0, http_client=http)

    def async_sdk(self) -> anthropic.AsyncAnthropic:
        http = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(self.handle))
        return anthropic.AsyncAnthropic(api_key="test", max_retries=0, http_client=http)


@pytest.fixture
def api() -> FakeAPI:
    return FakeAPI()


@pytest.fixture
def store(tmp_path: Path) -> Iterator[SQLiteStore]:
    store = SQLiteStore(tmp_path / "traces.db")
    yield store
    store.close()


@pytest.fixture
def make_client(api: FakeAPI, store: SQLiteStore) -> Iterator[Callable[..., Client]]:
    clients: list[Client] = []

    def make(**options: Any) -> Client:
        client = Client(**{"store": store, "anthropic_client": api.sync_sdk(), **options})
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.close()
        client.anthropic.close()


@pytest.fixture
def make_async_client(api: FakeAPI, store: SQLiteStore) -> Callable[..., AsyncClient]:
    def make(**options: Any) -> AsyncClient:
        return AsyncClient(**{"store": store, "anthropic_client": api.async_sdk(), **options})

    return make
