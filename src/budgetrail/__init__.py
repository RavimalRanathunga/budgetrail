"""Budgetrail traces LLM calls and agent steps, controls cost, and gates pull requests on evals.

from budgetrail import Client, span

llm = Client(project="attestly", budget_usd_per_run=0.50)

with llm.run("answer-question") as run:
    with span("verifier", question_id=7):
        llm.messages.create(model="claude-opus-5-6", max_tokens=16000, messages=[...])

print(run.cost_usd)
"""

from budgetrail.client import AsyncClient, Client
from budgetrail.errors import BudgetExceeded, BudgetrailError, UnknownPriceError
from budgetrail.pricing import ModelPrice, PriceTable
from budgetrail.store import CallRecord, RunRecord, SpanRecord, SQLiteStore, Store
from budgetrail.tracing import Run, span

__all__ = [
    "AsyncClient",
    "BudgetExceeded",
    "BudgetrailError",
    "CallRecord",
    "Client",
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
