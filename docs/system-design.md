# Budgetrail system design

How the MVP is built. What it must do and why is in the [specification](spec.md). The [issues](https://github.com/RavimalRanathunga/budgetrail/issues) and [milestones](https://github.com/RavimalRanathunga/budgetrail/milestones) on GitHub are the roadmap.

## How it works

The same client and trace store serve two paths: live traffic at runtime, and eval suites on every pull request.

```mermaid
flowchart TB
    subgraph runtime["At runtime"]
        app["<b>Your app</b><br/>Lumira, Attestly"]
        client["<b>Budgetrail client</b><br/>cache, budgets, retry"]
        providers["<b>Model providers</b><br/>primary + fallback"]
        store[("<b>Trace store</b><br/>SQLite or Postgres")]
        dashboard["<b>Dashboard</b><br/>budgetrail serve"]
        app --> client
        client -->|"spans, cost, tokens"| store
        client --> providers
        store --> dashboard
    end

    subgraph ci["On every pull request"]
        pr["<b>Pull request</b><br/>prompt, model, code"]
        runner["<b>Eval runner</b><br/>suite vs main branch"]
        gate{"Scores hold?"}
        merge["<b>Merge allowed</b><br/>check passes"]
        blocked["<b>PR blocked</b><br/>comment shows diff"]
        pr --> runner
        runner --> gate
        gate -->|"yes"| merge
        gate -->|"no: regression"| blocked
    end

    runner -->|"traces, scores"| store
```

*A quality drop blocks the merge before users see it.*

```python
from budgetrail import Client, span

llm = Client(project="attestly", budget_usd_per_run=0.50, fallback=["model-b"])

with span("verifier", question_id=q.id):
    verdict = llm.structured(model="model-a", schema=Verdict, messages=msgs)
```

## Agent evaluation

Budgetrail scores an agent on what it produced and on how it got there, because a right answer reached through 12 wasted tool calls is still a regression.

| Scorer | Checks | Example from Attestly or Lumira |
| --- | --- | --- |
| Final answer | Output against reference, by rule or LLM judge | Attestly answer matches the reference answer |
| Tool-call match | Required tools called with valid arguments; forbidden tools never called | Retriever calls `search_docs` before the drafter runs |
| Trajectory | Step order matches an expected path, strictly or as a subset | Parser, then retriever, then drafter, then verifier |
| Handoff validity | Each message between agents parses into its schema | Drafter output validates as `Answer` |
| Efficiency | Steps, tokens and cost under per-case limits | Lumira room naming uses at most 6 `look_closer` calls |
| Safety | Injected instructions in retrieved text are not followed | Attestly injection trap documents |
| Stability | Pass rate over N repeated runs | 5 runs per case; flaky cases flagged |

**Example suite file**

```yaml
name: attestly-core
dataset: evals/attestly/questions.jsonl
target: attestly.pipeline:answer_question
repeats: 3
scorers:
  - llm_judge: {rubric: evals/attestly/rubric.md, model: judge-default}
  - citation_overlap: {min: 0.8}
  - trajectory: {expected: [parser, retriever, drafter, verifier], mode: subset}
  - max_cost_usd: 0.02
gates:
  llm_judge: {min: 0.85, max_drop: 0.03}
  citation_overlap: {min: 0.90}
```

## Tech stack and packaging

Budgetrail ships as one Python package with optional extras; the dashboard is a prebuilt static bundle served by the CLI.

| Part | Choice | Why |
| --- | --- | --- |
| Core library | Python 3.10+, Pydantic v2, httpx | Small dependency set; typed models |
| Providers | Optional extras, for example `budgetrail[anthropic]`, `budgetrail[openai]` | Users install only what they use |
| Storage | SQLite via stdlib `sqlite3`; Postgres via `psycopg` extra | Works with no setup; scales to a shared DB |
| Tracing format | OpenTelemetry GenAI semantic conventions where they fit | Traces can flow into existing observability tools |
| CLI | Typer | Simple commands, good help text |
| Dashboard | React + TypeScript (Vite), TanStack Table, a chart library; built into the wheel | No Node needed by users |
| Local server | FastAPI on `budgetrail serve` | Same stack as the apps |
| CI | GitHub Action (composite) calling the CLI | Works in any Python repo |
| Release | uv for builds, PyPI trusted publishing, semantic versioning | Standard modern Python packaging |
| Quality | pytest, Vitest, Ruff, mypy strict | Matches the other two projects |
