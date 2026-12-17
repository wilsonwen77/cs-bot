# CS-Bot — LINE-first Brand Customer Service & Member Operations Platform

An open-source, multi-tenant customer-service platform built around **LINE** (with a
web chat widget and an email channel), combining an **AI assistant** with a
**human-handoff workbench** and lightweight **member operations**.

> This is a sanitized open-source snapshot. All internal data, credentials,
> production endpoints and internal process tooling have been removed. Brand
> names such as `UTTEC` / `fit-notes` remain only as **demo example tenants**.
> See `PROJECT-OVERVIEW.md` for the full sanitization statement.

## 🎬 See it in action

[![Sprite — live demo](docs/sprite-intro-preview.gif)](https://demo.360port.top)

A short tour of the web chat assistant: ask in **any language**, get instant
answers around the clock, and the assistant stays **honest** — it hands off to a
human instead of making things up.

- ▶ **[Watch the full intro](docs/sprite-intro-1080p.mp4)** (1080p, with voice-over & captions)
- 💬 **[Try the live demo](https://demo.360port.top)** — no sign-up, just start typing

## What it does

- **AI assistant** — answers customers from a knowledge base using hybrid
  retrieval (bge-m3 dense vectors + BM25), with a configurable LLM backend
  (local Qwen via Ollama, an external provider, or a hybrid of both).
- **Human handoff** — when the assistant can't help (or the topic is
  compliance-sensitive), the conversation is handed to a shared agent inbox with
  assignment, transfer, internal notes and SLA reminders.
- **Multi-tenant / multi-OA** — one deployment serves many brands; each brand may
  bind several LINE Official Accounts. Inbound messages are routed to the right
  brand by LINE `destination`, and a per-account coordinate keeps member data
  from mixing across OAs of the same provider.
- **Member 360** — each contact has a profile: identity, join source, interest
  tags, lifecycle stage and a rule-based "next best action", with PII masking and
  consent-version records.
- **Knowledge ingestion** — import PDF / Word / Excel into a review staging area;
  content only reaches customers after a human approves it.
- **Journeys** — segment, trigger and schedule journeys (enqueue + dry-run only;
  no automatic sending in this baseline).
- **Surfaces** — a web chat widget, the LINE channel, and an admin console.

Throughout, the design emphasizes brand isolation, permission walls and audit
logging so that real people can actually keep up with and own the conversations.

## Tech stack

- Python (FastAPI + Uvicorn), async PostgreSQL (`asyncpg`) with `pgvector`.
- Text-embedding / rerank served over HTTP (defaults to a local TEI endpoint).
- Tests with `pytest` against an isolated PostgreSQL test database.

## Quick start

1. `cp .env.example .env` and fill in your own values (DB URL, LLM key, LINE
   channel secret/token, embedding/rerank endpoints).
2. Create a PostgreSQL database with the `pgvector` extension; apply `sql/` in
   order.
3. `pip install -r requirements.txt`
4. `python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`
5. Open the web widget, or point a LINE Official Account webhook at
   `/webhook/line`.

See `.env.example` for all configuration keys.

## Repository layout

- `app/` — application (channels, chat core, retrieval, admin console, members).
- `web/` — web chat widget and embed demo.
- `scripts/` — ingestion, evaluation and operational helpers.
- `sql/` — schema and ordered migrations.
- `tests/` — pytest suite.

## Status / caveats

- This is an **engine snapshot**, not a turnkey product. You supply your own
  database, LLM/embedding endpoints and LINE credentials.
- **UI / in-code comments:** user-facing UI is being translated to English;
  some admin-console strings and most in-code comments are still in the original
  Traditional Chinese. Contributions welcome.
- No warranty. Review `PROJECT-OVERVIEW.md` before deploying anywhere real.

## License

MIT — see `LICENSE`.
