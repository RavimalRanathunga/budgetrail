"""Evalgate traces LLM calls and agent steps, controls cost, and gates pull requests on evals.

from evalgate import Client, span

llm = Client(project="attestly", budget_usd_per_run=0.50)

with llm.run("answer-question") as run:
    with span("verifier", question_id=7):
        llm.messages.create(model="claude-opus-5-6", max_tokens=16000, messages=[...])

print(run.cost_usd)
"""

from evalgate.client import AsyncClient, Client
from evalgate.errors import BudgetExceeded, EvalgateError, UnknownPriceError
from evalgate.pricing import ModelPrice, PriceTable
from evalgate.store import CallRecord, RunRecord, SpanRecord, SQLiteStore, Store
from evalgate.tracing import Run, span

__all__ = [
    "AsyncClient",
    "BudgetExceeded",
    "CallRecord",
    "Client",
    "EvalgateError",
    "ModelPrice",
    "PriceTable",
    "Run",
    "RunRecord",
    "SQLiteStore",
    "SpanRecord",
    "Store",
    "UnknownPriceError",
    "span",
]
