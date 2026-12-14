# Status: RFC 0001 against this repository

Milestone M0 inventory for RFC 0001 (an unpublished design draft). It records what
this repository contains today and maps each RFC requirement to **VERIFIED**,
**PARTIAL**, **DIFFERENT** or **ABSENT**. VERIFIED means exercised on the
maintainer's machine on 2026-12-14 as described in the Evidence column; there
is no CI, no automated test suite and no benchmark yet, so nothing here is
release evidence.

Inventory taken at the commit that adds this file (parent `a870762`).

## 1. What exists

| Item | Fact |
| --- | --- |
| Repository | `metatui-muse`, public, single maintainer, Apache 2.0 |
| Code | `muse_chat.py`: one Python 3.14 file, about 3,360 lines, standard library only |
| Diagram renderer | `pele/render.mjs` on Node, using Pele 1.13.0 (MIT) |
| WhatsApp transport | `wacli` 0.28.0 (MIT) plus `patches/wacli-0.28.0-bot-stream.patch`; built from source on an aarch64 Linux host |
| Agent | Meta's Muse, reached as a WhatsApp chat. Not model-agnostic: the model runs in Meta's cloud and is not chosen here |
| Terminal | foot 1.28 with sixel images. Omarchy's Quake console (Super+`) hosts it |
| Platform tested | Arch-based Omarchy on aarch64 (Asahi), Hyprland. No other distro, architecture or terminal tested |
| Processes | `muse-chat.service` (user unit): a daemon that runs `wacli sync`, a 127.0.0.1 webhook, and a 0600 Unix socket for the chat UI. Resident memory observed: daemon ~37 MiB, wacli ~40 MiB, chat UI ~37 MiB |
| Toolkit | 21 tools: web (Exa), files, Google Drive (rclone), Notion, timers (systemd), `files_send`, `mcp_list`, `mcp_call` |
| Approval | Desktop popup (Approve/Deny), then a Touch ID card driven by fprintd. Per-tool tier in config: `auto`, `ask`, `touch` (default) |
| Records | `~/.local/state/muse-chat/events.jsonl`: one plain JSON line per tool outcome (tool, summary, state, how approved, duration, first result line) |

How tools reach the PC: Muse replies with `{"tool": …}` JSON in the chat; the
daemon parses it, asks the owner, runs it, and sends the result back as a chat
message. Any party that can put text in that chat can request a tool; the
owner's approval is the only gate.

## 2. Architecture differences from the RFC

| RFC proposes | This repository | Consequence |
| --- | --- | --- |
| Rust + Tokio core, Ratatui text UI (ADR 001-002) | Python, hand-written ANSI renderer | ADRs 001-002 not followed; RFC calls for an ADR before any rewrite |
| Kitty graphics protocol, text fallback (§4) | Sixel in foot; text fallback only where images fail to decode | §4 not addressed; Kitty-only features absent |
| Model-agnostic coordinator with adapters (§3) | One agent (Muse) over one transport (WhatsApp) | Positioning claim "model-agnostic" does not hold |
| Broker with typed effect registry and policy engine (ADR 003) | A dict of tool functions; a three-value tier per tool | No effect classes, no policy evaluation |
| SQLite WAL event log with integrity (ADR 004) | Append-only JSONL, unsigned | No tamper evidence |
| Sandboxed workers (ADR 006, §7) | Tools run in the daemon's process, as the user | No isolation |

## 3. Requirement map

### §3 Separation of authority

| Requirement | Status | Evidence / gap |
| --- | --- | --- |
| Model output, manifests and tool results are never authority | PARTIAL | A tool runs only after owner approval (or `auto` tier). But tool requests are parsed from free chat text, and `auto`-tier tools (web search/fetch, `mcp_list`) run without asking |
| UI displays decisions, broker enforces | ABSENT | Daemon both parses and executes; no separate enforcement point |
| No network listener on startup | PARTIAL | Webhook listens on 127.0.0.1 only, HMAC-signed per run. A listener still exists |
| Socket proof of authority not assumed | PARTIAL | UI socket is 0600 in `$XDG_RUNTIME_DIR`; no peer-credential check |

### §5 MCP execution broker

| Requirement | Status | Evidence / gap |
| --- | --- | --- |
| stdio and Streamable HTTP | VERIFIED | `tools/list` against `server-everything` (stdio, 16 tools) and `mcp.exa.ai` (HTTP, 2 tools); `tools/call echo` returned its input |
| Enroll: review identity, pin digest, disable auto-install | ABSENT | Servers added by command or URL; `npx -y` installs on first use; no digest pinning |
| Catalog cache with invalidation | ABSENT | Every call opens a new session |
| Validate input schema, reject unknown keys | ABSENT | Arguments passed through as given |
| Treat tool output as untrusted | PARTIAL | Output is shown and sent to Muse as text; terminal controls stripped before display (below) |
| State machine (QUEUED … UNKNOWN) | ABSENT | Outcomes are done / error / denied only |
| Scoped credentials, no token passthrough | PARTIAL | Env/header values may be `op://` references read via 1Password at call time; no audience scoping |

### §6 Permission system and approval

