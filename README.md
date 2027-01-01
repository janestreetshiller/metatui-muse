![MetaTUI — Muse in your terminal](assets/banner.jpg)

# MetaTUI

I built MetaTUI because I wanted Muse in my terminal. It's an unofficial Muse
client for the terminal: a WhatsApp-style chat, right where I already work.

![MetaTUI in a terminal: commands, a request, an approval, and a reply with a diagram](assets/demo.gif)

> **Unofficial.** MetaTUI is an independent project. It is not affiliated
> with, endorsed by, or supported by Meta or WhatsApp. Muse, Meta and WhatsApp
> are trademarks of their owners. MetaTUI connects through an unofficial
> WhatsApp client ([wacli](https://github.com/openclaw/wacli)); unofficial
> clients may break WhatsApp's Terms of Service and can get an account
> restricted. Use it at your own risk.

MetaTUI is a WhatsApp-style terminal chat with your Muse agent, built for the
Omarchy Quake console (``Super+` ``). It talks to WhatsApp as a linked device
through wacli and gives the agent a small, approval-gated toolkit on your PC.

- Framed chat bubbles, times in the frame corner, read ticks, agent avatar
- Live "working…" / "typing…" status from the agent's stream
- Files and images both ways: inline images, file cards, a 📎 chip (drop or
  paste a path, `/attach`, or pick in the library); everything lands in
  `~/Documents/Muse/{sent,received}`
- ▤ Library (top right, ctrl+l): Shared files, a Browse file picker with
  preview, and Connect: live status and guided setup per connector
- Mermaid in replies drawn as inline diagrams with [Pele](https://pele.run)
- Tool calls shown REPL-style (`❯ files.list ~/Downloads` / `↳ ✓ 102 entries`)
- Long paths and URLs shortened to their useful end and clickable
- WhatsApp reactions: shown on the bubble frame; click a bubble or ctrl+r
- `/` command palette: built-ins plus prompt skills in `~/.config/muse-chat/skills/`
- PC toolkit the agent can call: files (incl. sending one into the chat), web
  (Exa), Google Drive (rclone), Notion, scheduled tasks (systemd timers), and
  any MCP server you add (stdio or HTTP) via `mcp_list` / `mcp_call`
- Every tool call asks first: desktop popup, then a centered Touch ID card
  (fprintd); fail-closed on timeout, cancel, or no match

## Install

```sh
git clone https://github.com/janestreetshiller/metatui-muse.git
cd metatui-muse
./install.sh     # no sudo; run again to update
muse-chat        # first run walks you through setup
```

`install.sh` needs python, git, curl and qrencode. It builds `wacli` 0.28.0
with `patches/wacli-0.28.0-bot-stream.patch` (without it, agent replies stop
after their first streamed chunk), fetching a checksum-verified Go toolchain
into `~/.cache/muse-chat` when `go` is missing, and needs a C compiler
(`base-devel`). On Omarchy it also points ``Super+` `` at the chat and floats the
Touch ID and setup windows, after backing up `~/.config/hypr/hyprland.lua`.

The first `muse-chat` run takes a new user through four steps:

1. **Your agent:** the agent's name in WhatsApp.
2. **This PC:** which features this PC supports (Touch ID, popups, diagrams,
   Drive) and how to add missing ones.
3. **Link WhatsApp:** a QR code to scan from WhatsApp → Settings → Linked
   devices. This PC becomes a linked device, like WhatsApp Web.
4. **Find the agent:** waits for the agent's chat to sync, then you pick it.

Approvals default to popup + Touch ID, or popup / `y`/`n` in the chat when no
finger is enrolled. `muse-chat onboard` runs the walkthrough again.

Optional: foot (sixel images), ImageMagick, librsvg (`rsvg-convert`), Node
(diagrams), fprintd (Touch ID), rclone (Drive), fd, ripgrep, Omarchy
notifications (approval popups), the `notion` CLI with `notion_host` set to
the host holding its session, and an Exa API key as a 1Password reference in
`secrets.exa_api_key`.

| Path | Installs to |
| --- | --- |
| `muse_chat.py`, `touch-id.svg`, `pele/` | `~/.local/share/muse-chat/` |
| `bin/muse-chat`, `bin/cmd-approval-answer`, built `wacli` | `~/.local/bin/` |
| `systemd/muse-chat.service` | `~/.config/systemd/user/` |
| `skills/*.md` | `~/.config/muse-chat/skills/` (existing ones kept) |
| `hypr/muse-chat-console.lua`, `hypr/muse-chat-windows.lua` | `~/.config/hypr/`, required from `hyprland.lua` |

`config.example.json` shows every setting; the app writes
`~/.config/muse-chat/config.json` itself.

## Use

```sh
muse-chat          # the chat
muse-chat doctor   # link, chat, service state
```

Keys: Enter sends, Alt+Enter newline, `/` opens commands (↑↓, Tab, Enter),
PgUp/PgDn or mouse wheel scroll, `y`/`n` answer a pending approval, ctrl+l
library, ctrl+r react (1-6), ctrl+x drop the attachment.

1Password: `op` runs through `systemd-run --user`, because the desktop
integration resets the connection when a Python process is among `op`'s
ancestors.

Tool policy per tool in `config.json` → `policy`: `ask` (popup), or
`touch` (popup + Touch ID, the default). Every known tool requires a fresh
approval. Existing `auto` entries inherit the configured default (`ask` or
`touch`); invalid policies require Touch ID. An old `default_policy: "auto"`
also requires Touch ID. After updating an existing install, restart the running
user service with `systemctl --user restart muse-chat.service` to load the fix.

Run the offline approval regression tests from the repository root:

```sh
python3 -m unittest discover -s tests -v
```

## Broker slice (RFC 0001)

`broker/` is a Rust implementation of the RFC's smallest slice: a synthetic
MCP server, a JSON policy (default deny), approval bound to the canonical
request hash, a single-use grant, and a hash-chained signed ledger.

```sh
cd broker
cargo test --release
cargo build --release
K=$(printf 'a%.0s' $(seq 32))   # demo key only; use a real secret manager in use
target/release/broker demo --policy policy.example.json --ledger /tmp/ledger.jsonl --key-hex "$K"
target/release/broker verify --ledger /tmp/ledger.jsonl --key-hex "$K"
```

## Docs

- [Status](docs/status.md): what this repository implements against the RFC
- [ADR 0001](docs/adr/0001-python-prototype.md): Python build is the prototype; Rust broker is the path

Licensed under Apache 2.0 (see `LICENSE` / `NOTICE`). The demo above is a
staged conversation recorded in the real interface; the banner is
AI-generated art.
