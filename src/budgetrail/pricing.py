"""What a call costs, from a versioned table of model prices."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any

_PER_MTOK = Decimal(1_000_000)
_SNAPSHOT_DATE = re.compile(r"-\d{8}$")


@dataclass(frozen=True)
class TokenUsage:
    """The billable parts of one call. `input_tokens` leaves out cached tokens."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    web_searches: int = 0
    fast: bool = False
    us_only: bool = False

    @property
    def prompt_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_write_5m_tokens
            + self.cache_write_1h_tokens
        )


@dataclass(frozen=True)
class ModelPrice:
    """Prices in USD per million tokens."""

    input: Decimal
    output: Decimal
    cache_write_5m: Decimal
    cache_write_1h: Decimal
    cache_read: Decimal
    fast_multiplier: Decimal | None = None
    """Applied to every rate in fast mode. None if the model has no fast mode price."""
    long_prompt_over: int | None = None
    """Prompts with more tokens than this pay `long_prompt` prices instead."""
    long_prompt: ModelPrice | None = None

    def __post_init__(self) -> None:
        for name in ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read"):
            if not isinstance(getattr(self, name), Decimal):
                raise TypeError(f"ModelPrice.{name} must be a Decimal, such as Decimal('2.50')")


@dataclass(frozen=True)
class PriceTable:
    """Model prices, with a version that is stored on every call they are used for."""

    version: str
    models: Mapping[str, ModelPrice]
    web_search: Decimal
    """USD per web search."""
    us_only_multiplier: Decimal
    """Applied to token prices when inference is pinned to the US."""

    @staticmethod
    @lru_cache(maxsize=1)
    def default() -> PriceTable:
        """The table that ships with Budgetrail."""
        text = resources.files("budgetrail").joinpath("prices.json").read_text(encoding="utf-8")
        return _parse(text)

    @staticmethod
    def from_file(path: str | Path) -> PriceTable:
        """Load a table in the format of Budgetrail's own `prices.json`."""
        return _parse(Path(path).read_text(encoding="utf-8"))

    def with_models(self, models: Mapping[str, ModelPrice]) -> PriceTable:
        """A copy with these models added or replaced. Its version says that it was changed."""
        return replace(
            self,
            version=f"{self.version.removesuffix('+custom')}+custom",
            models={**self.models, **models},
        )

    def find(self, model: str) -> ModelPrice | None:
        """The price of a model ID, with or without its snapshot date."""
        return self.models.get(model) or self.models.get(_SNAPSHOT_DATE.sub("", model))

    def cost(self, model: str, usage: TokenUsage) -> Decimal | None:
        """The cost in USD, or None if the table has no price for this call."""
        price = self.find(model)
        if price is None:
            return None
        if (
            price.long_prompt is not None
            and price.long_prompt_over is not None
            and usage.prompt_tokens > price.long_prompt_over
        ):
            price = price.long_prompt
        tokens = (
            usage.input_tokens * price.input
            + usage.output_tokens * price.output
            + usage.cache_read_tokens * price.cache_read
            + usage.cache_write_5m_tokens * price.cache_write_5m
            + usage.cache_write_1h_tokens * price.cache_write_1h
        ) / _PER_MTOK
        if usage.fast:
            if price.fast_multiplier is None:
                return None
            tokens *= price.fast_multiplier
        if usage.us_only:
            tokens *= self.us_only_multiplier
        return tokens + usage.web_searches * self.web_search


def _parse(text: str) -> PriceTable:
    data = json.loads(text, parse_float=Decimal)
    return PriceTable(
        version=data["version"],
        models={name: _parse_model(entry) for name, entry in data["models"].items()},
        web_search=Decimal(data["web_search"]),
        us_only_multiplier=Decimal(data["us_only_multiplier"]),
    )


def _parse_model(entry: dict[str, Any]) -> ModelPrice:
    values: dict[str, Any] = {
        name: Decimal(value)
        for name, value in entry.items()
        if name not in ("long_prompt", "long_prompt_over")
    }
    if "long_prompt" in entry:
        values["long_prompt"] = _parse_model(entry["long_prompt"])
        values["long_prompt_over"] = entry["long_prompt_over"]
    return ModelPrice(**values)
