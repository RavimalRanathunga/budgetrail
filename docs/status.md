# Project status

What Budgetrail can do today on `main`, for anyone working on the project or new to it. Every pull request that changes this also updates this file.

The full plan is in the [specification](spec.md) and [system design](system-design.md), and the work ahead is in the [issues](https://github.com/RavimalRanathunga/budgetrail/issues).

## In short

Budgetrail records every call an app makes to Claude, works out what it cost, and stops a run that goes over its budget. It cannot run evals or block pull requests yet.

It is not on PyPI yet. It has been tested against a fake Anthropic API, but not yet against the real one.

| Area | State |
|---|---|
| Tracing of calls, steps and runs | Works |
| Cost and per-run budgets | Works |
| Providers | Anthropic only, without streaming |
| Evals: datasets, scorers, `budgetrail run` and `compare` | Not started |
| GitHub Action that blocks a pull request | Not started |
| Dashboard | Not started |
| Cache, retry settings, fallback models, Postgres | Not started |

## How a call works

The app calls Budgetrail's client instead of the Anthropic SDK. The client runs inside the app, so there is no server to start.

```mermaid
flowchart TB
    app["<b>Your app</b><br/>llm.messages.create(...)"]
    before{"Budget left<br/>in this run?"}
    refused["<b>BudgetExceeded</b><br/>nothing is sent"]
    sdk["<b>Anthropic SDK</b><br/>sends the call to Claude"]
    cost["<b>Work out the cost</b><br/>tokens x prices.json"]
    store[("<b>Trace store</b><br/>.budgetrail/traces.db")]
    after{"Run now<br/>over budget?"}
    reply["<b>Reply returned</b><br/>unchanged"]
    over["<b>BudgetExceeded</b><br/>with the reply attached"]

    app --> before
    before -->|"no"| refused
    before -->|"yes"| sdk
    sdk --> cost
    cost --> after
    cost -.->|"saved in the background"| store
    after -->|"no"| reply
    after -->|"yes"| over
```

## How a trace is organised

A **run** is one whole task, a **span** is a step inside it, and a **call** is one request to Claude. Spans can also contain other spans. The budget applies to the run.

```mermaid
flowchart TB
    run["<b>Run</b>: answer-question<br/>budget $0.50, spent $0.03"]
    s1["<b>Span</b>: retriever"]
    s2["<b>Span</b>: verifier"]
    c1["<b>Call</b><br/>$0.01"]
    c2["<b>Call</b><br/>$0.01"]
    c3["<b>Call</b><br/>$0.01"]
    run --> s1
    run --> s2
    s1 --> c1
    s2 --> c2
    s2 --> c3
```

## What is implemented

Everything is in `src/budgetrail/`.

| Feature | How it works now | Code |
|---|---|---|
| Client | `Client` and `AsyncClient` wrap `messages.create`, and return Claude's replies and errors unchanged. `stream=True` raises an error. | `client.py` |
| Runs and spans | `with llm.run("name")` and `with span("name")`, or `@span("name")` on a function. Calls outside a run share one default run. | `tracing.py` |
| Trace store | A local SQLite file with prompts, replies, tokens, time and cost, in plain text. If saving fails, the app keeps working. | `store.py` |
| Cost | Token counts times a versioned price list. An unknown price is reported, not counted as zero. | `pricing.py`, `prices.json` |
| Budget | `budget_usd_per_run` stops the run, or only logs a warning with `on_over_budget="warn"`. Calls already in flight still finish, so parallel calls can go over. A model with no known price is refused when the budget is set to stop. | `client.py`, `errors.py` |
| Checks | CI runs lint, type checks and tests on every pull request, on Python 3.10 to 3.13. | `.github/workflows/ci.yml` |

## Try it

Run `uv sync` in the repo, set `ANTHROPIC_API_KEY`, and save this as `try_it.py`. It makes one real, paid call.

```python
from budgetrail import Client, span

with Client(project="my-app", budget_usd_per_run=0.50) as llm:
    with llm.run("first-run") as run, span("greeting"):
        llm.messages.create(
            model="claude-haiku-5-5",
            max_tokens=1000,
            messages=[{"role": "user", "content": "Say hello"}],
        )
    llm.flush()
    print(run.cost_usd, llm.store.list_calls(run.id))
```

Then run `uv run python try_it.py`. There is no viewer yet, so `llm.store` is how to read traces.
