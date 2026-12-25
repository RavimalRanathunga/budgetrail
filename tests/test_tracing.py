from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path

import pytest
from conftest import HELLO

from budgetrail import AsyncClient, Client, SQLiteStore, span
from budgetrail.store import DEFAULT_PATH

MakeClient = Callable[..., Client]


def test_a_call_in_a_span_reads_back_with_its_parents(
    make_client: MakeClient, tmp_path: Path
) -> None:
    llm = make_client(project="attestly")
    with llm.run("answer") as run, span("agent"), span("verifier", question_id=7) as inner:
        llm.messages.create(**HELLO)
    llm.close()

    reopened = SQLiteStore(tmp_path / "traces.db")
    saved = reopened.get_run(run.id)
    assert saved is not None and saved.ended_at is not None
    assert (saved.project, saved.name, saved.status) == ("attestly", "answer", "ok")
    agent, verifier = reopened.list_spans(run.id)
    assert (agent.name, agent.parent_id) == ("agent", None)
    assert (verifier.name, verifier.parent_id) == ("verifier", agent.id)
    assert (verifier.attributes, verifier.status) == ({"question_id": 7}, "ok")
    assert verifier.ended_at is not None and verifier.ended_at >= verifier.started_at
    [call] = reopened.list_calls(run.id)
    assert call.span_id == verifier.id == inner.id
    assert reopened.get_run("missing") is None
    reopened.close()


def test_a_failing_span_records_the_error(make_client: MakeClient, store: SQLiteStore) -> None:
    llm = make_client()
    with pytest.raises(KeyError), llm.run("fails") as run, span("step"):
        raise KeyError("x")
    llm.flush()
    [step] = store.list_spans(run.id)
    assert (step.status, step.error) == ("error", "KeyError: 'x'")


def test_spans_without_a_run_join_the_clients_own_run(
    make_client: MakeClient, store: SQLiteStore
) -> None:
    llm = make_client()
    with span("outer") as outer:
        # Finished before any call, so it waits until the client is known
        with span("prepare"), span("read file"):
            pass
        with span("ask"):
            llm.messages.create(**HELLO)
        with span("after"):
            pass
    llm.flush()
    assert outer.run is not None
    spans = store.list_spans(outer.run.id)
    names = {s.id: s.name for s in spans}
    assert {s.name: names.get(s.parent_id or "") for s in spans} == {
        "outer": None,
        "prepare": "outer",
        "read file": "prepare",
        "ask": "outer",
        "after": "outer",
    }
    assert {s.status for s in spans} == {"ok"}
    [call] = store.list_calls(outer.run.id)
    assert names[call.span_id or ""] == "ask"


def test_a_span_that_cannot_be_saved_says_so(caplog: pytest.LogCaptureFixture) -> None:
    with span("lost"), span("child"):
        pass
    [record] = caplog.records
    assert "'lost' was not saved" in record.getMessage()


def test_a_run_inside_a_span_starts_a_new_tree(make_client: MakeClient, store: SQLiteStore) -> None:
    llm = make_client()
    with llm.run("outer") as outer, span("step"):
        with llm.run("inner") as inner, span("inner step"):
            pass
        with span("back in outer"):
            pass
    llm.flush()
    assert [s.parent_id for s in store.list_spans(inner.id)] == [None]
    assert [s.name for s in store.list_spans(outer.id)] == ["step", "back in outer"]


def test_decorated_functions(make_client: MakeClient, store: SQLiteStore) -> None:
    @span("double", kind="tool")
    def double(x: int) -> int:
        return double(x - 1) + 2 if x else 0

    @span("fetch")
    async def fetch() -> str:
        await asyncio.sleep(0)
        return "data"

    llm = make_client()
    with llm.run("tools") as run:
        assert double(2) == 4
        assert asyncio.run(fetch()) == "data"
    llm.flush()
    assert double.__name__ == "double"
    spans = store.list_spans(run.id)
    assert [s.name for s in spans] == ["double", "double", "double", "fetch"]
    assert spans[1].parent_id == spans[0].id
    assert spans[0].attributes == {"kind": "tool"}


def test_generators_cannot_be_decorated() -> None:
    with pytest.raises(TypeError, match="generator"):

        @span("rows")
        def rows() -> Iterator[int]:
            yield 1


def test_concurrent_tasks_keep_their_own_spans(
    make_async_client: Callable[..., AsyncClient], store: SQLiteStore
) -> None:
    async def step(llm: AsyncClient, number: int) -> None:
        with span("step", number=number):
            await asyncio.sleep(0.001 * (number % 3))
            await llm.messages.create(**HELLO, prompt_version=str(number))

    async def main() -> str:
        async with make_async_client() as llm:
            with llm.run("parallel") as run:
                await asyncio.gather(*(step(llm, number) for number in range(10)))
            await llm.anthropic.close()
            return run.id

    run_id = asyncio.run(main())
    numbers = {s.id: s.attributes["number"] for s in store.list_spans(run_id)}
    calls = store.list_calls(run_id)
    assert len(calls) == 10
    assert all(str(numbers[call.span_id or ""]) == call.prompt_version for call in calls)


def test_threads_join_the_run_only_with_a_copied_context(
    make_client: MakeClient, store: SQLiteStore
) -> None:
    llm = make_client()
    with llm.run("threads") as run, ThreadPoolExecutor(1) as pool:
        pool.submit(lambda: llm.messages.create(**HELLO)).result()
        assert run.cost_usd == 0
        pool.submit(copy_context().run, lambda: llm.messages.create(**HELLO)).result()
    llm.flush()
    assert len(store.list_calls(run.id)) == 1


def test_an_async_generator_closed_elsewhere_does_not_raise() -> None:
    async def rows() -> AsyncIterator[int]:
        with span("rows"):
            yield 1

    async def main() -> None:
        generator = rows()
        await asyncio.create_task(anext(generator))  # type: ignore[arg-type]
        await generator.aclose()  # type: ignore[attr-defined]

    asyncio.run(main())


def test_traces_are_saved_when_the_program_just_ends(tmp_path: Path) -> None:
    code = """
import anthropic, httpx2, sys
sys.path.insert(0, sys.argv[1])
from conftest import HELLO, FakeAPI
from budgetrail import Client
llm = Client(anthropic_client=FakeAPI().sync_sdk())
llm.messages.create(**HELLO)
"""
    subprocess.run(
        [sys.executable, "-c", code, str(Path(__file__).parent)], cwd=tmp_path, check=True
    )
    # The default store, with a .gitignore because traces hold prompts
    assert (tmp_path / DEFAULT_PATH).with_name(".gitignore").read_text() == "*\n"
    with sqlite3.connect(tmp_path / DEFAULT_PATH) as connection:
        assert connection.execute("SELECT count(*) FROM calls").fetchone() == (1,)
    connection.close()


def test_a_database_from_a_newer_version_is_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "traces.db"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version = 99")
    connection.close()
    with pytest.raises(RuntimeError, match="schema 99"):
        SQLiteStore(path).get_run("any")


def test_a_closed_client_can_still_save(make_client: MakeClient, store: SQLiteStore) -> None:
    llm = make_client()
    llm.close()
    with llm.run("late") as run:
        pass
    assert llm.flush()
    assert store.get_run(run.id) is not None
