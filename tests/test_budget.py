from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

import pytest
from conftest import HELLO, FakeAPI, reply

from budgetrail import (
    BudgetExceeded,
    Client,
    ModelPrice,
    PriceTable,
    SQLiteStore,
    UnknownPriceError,
)
from budgetrail.store import Record

MakeClient = Callable[..., Client]
UNKNOWN = {**HELLO, "model": "some-model"}


def test_a_run_reports_its_total_cost(make_client: MakeClient, store: SQLiteStore) -> None:
    llm = make_client()
    with llm.run("two calls") as run:
        llm.messages.create(**HELLO)
        llm.messages.create(**HELLO)
    llm.flush()
    assert run.cost_usd == Decimal("0.012")
    assert sum(call.cost_usd or 0 for call in store.list_calls(run.id)) == run.cost_usd


def test_a_tiny_budget_stops_the_run(
    make_client: MakeClient, api: FakeAPI, store: SQLiteStore
) -> None:
    llm = make_client(budget_usd_per_run=0.001)
    with pytest.raises(BudgetExceeded) as caught, llm.run("tiny") as run:
        llm.messages.create(**HELLO)
    assert str(caught.value) == "run 'tiny' has spent $0.006 of its $0.001 budget"
    # The response was paid for, so it is not lost, and its call is in the trace
    assert caught.value.response.content[0].text == "Hi there"
    llm.flush()
    assert len(store.list_calls(run.id)) == 1
    assert len(api.requests) == 1


def test_catching_the_error_does_not_allow_more_calls(
    make_client: MakeClient, api: FakeAPI
) -> None:
    llm = make_client(budget_usd_per_run="0.001")
    with llm.run("stubborn"):
        with pytest.raises(BudgetExceeded):
            llm.messages.create(**HELLO)
        with pytest.raises(BudgetExceeded, match="no request was sent") as caught:
            llm.messages.create(**HELLO)
    assert caught.value.response is None
    assert len(api.requests) == 1


def test_each_run_has_its_own_budget(make_client: MakeClient) -> None:
    llm = make_client(budget_usd_per_run=0.01)
    for _ in range(3):
        with llm.run("one call"):
            llm.messages.create(**HELLO)


def test_calls_outside_a_run_share_one_budget(make_client: MakeClient) -> None:
    llm = make_client(budget_usd_per_run=0.01)
    llm.messages.create(**HELLO)
    with pytest.raises(BudgetExceeded):
        llm.messages.create(**HELLO)


def test_warn_logs_once_and_continues(
    make_client: MakeClient, caplog: pytest.LogCaptureFixture
) -> None:
    llm = make_client(budget_usd_per_run=0.001, on_over_budget="warn")
    with llm.run("relaxed"):
        llm.messages.create(**HELLO)
        llm.messages.create(**HELLO)
    [record] = caplog.records
    assert record.getMessage() == "run 'relaxed' has spent $0.006 of its $0.001 budget"


def test_the_budget_holds_when_the_store_is_broken(make_client: MakeClient) -> None:
    class BrokenStore(SQLiteStore):
        def save(self, record: Record) -> None:
            raise OSError("disk full")

    llm = make_client(budget_usd_per_run=0.001, store=BrokenStore("unused.db"))
    with pytest.raises(BudgetExceeded):
        llm.messages.create(**HELLO)


def test_a_budget_needs_a_known_price(make_client: MakeClient, api: FakeAPI) -> None:
    with pytest.raises(UnknownPriceError, match="some-model"):
        make_client(budget_usd_per_run=1).messages.create(**UNKNOWN)
    assert api.requests == []


def test_an_unpriced_response_blocks_the_rest_of_a_budgeted_run(
    make_client: MakeClient, api: FakeAPI
) -> None:
    api.respond = lambda: reply(model="claude-haiku-4-5", speed="fast")
    llm = make_client(budget_usd_per_run=1)
    with llm.run("surprise"):
        llm.messages.create(**HELLO)
        with pytest.raises(UnknownPriceError, match="surprise"):
            llm.messages.create(**HELLO)


def test_unknown_prices_are_reported_without_a_budget(
    make_client: MakeClient, api: FakeAPI, caplog: pytest.LogCaptureFixture
) -> None:
    api.respond = lambda: reply(model="some-model")
    llm = make_client()
    with llm.run("unpriced") as run:
        llm.messages.create(**UNKNOWN)
    assert (run.cost_usd, run.unpriced_calls) == (Decimal(0), 1)
    assert "No price for a call to 'some-model'" in caplog.text


def test_a_custom_price_is_used(make_client: MakeClient, api: FakeAPI) -> None:
    api.respond = lambda: reply(model="served-under-another-name")
    rate = Decimal(1000)
    price = ModelPrice(rate, rate, rate, rate, rate)
    llm = make_client(
        prices=PriceTable.default().with_models({"some-model": price}), budget_usd_per_run=2
    )
    with llm.run("custom") as run:
        llm.messages.create(**UNKNOWN)
    assert run.cost_usd == Decimal("1.1")


@pytest.mark.parametrize("budget", [-1, "nan"])
def test_a_bad_budget_is_rejected(make_client: MakeClient, budget: object) -> None:
    with pytest.raises(ValueError, match="budget_usd_per_run"):
        make_client(budget_usd_per_run=budget)
