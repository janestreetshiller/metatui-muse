#!/usr/bin/env bash
# install.sh: install Muse chat for the current user. No sudo; everything goes
# under ~/.local and ~/.config. Run it again to update. Then run `muse-chat`:
# the first run walks you through linking WhatsApp and finding your agent.
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"
CONFIG_HOME=${XDG_CONFIG_HOME:-$HOME/.config}
BIN=$HOME/.local/bin
SHARE=$HOME/.local/share/muse-chat
CONF=$CONFIG_HOME/muse-chat
UNITS=$CONFIG_HOME/systemd/user
CACHE=${XDG_CACHE_HOME:-$HOME/.cache}/muse-chat
WACLI_REPO=https://github.com/openclaw/wacli
WACLI_TAG=v0.28.0
PATCH=patches/wacli-0.28.0-bot-stream.patch

say() { printf '\033[1m%s\033[0m\n' "$*"; }
need() { command -v "$1" >/dev/null 2>&1; }

missing=()
need python3 || missing+=(python)
need git || missing+=(git)
need qrencode || missing+=(qrencode)
need curl || missing+=(curl)
if ((${#missing[@]})); then
  echo "Install these first:  sudo pacman -S ${missing[*]}" >&2
  exit 1
fi

# --- wacli, patched so streamed agent replies keep arriving
stamp=$(sha256sum "$PATCH" | cut -c1-16)
if [[ -x $BIN/wacli && $(cat "$SHARE/wacli.stamp" 2>/dev/null) == "$WACLI_TAG-$stamp" ]]; then
  say "wacli $WACLI_TAG already built"
else
  need cc || { echo "Building wacli needs a C compiler:  sudo pacman -S base-devel" >&2; exit 1; }
  GO=$(command -v go || true)
  if [[ -z $GO ]]; then
    case $(uname -m) in
      x86_64) arch=amd64 ;;
      aarch64 | arm64) arch=arm64 ;;
      *) echo "No Go toolchain for $(uname -m); install go and run again." >&2; exit 1 ;;
    esac
    say "Fetching the Go toolchain (kept in $CACHE)"
    mkdir -p "$CACHE"
    read -r file sum < <(curl -fsSL 'https://go.dev/dl/?mode=json' | python3 -c '
import json, sys
rel = next(r for r in json.load(sys.stdin) if r["stable"])
f = next(f for f in rel["files"] if f["os"] == "linux" and f["arch"] == sys.argv[1] and f["kind"] == "archive")
print(f["filename"], f["sha256"])' "$arch")
    if [[ ! -x $CACHE/go/bin/go || $(cat "$CACHE/go.file" 2>/dev/null) != "$file" ]]; then
      curl -fsSL -o "$CACHE/$file" "https://go.dev/dl/$file"
      echo "$sum  $CACHE/$file" | sha256sum -c --quiet
      rm -rf "$CACHE/go"
      tar -C "$CACHE" -xzf "$CACHE/$file"
      rm "$CACHE/$file"
      echo "$file" > "$CACHE/go.file"
    fi
    GO=$CACHE/go/bin/go
  fi
  say "Building wacli $WACLI_TAG"
  src=$(mktemp -d)
  trap 'rm -rf "$src"' EXIT
  git -c advice.detachedHead=false clone -q --depth 1 --branch "$WACLI_TAG" "$WACLI_REPO" "$src"
  git -C "$src" apply "$PWD/$PATCH"
  mkdir -p "$BIN" "$SHARE"
  # Module and build caches live in the temp dir (writable, so the trap can remove them).
  (cd "$src" && CGO_ENABLED=1 GOPATH="$src/.gopath" GOCACHE="$src/.gocache" GOFLAGS=-modcacherw \
    "$GO" build -tags sqlite_fts5 -o "$BIN/wacli.new" ./cmd/wacli)
  mv "$BIN/wacli.new" "$BIN/wacli"
  echo "$WACLI_TAG-$stamp" > "$SHARE/wacli.stamp"
fi

# --- the app
say "Installing Muse chat"
install -Dm755 muse_chat.py "$SHARE/muse_chat.py"
install -Dm644 touch-id.svg "$SHARE/touch-id.svg"
install -Dm644 pele/package.json "$SHARE/pele/package.json"
install -Dm644 pele/package-lock.json "$SHARE/pele/package-lock.json"
install -Dm644 pele/render.mjs "$SHARE/pele/render.mjs"
install -Dm755 bin/muse-chat "$BIN/muse-chat"
install -Dm755 bin/cmd-approval-answer "$BIN/cmd-approval-answer"
install -Dm644 systemd/muse-chat.service "$UNITS/muse-chat.service"
mkdir -p "$CONF/skills"
for f in skills/*.md; do  # your own edits to a skill are kept
  [[ -e $CONF/skills/${f##*/} ]] || install -m644 "$f" "$CONF/skills/"
done
if need npm; then
  (cd "$SHARE/pele" && npm ci --silent --no-audit --no-fund) || echo "Diagrams stay off: npm ci failed in $SHARE/pele"
else
  echo "Diagrams stay off until Node is installed (sudo pacman -S nodejs npm), then run install.sh again."
fi
systemctl --user daemon-reload 2>/dev/null || true

# --- Omarchy: Super+` opens the chat; Touch ID and setup windows float
HYPR=$CONFIG_HOME/hypr
if [[ -f $HYPR/hyprland.lua ]] && need omarchy-launch-tui; then
  install -Dm644 hypr/muse-chat-console.lua "$HYPR/muse-chat-console.lua"
  install -Dm644 hypr/muse-chat-windows.lua "$HYPR/muse-chat-windows.lua"
  if grep -q 'muse-chat' "$HYPR/hyprland.lua"; then
    say "Hyprland already wired for Muse chat"
  elif grep -q '^require("default.hypr.omarchy")' "$HYPR/hyprland.lua"; then
    backup=$HYPR/hyprland.lua.bak.$(date +%s)
    cp "$HYPR/hyprland.lua" "$backup"
    sed -i 's/^require("default.hypr.omarchy")/require("hypr.muse-chat-console")\n&/' "$HYPR/hyprland.lua"
    printf '\n-- Muse chat windows\nrequire("hypr.muse-chat-windows")\n' >> "$HYPR/hyprland.lua"
    sleep 1  # Hyprland reloads on save
    if need hyprctl && [[ -n $(hyprctl configerrors 2>/dev/null | grep -v '^$' || true) ]]; then
      cp "$backup" "$HYPR/hyprland.lua"
      echo "Hyprland rejected the change; restored $backup. Super+\` is unchanged." >&2
    else
      say "Super+\` now opens Muse chat (backup: $backup)"
    fi
  else
    echo "Add to $HYPR/hyprland.lua by hand: require(\"hypr.muse-chat-console\") before Omarchy's defaults, require(\"hypr.muse-chat-windows\") after."
  fi
fi

case ":$PATH:" in
  *":$BIN:"*) ;;
  *) echo "Add $BIN to your PATH." ;;
esac
say "Done. Run: muse-chat"