| Requirement | Status | Evidence / gap |
| --- | --- | --- |
| Default deny when no rule applies | PARTIAL | Unknown tools are refused; known tools default to `touch` (popup + Touch ID) |
| Approval shows tool, exact operation, destination | PARTIAL | Popup and Touch ID card show a one-line summary and the raw JSON (truncated); no diff, egress or reversibility fields |
| Default focus Deny; allow once vs narrow session | ABSENT | Two buttons, no focus default, approvals are always once |
| Fresh approval for irreversible external effects | PARTIAL | Every non-`auto` call is approved individually |
| Approval bound to canonical request hash, nonce, expiry | PARTIAL | Each approval has a random 16-hex id and a 300 s timeout; not bound to a request hash or policy revision |
| Signed receipts, single-use ledger | ABSENT | — |
| Hardware-backed presence | VERIFIED | Real request (list `~/Downloads`) approved by popup then fingerprint match; no-touch run timed out and denied; card closes on every outcome |
| Emergency stop / revoke | ABSENT | Stopping `muse-chat.service` halts new calls; no dedicated binding, no in-flight cancellation |
| Paths confined | PARTIAL | File tools resolve real paths and refuse anything outside `$HOME` and listed credential folders (`.ssh`, 1Password, wacli session, …). Not descriptor-based; symlink races possible |

### §7 Linux isolation

| Requirement | Status |
| --- | --- |
| Separate supervisor and worker, no-new-privileges | ABSENT |
| Landlock, seccomp, namespaces, cgroups | ABSENT |
| Network egress proxy | ABSENT |
| `muse doctor --json` | PARTIAL: `muse-chat doctor` prints link, chat, service, socket, avatar and task counts; no kernel or sandbox probing |

### §8 Evidence ledger

| Requirement | Status | Evidence / gap |
| --- | --- | --- |
| Event for every decision including deny/timeout | PARTIAL | `events.jsonl` records done, error, denied (incl. timeout) |
| Intent before side effect; UNKNOWN on crash | ABSENT | Outcome written after the call |
| Hash chain, signing, checkpoints, verify | ABSENT | — |
| Redaction by default | PARTIAL | Records hold a summary and the first result line (shortened paths), not full output; arguments appear in the summary |

### §9 Threat model (selected rows)

| Threat | Status | Evidence / gap |
| --- | --- | --- |
| Prompt injection | PARTIAL | Every requested tool needs the owner's approval; nothing stops a malicious request from being well-disguised |
| Terminal injection | VERIFIED | Message text, file names, tool output, previews and notices pass through `clean()`, which drops C0/C1 controls and bidi overrides; a fixture with OSC 52, CSI and U+202E rendered as inert text |
| Approval spoofing | PARTIAL | The approval surfaces are separate windows (shell notification, Touch ID card), not chat text; the chat's own y/n prompt is drawn by the UI, not by message content |
| Secrets in logs | PARTIAL | 1Password values read with `op read` are kept in memory only; not audited |
| Supply chain | ABSENT | Dependencies not pinned by digest; no SBOM. `wacli` release checksum checked on first install only |

### §11 Benchmarks

None run. Observed resident memory is listed in §1 above; it is not a measured
PSS baseline. All RFC performance targets are unmeasured.

### §12 Go / no-go for v0.1

| Gate | Status |
| --- | --- |
| Source/IP reviewed, licensed assets | PARTIAL: Apache 2.0 `LICENSE` + `NOTICE` added 2026-12-14; `touch-id.svg` redrawn for the project; no independent review |
| Install from signed release, no root | ABSENT |
| Offline demo | ABSENT: requires WhatsApp and Meta's service |
| Model cannot call a tool outside the broker | PARTIAL: Muse can only request; the daemon executes |
| Fresh approvals for high-impact actions | PARTIAL: per-call approval, no effect classes |
| Security docs, evidence receipts, crash recovery | ABSENT |
| Benchmarks published | ABSENT |

### §13-14 Integrations, licensing

License decision: **Apache 2.0** (2026-12-14);
repository public since 2026-12-14. See ADR 0001.

## 4. Broker slice (2026-12-14)

`broker/` is the first RFC slice, built and tested on aarch64 Linux
(`cargo test --release`: 4 passed). One binary, no daemon yet:

- `fixture-mcp`: synthetic stdio MCP server (notes.read, notes.preview_write,
  external.send).
- `broker demo`: policy check (JSON policy, default deny) → approval bound to
  `sha256(canonical_json(request))` → single-use HMAC grant → intent logged
  before the call → MCP `tools/call` → signed outcome receipt. Verified live:
  auto read returned the fixture note; preview write ran only after `y`;
  `external.send` was denied by policy with no MCP call; `broker verify`
  confirmed the 10-entry hash-chained ledger.
- `broker verify` recomputes the chain and rejects tampering, reordering and
  grant replay (unit-tested).
- Canonical JSON is a JCS subset: sorted keys, integers only (floats rejected).

Still absent from the slice: HTTP MCP, schema validation, the chat front-end,
sandbox (RFC §7), key management (hex key flag/env only), and effect classes
beyond read / internal_preview / external_send.

## 5. Next steps the RFC implies

1. ~~Decide Python build status~~ Done: prototype (ADR 0001); Rust broker slice started.
2. ~~Add a LICENSE~~ Done (Apache 2.0); `touch-id.svg` redrawn for the project.
3. ~~Smallest vertical slice per RFC §16~~ Done 2026-12-14 (see §4). Next: wire the
   slice to the chat, add HTTP MCP + schema validation, then RFC §7 isolation.
