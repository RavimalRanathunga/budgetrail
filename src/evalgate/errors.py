"""Errors that Evalgate raises. Errors from the model provider pass through unchanged."""

from __future__ import annotations

from decimal import Decimal
from typing import Any


class EvalgateError(Exception):
    """Base class for Evalgate's own errors."""


class BudgetExceeded(EvalgateError):
    """A run has spent its budget.

    `response` is the reply to the call that crossed the limit, which has already been paid for.
    It is None when the budget was spent before the call, so no request was sent.
    """

    def __init__(
        self, run_name: str, spent_usd: Decimal, budget_usd: Decimal, response: Any = None
    ) -> None:
        super().__init__(
            f"run {run_name!r} has spent ${spent_usd:f} of its ${budget_usd:f} budget"
            + (" (no request was sent)" if response is None else "")
        )
        self.run_name = run_name
        self.spent_usd = spent_usd
        self.budget_usd = budget_usd
        self.response = response


class UnknownPriceError(EvalgateError):
    """A budget is set, but it cannot be enforced because a call has no known price."""
