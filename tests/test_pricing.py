from decimal import Decimal
from pathlib import Path

import pytest

from budgetrail import ModelPrice, PriceTable
from budgetrail.pricing import TokenUsage

TABLE = PriceTable.default()
MILLION = 1_000_000


@pytest.mark.parametrize(
    ("model", "usage", "expected"),
    [
        # The worked example on Anthropic's pricing page, without its session runtime
        (
            "claude-opus-5-6",
            TokenUsage(input_tokens=10_000, cache_read_tokens=40_000, output_tokens=15_000),
            "0.348",
        ),
        ("claude-opus-5-6", TokenUsage(cache_write_5m_tokens=MILLION), "5"),
        ("claude-opus-5-6", TokenUsage(cache_write_1h_tokens=MILLION), "8"),
        ("claude-opus-5", TokenUsage(cache_read_tokens=MILLION), "0.5"),
        ("claude-opus-5-6", TokenUsage(input_tokens=MILLION, fast=True), "8"),
        ("claude-opus-5-6", TokenUsage(input_tokens=MILLION, us_only=True), "4.4"),
        ("claude-opus-5-6", TokenUsage(web_searches=3, us_only=True), "0.03"),
        # The whole prompt decides the Haiku 5.5 price, cached tokens included
        ("claude-haiku-5-5", TokenUsage(input_tokens=100_000), "0.01"),
        ("claude-haiku-5-5", TokenUsage(input_tokens=50_000, cache_read_tokens=50_001), None),
    ],
)
def test_cost(model: str, usage: TokenUsage, expected: str | None) -> None:
    if expected is None:
        expected = str((50_000 * Decimal("0.5") + 50_001 * Decimal("0.05")) / MILLION)
    assert TABLE.cost(model, usage) == Decimal(expected)


def test_model_ids_match_exactly_apart_from_the_snapshot_date() -> None:
    assert TABLE.find("claude-haiku-4-5-20251001") is TABLE.models["claude-haiku-4-5"]
    assert TABLE.find("claude-opus-5-6") is not TABLE.find("claude-opus-5")
    assert TABLE.find("claude-opus-5-6-preview") is None


def test_unknown_prices_are_none_and_not_zero() -> None:
    assert TABLE.cost("some-model", TokenUsage(input_tokens=1)) is None
    assert TABLE.cost("claude-haiku-4-5", TokenUsage(input_tokens=1, fast=True)) is None


def test_prices_can_be_overridden() -> None:
    one = Decimal(1)
    table = TABLE.with_models({"my-model": ModelPrice(one, one, one, one, one)})
    assert table.cost("my-model", TokenUsage(input_tokens=MILLION)) == 1
    assert table.cost("claude-opus-5-6", TokenUsage(input_tokens=MILLION)) == 4
    assert table.version == f"{TABLE.version}+custom"
    assert table.with_models({}).version == table.version


def test_float_prices_are_rejected() -> None:
    with pytest.raises(TypeError, match=r"ModelPrice\.input"):
        ModelPrice(2.5, *[Decimal(1)] * 4)  # type: ignore[arg-type]


def test_a_table_can_be_loaded_from_a_file(tmp_path: Path) -> None:
    path = tmp_path / "prices.json"
    path.write_text(
        '{"version": "mine", "web_search": 0, "us_only_multiplier": 1, "models": {"m": {"input": 1,'
        ' "output": 2, "cache_write_5m": 1, "cache_write_1h": 1, "cache_read": 0.1}}}'
    )
    table = PriceTable.from_file(path)
    assert table.version == "mine"
    assert table.cost("m", TokenUsage(cache_read_tokens=MILLION)) == Decimal("0.1")
