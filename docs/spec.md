# Budgetrail MVP specification

What the MVP is and why. How it is built is in the [system design](system-design.md). The [issues](https://github.com/RavimalRanathunga/budgetrail/issues) and [milestones](https://github.com/RavimalRanathunga/budgetrail/milestones) on GitHub are the roadmap.

## Overview

Budgetrail is an open-source Python toolkit that sits between an app and its model providers. It records every LLM call and agent step, controls cost, and runs eval suites in CI so a prompt or model change that lowers quality cannot merge.

- **Version:** 0.1 draft
- **Owner:** Ravimal Ranathunga
- **Target:** see the [milestones](https://github.com/RavimalRanathunga/budgetrail/milestones) for the schedule
- **First users:** Lumira and Attestly, then other developers through PyPI and GitHub
- **Head start:** the tracing and eval code written for Lumira and Attestly is pulled out into this package, so little is built from zero

## Problem

LLM apps break without throwing errors. A reworded prompt, a new model version or a changed retrieval setting can lower answer quality while every unit test still passes.

- **No regression gate:** most small teams test prompts by trying a few examples by hand, then ship.
- **Agents are opaque:** when a multi-agent run gives a bad answer, nobody can see which agent, tool call or retrieved passage caused it.
- **Cost surprises:** a loop in an agent or a longer prompt can multiply spend, and the bill shows it weeks later.
- **Provider outages:** an app tied to one model fails when that provider has an incident.
- **Existing platforms** solve parts of this but are often hosted services that need an account, send data to a third party, or take a day to set up.

**Opportunity:** a small library and CLI a developer adds in 10 minutes. It traces locally to SQLite or Postgres, runs evals with `pytest`-like ergonomics, and posts a pass or fail with a score diff on the pull request.

## Objectives

The MVP must protect Lumira and Attestly in daily use and be easy enough that a stranger adopts it.

| ID | Objective | Measurable target |
| --- | --- | --- |
| O1 | Fast adoption | From `pip install` to first trace in under 10 minutes, following the README |
| O2 | Low overhead | Under 5 ms added latency per call at p95 (excluding the model call) |
| O3 | Catch regressions | A seeded bad prompt in Lumira or Attestly fails CI in 100% of test runs |
| O4 | Explain agent runs | Any Attestly answer can be opened as a step-by-step trace with tool calls, cost and latency |
| O5 | Control cost | Cache hits on repeated eval runs above 80%; hard budget stops a run that exceeds it |
| O6 | Real adoption | Published on PyPI; used by both portfolio apps; 3+ outside users or 50+ GitHub stars |

## Users

The user is a developer shipping an LLM or agent feature in Python who wants guardrails without adopting a platform.

| Persona | Who | Main need | What they do in Budgetrail |
| --- | --- | --- | --- |
| AI engineer (primary) | Builds RAG or agent features at a startup | Know a change didn't make things worse | Wrap the client, write eval cases, add the GitHub Action |
| Indie developer | Solo builder of an LLM side product | Keep model spend predictable | Set budgets, turn on caching, read the cost dashboard |
| Tech lead | Reviews AI pull requests | See the quality impact of a change in the PR | Read the score diff comment, open failing cases |
| You (dogfooding) | Owner of Lumira and Attestly | One place for traces and evals across both apps | Everything above |

## Scope

The MVP is a Python library, a CLI, a GitHub Action and a small local dashboard. It is self-hosted; there is no hosted service.

**In scope (MVP)**

- Python client wrapper for at least two model providers, sync and async, with streaming
- Tracing of LLM calls, tool calls and agent spans, stored in SQLite (local) or Postgres
- OpenTelemetry-compatible span format so traces can also go to existing tools
- Response cache keyed on model, messages and parameters
- Retries with backoff, fallback to a second model, per-run and per-day budgets
- Eval framework: datasets in JSONL, scorers (exact match, regex, JSON schema, numeric tolerance, LLM judge, custom Python)
- Agent scorers: tool-call correctness, trajectory match, step count and cost limits
- CLI: `budgetrail run`, `budgetrail compare`, `budgetrail serve`
- GitHub Action that runs the suite, compares with the main branch and comments the diff on the PR
- Dashboard (React + TypeScript) for traces, eval runs and cost

**Out of scope (MVP)**

- Hosted SaaS, accounts, teams and billing
- TypeScript or other language SDKs
- Prompt management UI and prompt editing
- Online evaluation of production traffic at scale
- Fine-tuning or dataset labelling tools

**Later (post-MVP)**

- TypeScript SDK
- Turning failed production traces into eval cases with one click
- Online sampling: score a share of live traffic with the same scorers
- MCP server so coding agents can query traces and eval results

## Functional requirements

Must items make the MVP; Should items ship if time allows; Could items wait.

| ID | Area | Requirement | Priority |
| --- | --- | --- | --- |
| FR-01 | Client | `budgetrail.Client` wraps provider SDKs behind one call shape for chat, tool calls, structured output and images | Must |
| FR-02 | Tracing | Every call records model, prompt version, messages hash, tokens in and out, cost, latency, status and error | Must |
| FR-03 | Spans | `with budgetrail.span("verifier")` groups calls into agent steps; spans nest into a run tree | Must |
| FR-04 | Tool calls | Tool name, arguments, result size and duration are recorded inside the span | Must |
| FR-05 | Redaction | Users can redact fields or store hashes only, per project | Should |
| FR-06 | Storage | SQLite by default, Postgres by connection string; OpenTelemetry export optional | Must |
| FR-07 | Cache | Exact-match response cache with TTL; on by default in eval runs, opt-in in production | Must |
| FR-08 | Reliability | Retries with exponential backoff on rate limits and 5xx; ordered fallback list of models | Must |
| FR-09 | Budgets | Per-run and per-day spend limits; a run over budget raises `BudgetExceeded` | Must |
| FR-10 | Pricing table | Versioned model price table, overridable in config | Must |
| FR-11 | Datasets | Eval cases in JSONL: input, expected output or reference, tags | Must |
| FR-12 | Scorers | Built-in: exact, regex, JSON schema, numeric tolerance, citation overlap, LLM judge with rubric; custom Python functions | Must |
| FR-13 | Agent scorers | Tool-call match, trajectory match (ordered or unordered), max steps, max cost per case | Must |
| FR-14 | Runs | `budgetrail run suite.yaml` runs cases in parallel, stores results with git SHA, model and prompt versions | Must |
| FR-15 | Compare | `budgetrail compare main HEAD` shows per-metric deltas and the cases that flipped from pass to fail | Must |
| FR-16 | Thresholds | Suite fails when a metric drops below an absolute floor or by more than a set delta | Must |
| FR-17 | GitHub Action | Runs the suite, posts a PR comment with a score table and links to failing cases, sets the check status | Must |
| FR-18 | Dashboard | `budgetrail serve` opens a local UI: trace list, run tree view, eval runs, cost by model and by day | Must |
| FR-19 | Judge calibration | Command to score the LLM judge against hand labels and report agreement | Should |
| FR-20 | Repeat runs | Run each case N times and report pass rate and variance, for non-deterministic agents | Should |
| FR-21 | Trace to case | Save a trace from the dashboard as a new eval case | Could |

## Non-functional requirements

A tool in every model call must never be the reason an app breaks.

| ID | Category | Requirement |
| --- | --- | --- |
| NFR-01 | Fail open | If trace storage fails, the model call still succeeds; the error is logged once |
| NFR-02 | Overhead | Under 5 ms p95 added per call; trace writes happen in a background thread |
| NFR-03 | Privacy | Data stays in the user's database; no telemetry to any outside service |
| NFR-04 | Reproducibility | Each eval result stores git SHA, model, prompt version, scorer version and seed |
| NFR-05 | Determinism in CI | Cached and recorded responses let CI run without API keys for forks |
| NFR-06 | Compatibility | Python 3.10 to 3.13; Linux, macOS and Windows |
| NFR-07 | Footprint | Core package has 3 or fewer required dependencies; provider SDKs are optional extras |
| NFR-08 | Typing | Fully typed public API; passes mypy strict |
| NFR-09 | Testing | 85% or more coverage on core; tests use fake providers |
| NFR-10 | Docs | README quick start, one example per scorer, and a guide for agent evals |
| NFR-11 | Licence | MIT or Apache 2.0 |

## Risks, assumptions and open questions

The main risk is building a weaker copy of existing tools, so Budgetrail competes on setup time, local-first storage and agent-aware CI gates.

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Crowded space; developers already use an observability platform | High | OpenTelemetry export so it works beside them; lead with the CI gate, not the dashboard |
| LLM judge scores are noisy, so gates flap | Medium | Judge calibration command; repeats; gate on deltas over a margin |
| Provider APIs change and break the wrapper | Medium | Thin adapters per provider; contract tests on recorded responses |
| Scope grows into a platform | Medium | No hosted service, no accounts in the MVP |
| 20 hours is not enough for library, Action and dashboard | Medium | Dashboard last and minimal (trace list and run tree); the Action's PR comment is the main UI |

**Assumptions**

- The tracing and eval code from Lumira and Attestly is in good enough shape to extract.
- Target users run CI on GitHub Actions.

**Open questions**

- [ ] Is there a trademark conflict with the name Budgetrail?
- [ ] Wrap provider SDKs, or proxy HTTP so it works with any client?
- [ ] Where to find the first outside users: Python AI communities, Hacker News Show HN, or Reddit?

## Definition of done

The MVP is done when a stranger can install it from PyPI, gate a pull request on an eval suite, and both portfolio apps depend on it.

- [ ] Version 0.1.0 published on PyPI; GitHub Action published
- [ ] Lumira and Attestly import Budgetrail from PyPI, not from copied code
- [ ] Both apps' CI fails on a seeded bad prompt and passes when it is reverted
- [ ] An Attestly run opens in the dashboard as a run tree with per-agent cost
- [ ] Overhead benchmark under 5 ms p95, results in the README
- [ ] README quick start tested by one person who has never seen the project
- [ ] Docs for every scorer and one agent-eval guide
- [ ] Show HN or similar launch post; 3+ outside users or 50+ stars
