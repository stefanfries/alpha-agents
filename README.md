# Alpha Agents

A modular, multi-agent investment pipeline that automates the full equity and warrant investment lifecycle — from index universe construction through trend analysis, warrant selection, portfolio construction, risk validation, and trade execution.

Inspired by [*Building a Multi-Agent Investment Platform: From Research to Trade Execution*](https://medium.com/@farhadmalik/building-a-multi-agent-investment-platform-from-research-to-trade-execution-7ca297595ce9) (Farhad Malik, Data Science Collective). This implementation adapts the conceptual agent architecture to a concrete German-market warrant strategy built on Python, Pydantic V2, and the Comdirect broker ecosystem — without a framework dependency (no Google ADK).

---

## Pipeline

```text
UniverseSpec (e.g. ["DAX", "MDAX"])
      │
      ▼
┌─────────────┐    ┌──────────────┐    ┌─────────────────┐
│  Universe   │───▶│   Research   │───▶│ Stock Selection │
│   Agent     │    │    Agent     │    │     Agent       │
└─────────────┘    └──────────────┘    └────────┬────────┘
                                                │
                   ┌────────────────────────────┘
                   ▼
            ┌──────────────────┐    ┌──────────────────┐    ┌──────────────────┐
            │   Monitoring     │───▶│Warrant Selection │───▶│   Portfolio      │
            │     Agent        │    │     Agent        │    │ Construction     │
            └──────────────────┘    └──────────────────┘    └────────┬─────────┘
                                         │
                   ┌─────────────────────┘
                   ▼
        ┌──────────────────┐    ┌──────────────────┐
        │   Risk Agent     │───▶│ Trade Execution  │
        │                  │    │     Agent        │
        └──────────────────┘    └──────────────────┘
```

Each agent has a single responsibility, consumes a typed Pydantic input contract, and produces a typed Pydantic output contract. No shared mutable state. Every intermediate result is persisted to MongoDB Atlas before the optional **human-in-the-loop (HITL) review checkpoint**.

## Agents

| Agent | Responsibility |
| ----- | -------------- |
| **Universe** | Resolves index names (DAX, MDAX, …) to a flat, deduplicated list of ticker symbols |
| **Research** | Fetches OHLCV candle data for the full universe via yfinance |
| **Stock Selection** | Scores every ticker with Trend Quality (TQ), TQ-20, and TSI; selects top-N that pass configurable boolean policies (SuperTrend, EMA20 rising, ADX rising, price > EMA50) |
| **Monitoring** | Reconciles screening candidates with current holdings; classifies KEEP, SELL, and ROLL decisions; confirmed sells free slots for same-run entries |
| **Warrant Selection** | Finds Call Warrants per selected underlying via FinHub; scores by spread, leverage, days-to-expiry, and delta; returns best warrant + top-3 shortlist per underlying |
| **Portfolio Construction** | Allocates capital across the warrant shortlist; diffs against current Comdirect holdings to identify new trades |
| **Risk** | Validates proposed positions against configurable risk limits; rejects positions that violate them |
| **Trade Execution** | Produces SELL orders for confirmed closes followed by BUY orders for approved entries (dry-run by default) |

## Tech stack

| Concern | Choice |
| ------- | ------ |
| Language | Python 3.13 |
| Data models & inter-agent contracts | Pydantic V2 |
| Config & secrets | pydantic-settings + `.env` |
| HTTP | httpx (async) |
| Market data | yfinance |
| Warrant & instrument data | FinHub API (Azure Container App) |
| Persistence | MongoDB Atlas (`quant_systems`, `executions`, `virtual_depots`, `instrument_master`) |
| Real depot data | MongoDB Atlas `finance` DB (read-only; synced by `comdirect_api` sibling project) |
| Technical indicators | TA-Lib (numpy-backed) |
| Interactive charts | Lightweight Charts v4.1.3 (TradingView) |
| Package manager | uv |
| Testing | pytest + pytest-asyncio |
| Linting | ruff |

## Quick start

```bash
# Install dependencies
uv sync

# Copy and fill in secrets
cp .env.example .env

# Run the web UI (development)
uv run uvicorn app.main:app --reload

# Run tests
uv run pytest tests/ -v

# Lint
uv run ruff check .
```

Key `.env` settings:

```dotenv
DB__MONGODB_URI=mongodb+srv://...
EXECUTION__DRY_RUN=true      # set to false only when ready to trade
```

Capital is configured per Quant System (not globally). When a real Comdirect depot is selected, the creation/edit form auto-calculates the available capital (cash balance + current market value of all positions) from the live `finance` database.

## Test isolation

The autouse fixture in [tests/conftest.py](tests/conftest.py) blocks Python socket
connections, DNS lookups, and default HTTPX network transports during tests. A
blocked attempt fails the test at teardown even if application code catches the
original exception.

Mock external services such as FinHub, Yahoo Finance, and MongoDB. For HTTPX,
use `MockTransport` for external APIs or `ASGITransport` for in-process app
tests; these do not use the blocked network transports.

The fixture is not an OS-level network sandbox: native libraries, subprocesses,
and code outside the fixture lifecycle are not necessarily covered. Do not rely
on it alone to prevent external access in those cases.

## Documentation

| Document | Contents |
| -------- | -------- |
| [docs/system-design.md](docs/system-design.md) | Component overview, data flow, technology choices |
| [docs/data-models.md](docs/data-models.md) | Full Pydantic model reference (market types, signals, persistence) |
| [docs/web-ui.md](docs/web-ui.md) | HITL web UI spec: pages, tables, interactive charts |
| [docs/agents/universe.md](docs/agents/universe.md) | Universe Agent spec |
| [docs/agents/research.md](docs/agents/research.md) | Research Agent spec |
| [docs/agents/screening.md](docs/agents/screening.md) | Stock Selection Agent spec (ADR-009: TQ scoring + policy selection) |
| [docs/agents/monitoring.md](docs/agents/monitoring.md) | Monitoring Agent spec (holding reconciliation and same-run sell capacity) |
| [docs/agents/warrant_selection.md](docs/agents/warrant_selection.md) | Warrant Selection Agent spec (top-3 shortlist + stock chart) |
| [docs/agents/portfolio.md](docs/agents/portfolio.md) | Portfolio Construction Agent spec |
| [docs/agents/risk.md](docs/agents/risk.md) | Risk Agent spec |
| [docs/agents/execution.md](docs/agents/execution.md) | Trade Execution Agent spec |
| [docs/decisions/](docs/decisions/) | Architecture Decision Records (ADR-001 through ADR-011) |
| [docs/decisions/ADR-010-quant-system-redesign.md](docs/decisions/ADR-010-quant-system-redesign.md) | Quant System + Execution model; depot capital auto-calculation |

## Session updates (2026-08-02)

- Centralized index display labels for Quant System UI (single backend value->label mapping). Example: `NASDAQ100` is rendered as `Nasdaq 100` while canonical values remain unchanged for storage/pipeline logic.
- Market regime display names are now also centralized in `ResearchSettings` and used when building `market_regime.display_name`.
- Market regime classification updated to dual-threshold confirmation:
      - Green: `TQ-60 >= 0.03` and `TQ-20 >= 0.01`
      - Red: `TQ-60 <= -0.03` and `TQ-20 <= -0.01`
      - Otherwise Yellow
- Screening chart UX updates:
      - Clicking the market regime line opens the index chart.
      - Index chart hides NEW/BREAK markers.
      - Index chart supports `TQ-20 LR` and `TQ-60 LR` overlays (last 20/60 bars only).
      - LR overlays are shown only for index charts, not for normal ticker-row charts.
- Warrant Selection right-panel candle chart now also shows NEW/BREAK signal markers (computed from active screening policy config).
- Market regime breadth details collapse now opens inside the same market regime alert box.

## Safety defaults

- `EXECUTION_DRY_RUN=true` — Execution generates an order plan only; broker submission is not implemented
- `HITL_MODE=true` — the pipeline pauses after every stage for human review
- Comdirect requires 2FA — autonomous order submission is not supported; orders are reviewed and placed manually
