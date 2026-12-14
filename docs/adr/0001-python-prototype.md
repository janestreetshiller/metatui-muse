# ADR 0001: the Python chat is the prototype; the broker is the Rust slice

Date: 2026-12-14
Status: accepted

## Context

RFC 0001 proposes a Rust broker (ADR 003) with an effect-class policy engine,
hash-bound approvals and signed receipts. The code that exists today is a
Python WhatsApp chat (`muse_chat.py`) plus tool execution in the daemon. It
works, but it is not the RFC architecture (see `docs/status.md`).

## Decision

1. The Python build is the **prototype**: it proves the chat, media, approval
   UX and connector surface, and may be used privately. It is not the alpha.
2. Development of the RFC architecture starts with the broker slice in
   `broker/`: synthetic MCP read → policy check → approval bound to a
   canonical request hash → single-use grant → signed ledger receipt.
3. The repository was private at first; it was made public on 2026-12-14.
4. The project is licensed **Apache 2.0** (see `LICENSE`, `NOTICE`). The
   fingerprint asset (`touch-id.svg`) was redrawn for this project before
   going public, replacing an SVG Repo asset with unverified terms.

## Consequences

- `muse_chat.py` receives fixes only; new execution paths belong in the broker.
- The broker must grow: HTTP MCP, effect classes beyond read/preview, sandbox
  (RFC §7), and a chat front-end are follow-ups, tracked in `docs/status.md`.
