#!/usr/bin/env python3
"""muse-chat: your Muse agent's WhatsApp chat, in a terminal.

  muse-chat           open the chat (first run walks you through setup)
  muse-chat onboard   run the setup walkthrough again
  muse-chat open      open the chat in a new terminal window
  muse-chat daemon    WhatsApp sync + PC toolkit bridge (muse-chat.service)
  muse-chat teach     send Muse the PC toolkit instructions again
  muse-chat fire ID   run a scheduled task (its systemd timer calls this)
  muse-chat doctor    print link, chat and service state

Transport is wacli (a WhatsApp linked device). Muse runs in Meta's cloud, so
it reaches this PC only through the toolkit protocol below: it replies with a
```pc {"tool": ...}``` block, the daemon asks the owner (popup + Touch ID),
runs the tool here, and sends the result back into the chat.
"""

import datetime as dt
import fcntl
import hashlib
import hmac
import http.server
import json
import math
import mimetypes
import os
import queue
import re
import secrets
import shlex
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import tty
import unicodedata
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
BIN = os.path.join(HOME, ".local/bin")
CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"), "muse-chat")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
SKILLS_DIR = os.path.join(CONFIG_DIR, "skills")
STATE = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(HOME, ".local/state"), "muse-chat")
RUNTIME = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
SOCK = os.path.join(RUNTIME, "muse-chat.sock")
DEC_DIR = os.path.join(RUNTIME, "cmd-approval")  # shared with cmd-approval-ask
TASKS = os.path.join(STATE, "tasks")
EVENTS = os.path.join(STATE, "events.jsonl")
SEEN = os.path.join(STATE, "seen.json")
AVATAR = os.path.join(STATE, "avatar.png")
MARKS = os.path.join(HOME, ".local/share/cmd-approval")
SERVICE = "muse-chat.service"
PC = "\U0001f5a5\ufe0f PC"  # prefix of every message the PC sends Muse
EXA_URL = "https://mcp.exa.ai/mcp"
STREAM_SETTLE = 4  # seconds without a new chunk before a streamed reply counts as final
# WhatsApp serves no profile picture for agent (@bot) chats, so Muse's own mark
# stands in unless config "avatar" names a picture.
MUSE_ICON = "https://muse.ai/images/landing/brand/muse-app-icon.svg"

os.environ["PATH"] = BIN + os.pathsep + os.environ.get("PATH", "/usr/bin")


def which(name, *fallbacks):
    for cand in (name, *fallbacks):
        found = shutil.which(cand)
        if found:
            return found
    return name


WACLI = which("wacli")
NOTIFY = which("omarchy-notification-send", "/usr/share/omarchy/bin/omarchy-notification-send")
ANSWER = which("cmd-approval-answer")

DEFAULT_CONFIG = {
    "chat": "",               # Muse chat JID; found automatically when empty
    "name": "Muse",
    "avatar": "",             # optional picture file for the chat header
    "library": "~/Documents/Muse",  # files shared in the chat land here (received/, sent/)
    "drive_remote": "gdrive:",
    # "normal" shows Muse's real typing indicator, but WhatsApp then treats this
    # PC as active and may stop ringing the phone. "quiet" keeps the phone loud.
    "presence": "quiet",
    "approval_timeout": 300,
    # ask: popup Yes/No. touch: popup, then Touch ID. No unattended tier.
    "policy": {"schedule_list": "ask"},
    # MCP servers the agent may use: {"name": {"command": ["npx", "-y", "pkg"], "env": {}}}
    # or {"name": {"url": "https://…/mcp", "headers": {}}}; env/header values may be op:// refs.
    "mcp": {},
    "default_policy": "touch",
    # Host that holds the notion CLI's session (notion-fleet); empty hides the reconnect step.
    "notion_host": "",
    # 1Password references, read with `op read` (1Password asks for Touch ID).
    "secrets": {"exa_api_key": ""},
}

TEACH = PC + """ toolkit · from my Omarchy desktop

You can use my computer through my desktop app. When a task needs my files, Google Drive, Notion, a timer, or a web search from my PC, reply with one block per action, exactly like this:

```pc
{"tool": "files_list", "path": "~/Documents"}
```

My PC asks me to approve (popup + Touch ID), runs it, and answers with a message starting with "🖥️ PC result". Wait for that reply before continuing. Tools:

• web_search {query, num?} · web_fetch {url}
• files_list {path} · files_find {name, path?} · files_grep {pattern, path?} · files_read {path}
• files_write {path, content, append?} · files_touch {path} · files_mkdir {path}
• files_send {path, caption?}  (sends a file from my PC into this chat, e.g. a PDF or photo)
• drive_list {path?} · drive_upload {src, dest?} · drive_download {src, dest?}  (Google Drive)
• mcp_list {server?} · mcp_call {server, name, args}  (my connected MCP servers; call mcp_list first to see their tools)
• notion_search {query} · notion_fetch {id} · notion_create {title, content, parent_page_id?}
• schedule_add {when, text, mode}  when: "in 15m", "in 2h" or a systemd time like "2026-12-15 09:00" or "Mon *-*-* 09:00"; mode "notify" (desktop reminder) or "muse" (sends you the text at that time so you do the task)
• schedule_list {} · schedule_cancel {id}

Paths are on my PC, inside my home folder (~). Please remember this for future chats."""


# ---------------------------------------------------------------- utilities

def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(CONFIG_FILE) as f:
            user = json.load(f)
    except FileNotFoundError:
        user = None
    if user is None:
        save_config(cfg)
        return cfg
    for key, val in user.items():
        if isinstance(val, dict) and isinstance(cfg.get(key), dict):
            cfg[key].update(val)
        else:
            cfg[key] = val
    return cfg


def default_approval_tier(cfg):
    tier = cfg.get("default_policy", "touch")
    return tier if tier in ("ask", "touch") else "touch"


def approval_tier(cfg, name):
    """Legacy auto inherits the default; invalid policies require Touch ID."""
    rules = cfg.get("policy", {})
    if not isinstance(rules, dict):
        return "touch"
    if name not in rules or rules[name] == "auto":
        return default_approval_tier(cfg)
    tier = rules[name]
    return tier if tier in ("ask", "touch") else "touch"


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, CONFIG_FILE)


def wacli(*args, read_only=False, timeout=60):
    cmd = [WACLI, "--json"] + (["--read-only"] if read_only else []) + list(args)
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    try:
        env = json.loads(p.stdout)
    except ValueError:
        raise RuntimeError((p.stderr or p.stdout or f"wacli exited {p.returncode}").strip()[-400:])
    if not env.get("success"):
        err = env.get("error")
        raise RuntimeError(err.get("message", str(err)) if isinstance(err, dict) else str(err))
    return env.get("data")


def authenticated():
    try:
        return bool((wacli("auth", "status", read_only=True, timeout=20) or {}).get("authenticated"))
    except (RuntimeError, subprocess.TimeoutExpired):
        return False


def parse_ts(value):
    if isinstance(value, (int, float)):
        return float(value)
    if not value:
        return time.time()
    s = re.sub(r"(\.\d{6})\d+", r"\1", str(value)).replace("Z", "+00:00")
    try:
        return dt.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return time.time()


_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def clean(s):
    """Untrusted text made inert for the terminal: no C0/C1 controls (escape
    sequences, OSC clipboard writes) and no bidi overrides; keeps \\n and \\t."""
    return _CONTROLS.sub("", str(s or ""))


def norm_message(m):
    """One shape for store rows (messages list) and webhook payloads."""
    media = m.get("Media") if isinstance(m.get("Media"), dict) else {}
    mtype = m.get("MediaType") or media.get("Type") or ""
    text = m.get("Text") or m.get("MediaCaption") or media.get("Caption") or ""
    if not text and not mtype and not m.get("diagnostic") and m.get("DisplayText") != "(message)":
        text = m.get("DisplayText") or ""
    text = clean(text)
    status = 1
    if m.get("ReadBy"):
        status = 3
    elif m.get("DeliveredTo"):
        status = 2
    out = {
        "t": "msg",
        "id": m.get("MsgID") or m.get("ID") or "",
        "chat": m.get("ChatJID") or m.get("Chat") or "",
        "from_me": bool(m.get("FromMe")),
        "text": text,
        "ts": parse_ts(m.get("Timestamp")),
        "status": status,
    }
    if mtype:
        out["media"] = {"type": mtype, "name": clean(m.get("Filename") or media.get("Filename") or ""),
                        "mime": m.get("MimeType") or media.get("MimeType") or ""}
    return out


def visible(m):
    return bool(m["text"].strip() or m.get("media"))  # AI metadata frames carry neither


def norm_reaction(m):
    """A reaction row/payload as {"to", "emoji", "from_me", "ts"}, or None."""
    target = m.get("ReactionToID")
    if not target:
        return None
    return {"t": "reaction", "to": target, "emoji": m.get("ReactionEmoji") or "",
            "from_me": bool(m.get("FromMe")), "ts": parse_ts(m.get("Timestamp"))}


def apply_reaction(msgs, r):
    for m in msgs:
        if m["id"] == r["to"]:
            reacts = m.setdefault("reactions", {})
            who = "me" if r["from_me"] else "them"
            if r["emoji"]:
                reacts[who] = r["emoji"]
            else:
                reacts.pop(who, None)
            return True
    return False


REF_RE = re.compile(r"https?://[^\s<>()\[\]`\"']+[^\s<>()\[\]`\"'.,;:!?]"
                    r"|(?<![\w/~])(?:~|/home|/tmp|/mnt|/media|/opt|/usr|/etc|/srv)/[^\s`\"'<>()]*[^\s`\"'<>().,;:!?]")


def short_ref(s, n=36):
    """The useful end of a path or URL: …/Design/DESIGN.md, notion.so/…/Trip-plan."""
    s = str(s)
    if re.match(r"https?://", s):
        u = urllib.parse.urlparse(s)
        segs = [p for p in u.path.split("/") if p]
        out = u.netloc.removeprefix("www.") + ("/…/" + segs[-1] if len(segs) > 1 else "/" + segs[0] if segs else "")
        return out if len(out) <= n else out[:n - 1] + "…"
    if s.startswith(("~", "/")):
        s = tilde(os.path.expanduser(s))
    if len(s) <= n:
        return s
    parts = s.rstrip("/").split("/")
    for k in (2, 1):
        cand = "…/" + "/".join(parts[-k:])
        if len(cand) <= n:
            return cand
    return "…" + s[-(n - 1):]


def ref_target(s):
    s = str(s)
    return s if re.match(r"https?://", s) else os.path.expanduser(s)


ARG_KEYS = ("path", "src", "url", "name", "pattern", "query", "dest", "id", "title", "when", "text", "server", "tool_name")


def tool_arg(req):
    """(shown argument, clickable target or None) of a tool call."""
    if str(req.get("tool", "")).startswith("mcp_"):
        return " · ".join(str(req[k]) for k in ("server", "name") if req.get(k)), None
    for key in ARG_KEYS:
        val = req.get(key)
        if val:
            val = str(val)
            local = key in ("path", "src", "dest") and req.get("tool", "").startswith(("files", "drive_up")) \
                or key == "url"
            if req.get("tool") == "drive_download" and key == "src":
                local = False
            return short_ref(val) if local or val.startswith(("~", "/", "http")) else q(val, 40), \
                (ref_target(val) if local else None)
    return "", None


MEDIA_INDEX = os.path.join(STATE, "media.json")  # msg id -> local file


def library_dir(cfg):
    return os.path.expanduser(cfg.get("library") or "~/Documents/Muse")


def load_media_index():
    try:
        with open(MEDIA_INDEX) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def media_kind(path):
    top = (mimetypes.guess_type(path)[0] or "").split("/")[0]
    return top if top in ("image", "video", "audio") else "document"


def unique_path(path):
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(path):
        path = f"{base} ({n}){ext}"
        n += 1
    return path


def open_path(path):
    subprocess.Popen(["xdg-open", path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def term_bg(fd):
    """The terminal's background as #rrggbb (OSC 11): images are flattened onto
    it because foot draws transparent sixel pixels as nothing."""
    os.write(1, b"\x1b]11;?\x1b\\")
    reply = b""
    while select.select([fd], [], [], 0.3)[0]:
        reply += os.read(fd, 128)
        if reply.endswith((b"\x07", b"\x1b\\")):
            break
    m = re.search(rb"rgb:([0-9a-f]+)/([0-9a-f]+)/([0-9a-f]+)", reply, re.I)
    return "#" + "".join(c[:2].decode() for c in m.groups()) if m else "#000000"


def find_chat(name):
    chats = wacli("chats", "list", "--limit", "300", read_only=True) or []
    if isinstance(chats, dict):
        chats = chats.get("chats") or []
    want = name.lower()
    ranked = []
    for c in chats:
        jid, cname = c.get("jid", ""), (c.get("name") or "").lower()
        if want not in cname:
            continue
        ranked.append((jid.endswith("@bot"), cname == want, c.get("last_message_ts", ""), jid))
    ranked.sort(reverse=True)
    return ranked[0][3] if ranked else ""


def history(jid, limit=300):
    data = wacli("messages", "list", "--chat", jid, "--limit", str(limit), read_only=True) or {}
    rows = data.get("messages") if isinstance(data, dict) else data
    rows = [m for m in rows or [] if not m.get("Revoked") and not m.get("DeletedAt")]
    msgs = [norm_message(m) for m in rows if not m.get("ReactionToID")]
    msgs = [m for m in msgs if visible(m)]
    msgs.sort(key=lambda m: m["ts"])
    for r in sorted(filter(None, map(norm_reaction, rows)), key=lambda r: r["ts"]):
        apply_reaction(msgs, r)
    return msgs


def notify(*args):
    try:
        p = subprocess.run([NOTIFY, *args], capture_output=True, text=True, timeout=10)
        return p.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def mark(name):
    path = os.path.join(MARKS, name)
    return ["--image", path] if os.path.exists(path) else []


def tilde(path):
    return "~" + path[len(HOME):] if path.startswith(HOME) else path


def clip(text, limit):
    text = text.strip()
    return text if len(text) <= limit else text[:limit].rstrip() + f"\n… ({len(text) - limit} more characters)"


def append_event(ev):
    os.makedirs(STATE, exist_ok=True)
    with open(EVENTS, "a") as f:
        f.write(json.dumps(ev) + "\n")


def read_events(limit=300):
    try:
        with open(EVENTS) as f:
            lines = f.readlines()[-limit:]
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


# Slash commands. Built-ins act on this PC; skills are prompt templates in
# ~/.config/muse-chat/skills/<name>.md ("description: …", "---", then the
# prompt, where {input} is whatever follows the command).
BUILTINS = {
    "teach": "Send the PC toolkit instructions again",
    "tasks": "Show scheduled tasks on this PC",
    "skills": "List skills and where they live",
    "attach": "Pick a file on this PC to send",
    "library": "Files shared in this chat (ctrl+l)",
    "connect": "Connectors and MCP servers, with guided setup",
}

DEFAULT_SKILLS = {
    "research": ("Research a topic on the web and summarize with sources",
                 "Research {input} using web_search and web_fetch on my PC. Give me a short summary with the sources."),
    "remind": ("Desktop reminder, e.g. /remind in 20m stretch",
               "Set a desktop reminder on my PC with schedule_add (mode notify): {input}"),
    "later": ("Have the agent do a task at a set time",
              "Use schedule_add with mode muse so that at the time I give you get this task back and do it: {input}"),
    "find": ("Find files on this PC", "Find files on my PC for: {input}. Use files_find or files_grep, then summarize what you found."),
    "drive": ("Look something up in Google Drive", "Look in my Google Drive (drive_list) for {input} and tell me what is there."),
    "note": ("Save something as a Notion page", "Create a Notion page (notion_create) from this: {input}"),
    "today": ("Plan the day from scheduled tasks", "Check my scheduled tasks with schedule_list, then help me plan today. {input}"),
}


def load_skills():
    if not os.path.isdir(SKILLS_DIR):
        os.makedirs(SKILLS_DIR)
        for name, (desc, body) in DEFAULT_SKILLS.items():
            with open(os.path.join(SKILLS_DIR, name + ".md"), "w") as f:
                f.write(f"description: {desc}\n---\n{body}\n")
    skills = {}
    for fn in sorted(os.listdir(SKILLS_DIR)):
        if not fn.endswith(".md"):
            continue
        with open(os.path.join(SKILLS_DIR, fn)) as f:
            raw = f.read()
        head, sep, body = raw.partition("\n---\n")
        if not sep:
            head, body = "", raw
        desc = next((l.split(":", 1)[1].strip() for l in head.splitlines() if l.startswith("description:")), "")
        skills[fn[:-3].lower()] = (desc, body.strip())
    return skills


def expand_skill(body, arg):
    if "{input}" in body:
        return body.replace("{input}", arg).strip()
    return (body + ("\n\n" + arg if arg else "")).strip()


# ------------------------------------------------------------------ toolkit

class ToolError(Exception):
    pass


PRIVATE = [".ssh", ".gnupg", ".config/1Password", ".local/state/wacli", ".local/share/keyrings",
           ".password-store", ".config/op", ".mozilla", ".config/google-chrome", ".config/chromium",
           ".local/state/muse-chat", ".config/rclone"]


def home_path(raw, default="~"):
    p = os.path.realpath(os.path.expanduser(str(raw or default).strip()))
    if p != HOME and not p.startswith(HOME + "/"):
        raise ToolError("paths must stay inside the home folder (~)")
    rel = p[len(HOME) + 1:]
    for private in PRIVATE:
        if rel == private or rel.startswith(private + "/"):
            raise ToolError(f"~/{private} holds credentials and is off limits")
    return p


def run(argv, timeout=60, cwd=None, stdin=None):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd, input=stdin)
    except subprocess.TimeoutExpired:
        raise ToolError(f"{os.path.basename(argv[0])} timed out after {timeout}s")
    except FileNotFoundError:
        raise ToolError(f"{argv[0]} is not installed")
    return p


def op_argv(*args):
    """`op` launched by the user's systemd, not as our child: 1Password's desktop
    integration resets the connection when a Python process is among op's ancestors."""
    return ["systemd-run", "--user", "--pipe", "--quiet", "--wait", "--collect", "op", *args]


_secret_cache = {}


def op_secret(ref):
    """Read a 1Password reference; 1Password itself asks for Touch ID."""
    if not ref:
        return ""
    if ref not in _secret_cache:
        p = run(op_argv("read", "--no-newline", ref), timeout=90)
        if p.returncode != 0:
            raise ToolError("1Password did not release the secret: " + p.stderr.strip()[-200:])
        _secret_cache[ref] = p.stdout
    return _secret_cache[ref]


def exa(tool, arguments, cfg):
    url = EXA_URL
    key = op_secret(cfg.get("secrets", {}).get("exa_api_key", ""))
    if key:
        url += "?" + urllib.parse.urlencode({"exaApiKey": key})
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}}).encode()
    req = urllib.request.Request(url, data=body, headers={
        "content-type": "application/json", "accept": "application/json, text/event-stream",
        "user-agent": "muse-chat/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read().decode("utf-8", "replace")
    except OSError as e:
        raise ToolError(f"Exa request failed: {e}")
    payload = None
    for line in raw.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
    try:
        doc = json.loads(payload or raw)
    except ValueError:
        raise ToolError("Exa returned an unreadable response")
    if doc.get("error"):
        raise ToolError("Exa: " + str(doc["error"].get("message", doc["error"])))
    parts = [c.get("text", "") for c in (doc.get("result") or {}).get("content", []) if c.get("type") == "text"]
    return "\n".join(parts) or "(no results)"


def t_web_search(a, cfg):
    q = str(a.get("query") or "").strip()
    if not q:
        raise ToolError("query is required")
    num = max(1, min(int(a.get("num") or 5), 10))
    return clip(exa("web_search_exa", {"query": q, "objective": q, "numResults": num}, cfg), 3500)


def t_web_fetch(a, cfg):
    url = str(a.get("url") or "").strip()
    if not re.match(r"https?://", url):
        raise ToolError("url must start with http:// or https://")
    return clip(exa("web_fetch_exa", {"urls": [url], "maxCharacters": 6000}, cfg), 3500)


def t_files_list(a, cfg):
    p = home_path(a.get("path"))
    if not os.path.isdir(p):
        raise ToolError(f"{tilde(p)} is not a folder")
    rows = []
    with os.scandir(p) as it:
        entries = sorted(it, key=lambda e: (not e.is_dir(), e.name.lower()))
    for e in entries[:200]:
        if e.is_dir():
            rows.append(e.name + "/")
        else:
            try:
                size = e.stat().st_size
            except OSError:
                size = 0
            rows.append(f"{e.name}  {human_size(size)}")
    more = f"\n… {len(entries) - 200} more" if len(entries) > 200 else ""
    return f"{tilde(p)} ({len(entries)} entries)\n" + "\n".join(rows) + more


def human_size(n):
    for unit in ("B", "K", "M", "G"):
        if n < 1024:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}T"


def t_files_find(a, cfg):
    name = str(a.get("name") or "").strip()
    if not name:
        raise ToolError("name is required")
    root = home_path(a.get("path"))
    p = run(["fd", "--max-results", "50", "--fixed-strings", "--", name, root], timeout=30)
    hits = [tilde(line) for line in p.stdout.splitlines()]
    return "\n".join(hits) if hits else f"nothing named like “{name}” under {tilde(root)}"


def t_files_grep(a, cfg):
    pat = str(a.get("pattern") or "")
    if not pat:
        raise ToolError("pattern is required")
    root = home_path(a.get("path"))
    p = run(["rg", "-n", "-S", "--max-columns", "200", "--max-count", "5", "--max-filesize", "2M",
             "--", pat, root], timeout=30)
    lines = [tilde(line) for line in p.stdout.splitlines()[:80]]
    if p.returncode == 2 and not lines:
        raise ToolError(p.stderr.strip()[-200:])
    return "\n".join(lines) if lines else f"no matches for “{pat}” under {tilde(root)}"


def t_files_read(a, cfg):
    p = home_path(a.get("path"), default="")
    if not os.path.isfile(p):
        raise ToolError(f"{tilde(p)} is not a file")
    with open(p, "rb") as f:
        data = f.read(16000)
    if b"\0" in data:
        raise ToolError(f"{tilde(p)} is a binary file")
    return clip(data.decode("utf-8", "replace"), 3500)


def t_files_write(a, cfg):
    p = home_path(a.get("path"), default="")
    content = str(a.get("content") or "")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a" if a.get("append") else "w") as f:
        f.write(content)
    return f"{'appended' if a.get('append') else 'wrote'} {len(content)} characters to {tilde(p)}"


def t_files_touch(a, cfg):
    p = home_path(a.get("path"), default="")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a"):
        os.utime(p)
    return f"touched {tilde(p)}"


def t_files_mkdir(a, cfg):
    p = home_path(a.get("path"), default="")
    os.makedirs(p, exist_ok=True)
    return f"created {tilde(p)}/"


def drive_path(cfg, raw):
    raw = str(raw or "").strip().lstrip("/")
    if ".." in raw.split("/"):
        raise ToolError("drive paths cannot contain ..")
    return cfg.get("drive_remote", "gdrive:") + raw


def t_drive_list(a, cfg):
    target = drive_path(cfg, a.get("path"))
    p = run(["rclone", "lsjson", "--max-depth", "1", target], timeout=90)
    if p.returncode != 0:
        raise ToolError("rclone: " + p.stderr.strip().splitlines()[-1][-200:])
    items = sorted(json.loads(p.stdout or "[]"), key=lambda i: (not i.get("IsDir"), i.get("Name", "").lower()))
    rows = [i["Name"] + "/" if i.get("IsDir") else f"{i['Name']}  {human_size(max(i.get('Size', 0), 0))}"
            for i in items[:200]]
    return f"{target} ({len(items)} entries)\n" + "\n".join(rows)


def t_drive_upload(a, cfg):
    src = home_path(a.get("src"), default="")
    if not os.path.exists(src):
        raise ToolError(f"{tilde(src)} does not exist")
    dest = drive_path(cfg, a.get("dest"))
    p = run(["rclone", "copy", src, dest], timeout=900)
    if p.returncode != 0:
        raise ToolError("rclone: " + p.stderr.strip()[-300:])
    return f"uploaded {tilde(src)} to {dest}"


def t_drive_download(a, cfg):
    src = drive_path(cfg, a.get("src"))
    dest = home_path(a.get("dest") or "~/Downloads")
    p = run(["rclone", "copy", src, dest], timeout=900)
    if p.returncode != 0:
        raise ToolError("rclone: " + p.stderr.strip()[-300:])
    return f"downloaded {src} into {tilde(dest)}"


def notion(*args, stdin=None):
    p = run(["notion", *args], timeout=120, stdin=stdin)
    out = (p.stdout or p.stderr).strip()
    try:
        doc = json.loads(out)
        if isinstance(doc, dict) and doc.get("error"):
            raise ToolError("Notion: " + str(doc["error"]))
    except ValueError:
        pass
    if p.returncode != 0:
        raise ToolError("Notion: " + out[-300:])
    return clip(out, 3500)


def t_notion_search(a, cfg):
    return notion("search", str(a.get("query") or ""))


def t_notion_fetch(a, cfg):
    return notion("fetch", str(a.get("id") or ""))


def t_notion_create(a, cfg):
    page = {"properties": {"title": str(a.get("title") or "Untitled")}, "content": str(a.get("content") or "")}
    req = {"pages": [page]}
    if a.get("parent_page_id"):
        req["parent"] = {"page_id": str(a["parent_page_id"])}
    return notion("create", "-", stdin=json.dumps(req))


DURATION = re.compile(r"(?:in\s+)?(\d+)\s*(s|sec|secs|seconds?|m|min|mins|minutes?|h|hr|hrs|hours?|d|days?)", re.I)


def parse_when(when):
    """systemd-run timer flags for "in 15m" or a systemd calendar expression."""
    when = str(when or "").strip()
    m = DURATION.fullmatch(when)
    if m:
        n = int(m.group(1))
        secs = n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)[0].lower()]
        return ["--on-active", f"{secs}s"], True, f"in {when.removeprefix('in ').strip()}"
    p = run(["systemd-analyze", "calendar", "--iterations", "2", when], timeout=10)
    if p.returncode != 0 or not when:
        raise ToolError(f"cannot read the time “{when}”: use “in 15m” or e.g. “2026-12-15 09:00”")
    once = "Iteration #2" not in p.stdout
    nxt = re.search(r"Next elapse:\s*(.+)", p.stdout)
    return ["--on-calendar", when, "--timer-property", "Persistent=true"], once, (nxt.group(1).strip() if nxt else when)


def t_schedule_add(a, cfg):
    text = str(a.get("text") or "").strip()
    if not text:
        raise ToolError("text is required")
    mode = a.get("mode") or "notify"
    if mode not in ("notify", "muse"):
        raise ToolError("mode must be notify or muse")
    flags, once, label = parse_when(a.get("when"))
    tid = secrets.token_hex(3)
    os.makedirs(TASKS, exist_ok=True)
    task = {"id": tid, "text": text, "mode": mode, "when": a.get("when"), "once": once, "created": time.time(),
            "next": label if not label.startswith("in ") else
            time.strftime("%a %Y-%m-%d %H:%M", time.localtime(time.time() + int(flags[1][:-1])))}
    with open(os.path.join(TASKS, tid + ".json"), "w") as f:
        json.dump(task, f)
    p = run(["systemd-run", "--user", "--unit", f"muse-task-{tid}", "--description", f"Muse task: {text[:60]}",
             "--timer-property", "AccuracySec=1s", *flags, os.path.join(BIN, "muse-chat"), "fire", tid], timeout=20)
    if p.returncode != 0:
        os.unlink(os.path.join(TASKS, tid + ".json"))
        raise ToolError("systemd-run: " + p.stderr.strip()[-300:])
    return f"scheduled task {tid} ({mode}): “{text}” · next run {label}"


def tasks():
    out = []
    if not os.path.isdir(TASKS):
        return out
    for name in sorted(os.listdir(TASKS)):
        try:
            with open(os.path.join(TASKS, name)) as f:
                out.append(json.load(f))
        except (OSError, ValueError):
            pass
    return out


def t_schedule_list(a, cfg):
    rows = []
    for t in tasks():
        p = run(["systemctl", "--user", "show", f"muse-task-{t['id']}.timer", "-p", "NextElapseUSecRealtime",
                 "-p", "ActiveState"], timeout=10)
        props = dict(line.split("=", 1) for line in p.stdout.splitlines() if "=" in line)
        if props.get("ActiveState") != "active":
            os.unlink(os.path.join(TASKS, t["id"] + ".json"))
            continue
        nxt = props.get("NextElapseUSecRealtime") or t.get("next") or "?"
        rows.append(f"{t['id']} · {t['mode']} · next {nxt} · “{t['text']}”")
    return "\n".join(rows) if rows else "no scheduled tasks"


def t_schedule_cancel(a, cfg):
    tid = str(a.get("id") or "")
    if not re.fullmatch(r"[0-9a-f]{6}", tid):
        raise ToolError("id must be a task id from schedule_list")
    run(["systemctl", "--user", "stop", f"muse-task-{tid}.timer"], timeout=20)
    try:
        os.unlink(os.path.join(TASKS, tid + ".json"))
    except FileNotFoundError:
        raise ToolError(f"no task {tid}")
    return f"cancelled task {tid}"


# --------------------------------------------------------------------- MCP

def mcp_resolve(values):
    return {k: op_secret(v) if str(v).startswith("op://") else str(v) for k, v in (values or {}).items()}


def mcp_request(spec, method, params, timeout=90):
    """One MCP session: initialize, then `method`. Returns the JSON-RPC result."""
    init = {"protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "muse-chat", "version": "1"}}
    if spec.get("url"):
        headers = {"content-type": "application/json", "accept": "application/json, text/event-stream",
                   "user-agent": "muse-chat/1.0", **mcp_resolve(spec.get("headers"))}

        def post(obj):
            req = urllib.request.Request(spec["url"], data=json.dumps(obj).encode(), headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                if r.headers.get("Mcp-Session-Id"):
                    headers["Mcp-Session-Id"] = r.headers["Mcp-Session-Id"]
                raw = r.read().decode("utf-8", "replace")
            if "id" not in obj or not raw.strip():
                return None
            docs = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")] or [raw]
            for d in docs:
                try:
                    doc = json.loads(d)
                except ValueError:
                    continue
                if doc.get("id") == obj["id"]:
                    return doc
            raise ToolError("no reply from the MCP server")

        try:
            post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": init})
            post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            doc = post({"jsonrpc": "2.0", "id": 2, "method": method, "params": params})
        except OSError as e:
            raise ToolError(f"MCP server unreachable: {e}")
    else:
        cmd = spec.get("command")
        argv = shlex.split(cmd) if isinstance(cmd, str) else list(cmd or [])
        if not argv:
            raise ToolError("MCP server has no command or url")
        try:
            p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 text=True, bufsize=1, env={**os.environ, **mcp_resolve(spec.get("env"))})
        except OSError as e:
            raise ToolError(f"cannot start {argv[0]}: {e}")
        timer = threading.Timer(timeout, p.kill)
        timer.start()

        def send(obj):
            p.stdin.write(json.dumps(obj) + "\n")
            p.stdin.flush()

        def recv(rid):
            for line in p.stdout:
                try:
                    doc = json.loads(line)
                except ValueError:
                    continue
                if doc.get("id") == rid:
                    return doc
            raise ToolError("the MCP server exited or timed out")

        try:
            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": init})
            recv(1)
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": method, "params": params})
            doc = recv(2)
        except BrokenPipeError:
            raise ToolError("the MCP server exited")
        finally:
            timer.cancel()
            p.kill()
    if doc.get("error"):
        raise ToolError("MCP: " + str(doc["error"].get("message", doc["error"])))
    return doc.get("result") or {}


def mcp_server(cfg, name):
    servers = cfg.get("mcp") or {}
    if name not in servers:
        raise ToolError(f"no MCP server “{name}”; configured: {', '.join(servers) or 'none'}")
    return servers[name]


def t_mcp_list(a, cfg):
    servers = cfg.get("mcp") or {}
    name = str(a.get("server") or "")
    if not name:
        return "MCP servers: " + (", ".join(servers) or "none configured")
    tools = mcp_request(mcp_server(cfg, name), "tools/list", {}).get("tools", [])
    rows = []
    for t in tools:
        req = (t.get("inputSchema") or {}).get("required") or []
        props = list(((t.get("inputSchema") or {}).get("properties") or {}))
        desc = " ".join((t.get("description") or "").split())[:110]
        rows.append(f"• {t['name']} {{{', '.join(p + ('' if p in req else '?') for p in props)}}} {desc}")
    return f"{name}: {len(tools)} tools\n" + "\n".join(rows)


def t_mcp_call(a, cfg):
    name, tool = str(a.get("server") or ""), str(a.get("name") or "")
    if not tool:
        raise ToolError("name (the MCP tool) is required")
    res = mcp_request(mcp_server(cfg, name), "tools/call", {"name": tool, "arguments": a.get("args") or {}})
    parts = [c.get("text", "") if c.get("type") == "text" else f"[{c.get('type')}]" for c in res.get("content", [])]
    out = "\n".join(parts) or json.dumps(res.get("structuredContent") or res)[:3000]
    return ("error: " if res.get("isError") else "") + clip(out, 3500)


# --------------------------------------------------------------- connectors

def check_connector(key, cfg):
    """(state, detail) with state ok | warn | off. Never reads a secret."""
    try:
        if key == "whatsapp":
            if not authenticated():
                return "off", "not linked"
            return "ok", "linked · Muse chat found" if cfg.get("chat") else "linked · looking for the Muse chat"
        if key == "touchid":
            p = run(["fprintd-list", os.environ.get("USER", "")], timeout=10)
            n = len(re.findall(r"^\s*- #\d+", p.stdout, re.M))
            return ("ok", f"{n} finger{'s' * (n != 1)} enrolled") if n else ("off", "no finger enrolled")
        if key == "onepassword":
            p = run(op_argv("account", "list", "--format", "json"), timeout=20)
            accounts = json.loads(p.stdout or "[]") if p.returncode == 0 else []
            return ("ok", accounts[0].get("url", "account found")) if accounts else \
                ("off", "CLI integration off or app locked")
        if key == "drive":
            remote = cfg.get("drive_remote", "gdrive:")
            p = run(["rclone", "lsf", "--max-depth", "1", "--dirs-only", remote], timeout=45)
            if p.returncode != 0:
                errs = [l for l in p.stderr.strip().splitlines() if "NOTICE" not in l]
                return "off", (errs or ["cannot reach Drive"])[-1][-90:]
            shown = run(["rclone", "config", "show", remote.rstrip(":")], timeout=10).stdout
            shared = not re.search(r"^client_id = \S", shown, re.M)
            detail = f"{len(p.stdout.splitlines())} top-level folders reachable"
            return ("warn", detail + " · on rclone's shared app (retiring)") if shared else ("ok", detail)
        if key == "notion":
            p = run(["notion", "tools"], timeout=30)
            try:
                doc = json.loads(p.stdout)
            except ValueError:
                doc = {}
            if p.returncode != 0 or (isinstance(doc, dict) and doc.get("error")):
                return "off", (doc.get("error") if isinstance(doc, dict) else "") or p.stderr.strip()[-90:]
            host = cfg.get("notion_host")
            return "ok", f"connected through {host}" if host else "connected"
        if key == "exa":
            return ("ok", "own API key in 1Password") if cfg.get("secrets", {}).get("exa_api_key") else \
                ("warn", "free shared quota, often rate-limited")
        if key.startswith("mcp:"):
            n = len(mcp_request(mcp_server(cfg, key[4:]), "tools/list", {}, timeout=40).get("tools", []))
            return "ok", f"{n} tools"
    except (ToolError, OSError, ValueError, subprocess.TimeoutExpired) as e:
        return "off", str(e)[-90:]
    return "off", "unknown connector"


def connectors(cfg):
    """(key, name, what it gives the agent) for every connector."""
    name = cfg.get("name", "Muse")
    base = [("whatsapp", "WhatsApp", "Carries this chat: messages, files, reactions"),
            ("touchid", "Touch ID", f"Confirms every PC action {name} asks for"),
            ("onepassword", "1Password", "Holds connector keys; Touch ID to read one"),
            ("drive", "Google Drive", "drive_list · drive_upload · drive_download"),
            ("notion", "Notion", "notion_search · notion_fetch · notion_create"),
            ("exa", "Exa web search", "web_search · web_fetch")]
    return base + [(f"mcp:{n}", f"MCP · {n}", "mcp_list · mcp_call") for n in (cfg.get("mcp") or {})] + \
        [("mcp+", "Add an MCP server", f"Give {name} more tools: any stdio or HTTP MCP server")]


NOTION_RECONNECT = ("rm -f ~/.local/state/notion-fleet/session.json && cd ~/.local/lib/notion-fleet && "
                    "r=$(mktemp) && (venv/bin/python authorize.py \"$r\" &) && sleep 12 && cat \"$r\" && wait")


def coach_steps(key, state, cfg):
    """Guided setup: (label, action), action = ("term", argv) | ("url", url) | ("app", argv)."""
    me = os.path.join(BIN, "muse-chat")
    hold = lambda cmd: ["bash", "-lc", cmd + "; echo; read -rsn1 -p 'Press any key to close'"]
    remote = cfg.get("drive_remote", "gdrive:")
    if key == "whatsapp":
        return [("Link this PC: scan the QR on your phone", ("term", [me]))] if state == "off" else []
    if key == "touchid":
        return [("Enroll a finger", ("term", hold("fprintd-enroll"))),
                ("Test a scan", ("term", hold("fprintd-verify")))]
    if key == "onepassword":
        return [("Open 1Password → Settings → Developer → Integrate with 1Password CLI", ("app", ["1password"])),
                ("Test the CLI", ("term", hold("op account list && op whoami")))]
    if key == "drive":
        return [("Reconnect the Google sign-in", ("term", hold(f"rclone config reconnect {shlex.quote(remote)}"))),
                ("Make your own Google client ID (rclone's shared one is retiring)",
                 ("url", "https://rclone.org/drive/#making-your-own-client-id")),
                ("Edit the remote (paste the client ID)", ("term", ["rclone", "config"]))]
    if key == "notion":
        host = cfg.get("notion_host")
        if not host:  # the notion CLI talks to a notion-fleet session on that host
            return []
        return [(f"Reconnect on {host}, then open the printed link (clears the rejected session)",
                 ("term", ["ssh", "-t", host, NOTION_RECONNECT + "; read -rsn1 -p 'Press any key'"]))]
    if key == "exa":
        return [("Create a free Exa API key", ("url", "https://dashboard.exa.ai/api-keys")),
                (f"Save it in 1Password for {cfg.get('name', 'Muse')}", ("term", [me, "setup", "exa"]))]
    if key == "mcp+":
        return [("Add a server (command or URL)", ("term", [me, "setup", "mcp"])),
                ("Browse MCP servers", ("url", "https://github.com/modelcontextprotocol/servers"))]
    if key.startswith("mcp:"):
        return [("List its tools", ("term", [me, "setup", "mcp-test", key[4:]])),
                ("Remove it", ("term", [me, "setup", "mcp-remove", key[4:]]))]
    return []


def setup_cli(argv):
    """`muse-chat setup exa|mcp|mcp-test NAME|mcp-remove NAME`, run in a floating terminal."""
    import getpass
    cfg = load_config()
    what = argv[0] if argv else ""
    if what == "exa":
        key = getpass.getpass("Exa API key (input hidden): ").strip()
        if not key:
            sys.exit("No key entered.")
        item = {"title": "Exa API key (muse-chat)", "category": "API_CREDENTIAL",
                "fields": [{"id": "credential", "type": "CONCEALED", "label": "credential", "value": key}]}
        tmp = os.path.join(RUNTIME, f"muse-exa-{os.getpid()}.json")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(item, f)
        try:
            p = subprocess.run(op_argv("item", "create", "--template", tmp, "--format", "json"),
                               capture_output=True, text=True, timeout=120)
        finally:
            os.unlink(tmp)
        if p.returncode != 0:
            sys.exit("1Password did not save it: " + p.stderr.strip()[-200:])
        doc = json.loads(p.stdout)
        ref = f"op://{doc['vault']['id']}/{doc['id']}/credential"
        cfg["secrets"]["exa_api_key"] = ref
        save_config(cfg)
        print("Saved in 1Password as “Exa API key (muse-chat)”. Testing…")
        try:
            print(t_web_search({"query": "Omarchy Linux", "num": 1}, cfg)[:200])
            print("\nExa works with your key.")
        except ToolError as e:
            print("Test failed:", e)
    elif what == "mcp":
        print(f"Add an MCP server for {cfg.get('name', 'Muse')}.\n")
        name = input("Name (short, e.g. github): ").strip().lower()
        target = input("Command (e.g. npx -y @modelcontextprotocol/server-github) or https:// URL: ").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name) or not target:
            sys.exit("Needs a short name and a command or URL.")
        spec = {"url": target} if target.startswith(("http://", "https://")) else {"command": shlex.split(target)}
        env = input("Secret env/header (KEY=op://vault/item/field, blank for none): ").strip()
        if "=" in env:
            k, v = env.split("=", 1)
            spec["headers" if "url" in spec else "env"] = {k.strip(): v.strip()}
        cfg.setdefault("mcp", {})[name] = spec
        save_config(cfg)
        print(f"\nSaved “{name}”. Testing…")
        try:
            print(t_mcp_list({"server": name}, cfg)[:1500])
        except ToolError as e:
            print("Test failed:", e, "\nIt stays in the list; fix it in", tilde(CONFIG_FILE))
    elif what == "mcp-test":
        try:
            print(t_mcp_list({"server": argv[1]}, cfg))
        except ToolError as e:
            print("Failed:", e)
    elif what == "mcp-remove":
        if input(f"Remove MCP server “{argv[1]}”? [y/N] ").strip().lower() == "y":
            (cfg.get("mcp") or {}).pop(argv[1], None)
            save_config(cfg)
            print("Removed.")
    else:
        sys.exit("usage: muse-chat setup exa | mcp | mcp-test NAME | mcp-remove NAME")
    input("\nPress Enter to close.")


def q(s, n=60):
    s = " ".join(str(s or "").split())
    return "“" + (s if len(s) <= n else s[:n - 1] + "…") + "”"


TOOLS = {
    "web_search": (t_web_search, lambda a: f"search the web for {q(a.get('query'))}"),
    "web_fetch": (t_web_fetch, lambda a: f"read {q(a.get('url'), 70)}"),
    "files_list": (t_files_list, lambda a: f"list {tilde(os.path.expanduser(str(a.get('path') or '~')))}"),
    "files_find": (t_files_find, lambda a: f"find files named {q(a.get('name'))} in {a.get('path') or '~'}"),
    "files_grep": (t_files_grep, lambda a: f"search files for {q(a.get('pattern'))} in {a.get('path') or '~'}"),
    "files_read": (t_files_read, lambda a: f"read {a.get('path')}"),
    "files_write": (t_files_write, lambda a: f"{'append to' if a.get('append') else 'write'} {a.get('path')} "
                                             f"({len(str(a.get('content') or ''))} characters)"),
    "files_touch": (t_files_touch, lambda a: f"create {a.get('path')}"),
    "files_mkdir": (t_files_mkdir, lambda a: f"create the folder {a.get('path')}"),
    "files_send": (None, lambda a: f"send {a.get('path')} into this chat"),  # needs the daemon
    "mcp_list": (t_mcp_list, lambda a: f"list the tools of MCP server {q(a.get('server'))}"
                 if a.get("server") else "list MCP servers"),
    "mcp_call": (t_mcp_call, lambda a: f"call {q(a.get('name'))} on MCP server {q(a.get('server'))}"),
    "drive_list": (t_drive_list, lambda a: f"list Google Drive /{a.get('path') or ''}"),
    "drive_upload": (t_drive_upload, lambda a: f"upload {a.get('src')} to Google Drive /{a.get('dest') or ''}"),
    "drive_download": (t_drive_download, lambda a: f"download Drive /{a.get('src')} to {a.get('dest') or '~/Downloads'}"),
    "notion_search": (t_notion_search, lambda a: f"search Notion for {q(a.get('query'))}"),
    "notion_fetch": (t_notion_fetch, lambda a: f"open Notion page {a.get('id')}"),
    "notion_create": (t_notion_create, lambda a: f"create the Notion page {q(a.get('title'))}"),
    "schedule_add": (t_schedule_add, lambda a: f"schedule {q(a.get('text'), 50)} ({a.get('when')}, "
                                               f"{'message to Muse' if a.get('mode') == 'muse' else 'reminder'})"),
    "schedule_list": (t_schedule_list, lambda a: "list scheduled tasks"),
    "schedule_cancel": (t_schedule_cancel, lambda a: f"cancel scheduled task {a.get('id')}"),
}

BLOCK = re.compile(r"```[ \t]*(\w*)[ \t]*\n?(.*?)```", re.S)


TOOL_START = re.compile(r'[\[{]\s*\{?\s*"tool"\s*:')
_decoder = json.JSONDecoder()


def tool_requests(text):
    """{"tool": …} objects in a reply: fenced ```pc blocks, or bare JSON
    (WhatsApp's rich replies drop code fences)."""
    reqs = []
    for m in BLOCK.finditer(text or ""):
        if m.group(1) not in ("pc", "json", ""):
            continue
        try:
            obj = json.loads(m.group(2))
        except ValueError:
            continue
        for item in obj if isinstance(obj, list) else [obj]:
            if isinstance(item, dict) and isinstance(item.get("tool"), str):
                reqs.append(item)
    if reqs:
        return reqs
    pos = 0
    while (m := TOOL_START.search(text or "", pos)):
        try:
            obj, end = _decoder.raw_decode(text, m.start())
        except ValueError:
            pos = m.start() + 1
            continue
        for item in obj if isinstance(obj, list) else [obj]:
            if isinstance(item, dict) and isinstance(item.get("tool"), str):
                reqs.append(item)
        pos = end
    return reqs


def describe(req):
    spec = TOOLS.get(req.get("tool"))
    try:
        return spec[1](req) if spec else f"use an unknown tool “{req.get('tool')}”"
    except Exception:
        return f"use {req.get('tool')}"


# -------------------------------------------------------------- approvals

def fingerprint(timeout=30):
    try:
        p = subprocess.run(["fprintd-verify"], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "verify-match" in p.stdout


TOUCH_APP_ID = "org.ouros.touchid"
SETUP_APP_ID = "org.ouros.muse-setup"
FINGERPRINT_SVG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "touch-id.svg")


def touch_prompt(aid, name, summary, timeout=40):
    """Centered Touch ID window that runs the scan itself; falls back to a
    bare scan when no window can open. True only on a fingerprint match."""
    result = os.path.join(DEC_DIR, aid + ".touch")
    argv = ["foot", f"--app-id={TOUCH_APP_ID}", "--title=Touch ID", "-W", "46x14",
            sys.executable, os.path.abspath(__file__), "touchid", aid, name, summary]
    # Spawn through Hyprland onto the focused monitor's active workspace, so the
    # card appears where you are looking; the window rule floats and centers it.
    try:
        mon = next(m for m in json.loads(subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True,
                                                         text=True, timeout=5).stdout) if m.get("focused"))
        ws = str(mon["activeWorkspace"]["id"])
        cmd = " ".join(shlex.quote(a) for a in argv)
        launched = subprocess.run(["hyprctl", "eval", f"hl.exec_cmd({json.dumps(cmd, ensure_ascii=False)}, {{ workspace = {json.dumps(ws)} }})"],
                                  capture_output=True, text=True, timeout=5).stdout.strip() == "ok"
    except (OSError, ValueError, StopIteration, KeyError, subprocess.TimeoutExpired):
        launched = False
    if not launched:
        try:
            subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            return fingerprint()
    deadline = time.time() + timeout
    while time.time() < deadline and not os.path.exists(result):
        time.sleep(0.2)
    if not os.path.exists(result):  # no answer in time: close the card, deny
        subprocess.run(["pkill", "-f", f"muse_chat.py touchid {aid}"], capture_output=True)
        return False
    with open(result) as f:
        verdict, _, trail = f.read().partition("\n")
    os.unlink(result)
    print(f"touchid {aid}: {verdict} [{trail.strip()}]", flush=True)
    return verdict.strip() == "match"


def touchid_view(aid, name, summary):
    """The Touch ID window: a pulsing fingerprint while fprintd scans."""
    result = os.path.join(DEC_DIR, aid + ".touch")
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setraw(fd)
    os.write(1, b"\x1b[?1049h\x1b[?25l")
    sixels = {}
    bg = term_bg(fd)

    def art(color):
        """Fingerprint sixel about 5 rows tall, and its width in cells. foot
        reports no pixel size until the window is mapped, so nothing is drawn
        (or cached) before then."""
        rows, cols, xp, yp = struct.unpack("HHHH", fcntl.ioctl(1, termios.TIOCGWINSZ, b"\0" * 8))
        if not xp or not yp:
            return b"", 0
        px = int(yp / rows * 5) // 6 * 6
        key = (color, px)
        if key not in sixels:
            try:
                sixels[key] = (subprocess.run(
                    ["magick", "-background", "none", "-density", "600", FINGERPRINT_SVG, "-resize", f"{px}x{px}",
                     "-fill", color, "-colorize", "100", "-background", bg, "-flatten", "sixel:-"],
                    capture_output=True, timeout=10).stdout, px / (xp / cols))
            except (OSError, subprocess.TimeoutExpired):
                sixels[key] = (b"", 0)
        return sixels[key]

    def draw(color, status, status_color):
        rows, cols = struct.unpack("HHHH", fcntl.ioctl(1, termios.TIOCGWINSZ, b"\0" * 8))[:2]
        six, w = art(color)
        out = ["\x1b[0m\x1b[2J"]

        def center(r, text, sgr=""):
            out.append(f"\x1b[{r};{max(1, (cols - swidth(text)) // 2 + 1)}H{sgr}{text}\x1b[0m")

        center(2, "Touch ID", "\x1b[1m" + rgb(TEXT))
        if six:
            out.append(f"\x1b[4;{max(1, int((cols - w) // 2) + 1)}H")
            out.append(six.decode("ascii", "replace"))
        line = f"{name} wants to {summary}"
        if swidth(line) > cols - 4:
            line = line[:cols - 5] + "…"
        center(rows - 3, line, rgb(TEXT))
        center(rows - 1, status, rgb(status_color))
        os.write(1, "".join(out).encode())

    verdict = "nomatch"
    log = []
    proc = None
    try:
        for _ in range(20):  # wait for the window's pixel size
            if struct.unpack("HHHH", fcntl.ioctl(1, termios.TIOCGWINSZ, b"\0" * 8))[2]:
                break
            time.sleep(0.05)
        draw("#8696a0", "Touch the sensor · ESC to cancel", DIM)
        proc = subprocess.Popen(["fprintd-verify"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                bufsize=1)
        pulse = ["#8696a0", "#0082fb"]
        tick = 0
        buf = ""
        os.set_blocking(proc.stdout.fileno(), False)
        while True:
            ready, _, _ = select.select([proc.stdout, fd], [], [], 0.6)
            if fd in ready and os.read(fd, 64)[:1] in (b"\x1b", b"q", b"\x03"):
                proc.terminate()
                verdict = "cancel"
                draw("#f15c6d", "✗ Cancelled", RED)
                break
            if proc.stdout in ready:
                chunk = proc.stdout.read() or ""
                if not chunk and proc.poll() is not None:
                    break
                buf += chunk
                results = re.findall(r"^Verify result: (\S+)", buf, re.M)
                if results:
                    log.append(results[-1])
                if results and results[-1] == "verify-match":
                    verdict = "match"
                    draw("#00a884", "✓ Approved", GREEN)
                    break
                if results and results[-1] == "verify-no-match":
                    draw("#f15c6d", "✗ Not recognized", RED)
                    break
                if results and "retry" in results[-1]:
                    draw("#ffd279", "Try again", AMBER)
                    buf = ""
                    continue
            if proc.poll() is not None and not ready:
                break
            tick += 1
            draw(pulse[tick % 2], "Touch the sensor · ESC to cancel", DIM)
        time.sleep(0.9)
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
        with open(result + ".tmp", "w") as f:
            f.write(verdict + "\n" + " ".join(log))
        os.replace(result + ".tmp", result)
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        os.write(1, b"\x1b[?25h\x1b[?1049l")


def answer(aid, choice):
    subprocess.run([ANSWER, aid, choice, DEC_DIR], capture_output=True, timeout=10)


# ------------------------------------------------------------------ daemon

class Daemon:
    def __init__(self):
        self.cfg = load_config()
        self.jid = self.cfg.get("chat") or ""
        self.clients = []
        self.clients_lock = threading.Lock()
        self.pending = {}
        self.status = "connecting"
        self.secret = secrets.token_hex(16)
        self.jobs = queue.Queue()
        self.media = load_media_index()
        self.media_lock = threading.Lock()
        try:
            with open(SEEN) as f:
                self.seen = json.load(f)
        except (OSError, ValueError):
            self.seen = []

    # --- client fan-out
    def broadcast(self, ev):
        line = (json.dumps(ev) + "\n").encode()
        with self.clients_lock:
            for c in list(self.clients):
                try:
                    c.sendall(line)
                except OSError:
                    self.clients.remove(c)

    def serve_clients(self):
        try:
            os.unlink(SOCK)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(SOCK)
        os.chmod(SOCK, 0o600)
        srv.listen(8)
        while True:
            conn, _ = srv.accept()
            threading.Thread(target=self.client, args=(conn,), daemon=True).start()

    def hello(self):
        return {"t": "hello", "chat": self.jid, "name": self.cfg.get("name", "Muse"), "status": self.status,
                "presence": self.cfg.get("presence"),
                "pending": [dict(v, id=k) for k, v in self.pending.items()]}

    def client(self, conn):
        conn.sendall((json.dumps(self.hello()) + "\n").encode())
        with self.clients_lock:
            self.clients.append(conn)
        buf = b""
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    self.on_client(msg)
        except OSError:
            pass
        finally:
            with self.clients_lock:
                if conn in self.clients:
                    self.clients.remove(conn)
            conn.close()

    def on_client(self, msg):
        kind = msg.get("t")
        if kind == "send":
            threading.Thread(target=self.send, args=(msg.get("text", ""), msg.get("nonce")), daemon=True).start()
        elif kind == "answer" and msg.get("id") in self.pending and msg.get("choice") in ("approve", "deny"):
            answer(msg["id"], msg["choice"])
        elif kind == "teach":
            threading.Thread(target=self.send, args=(TEACH, None), daemon=True).start()
        elif kind == "send_file":
            threading.Thread(target=self.send_file, args=(msg.get("path", ""), msg.get("caption", ""),
                                                          msg.get("nonce")), daemon=True).start()
        elif kind == "react" and msg.get("to"):
            threading.Thread(target=self.react, args=(msg["to"], msg.get("emoji", "")), daemon=True).start()

    # --- WhatsApp
    def send(self, text, nonce=None):
        text = text.strip()
        if not text or not self.jid:
            self.broadcast({"t": "error", "nonce": nonce, "text": "No Muse chat yet."})
            return None
        try:
            data = wacli("send", "text", "--to", self.jid, "--message", text, timeout=90)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            print("send:", e, flush=True)
            self.broadcast({"t": "error", "nonce": nonce, "text": f"Not sent: {e}"})
            return None
        msg = {"t": "msg", "id": (data or {}).get("id", ""), "chat": self.jid, "from_me": True,
               "text": text, "ts": time.time(), "status": 1, "nonce": nonce}
        self.broadcast(msg)
        return msg

    def send_file(self, path, caption="", nonce=None):
        path = os.path.expanduser(path)
        if not self.jid or not os.path.isfile(path):
            self.broadcast({"t": "error", "nonce": nonce,
                            "text": "Not sent: file not found" if self.jid else "No Muse chat yet."})
            return None
        args = ["send", "file", "--to", self.jid, "--file", path]
        if caption.strip():
            args += ["--caption", caption.strip()]
        try:
            data = wacli(*args, timeout=300)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            print("send file:", e, flush=True)
            self.broadcast({"t": "error", "nonce": nonce, "text": f"Not sent: {e}"})
            return None
        mid = (data or {}).get("id", "")
        # Keep a copy in the library so the chat's files outlive moves and deletes.
        dest = unique_path(os.path.join(library_dir(self.cfg), "sent",
                                        time.strftime("%Y-%m-%d ") + os.path.basename(path)))
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copy2(path, dest)
        except OSError:
            dest = path
        msg = {"t": "msg", "id": mid, "chat": self.jid, "from_me": True, "text": caption.strip(),
               "ts": time.time(), "status": 1, "nonce": nonce,
               "media": {"type": media_kind(path), "name": os.path.basename(path),
                         "mime": mimetypes.guess_type(path)[0] or "", "path": dest}}
        if mid:
            self.index_media(mid, dest)
        self.broadcast(msg)
        return msg

    def react(self, target, emoji):
        try:
            wacli("send", "react", "--to", self.jid, "--id", target, "--reaction", emoji, timeout=60)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            print("react:", e, flush=True)
            self.broadcast({"t": "error", "text": f"Reaction not sent: {e}"})
            return
        self.broadcast({"t": "reaction", "to": target, "emoji": emoji, "from_me": True, "ts": time.time()})

    def index_media(self, mid, path):
        with self.media_lock:
            self.media[mid] = path
            with open(MEDIA_INDEX + ".tmp", "w") as f:
                json.dump(self.media, f)
            os.replace(MEDIA_INDEX + ".tmp", MEDIA_INDEX)
        self.broadcast({"t": "media", "id": mid, "path": path})

    def download(self, msg, wait=2.0):
        """Fetch a chat attachment into the library (received/)."""
        time.sleep(wait)  # a send from this PC indexes its own copy first
        mid = msg["id"]
        if not mid or mid in self.media:
            return
        folder = os.path.join(library_dir(self.cfg), "received")
        os.makedirs(folder, exist_ok=True)
        try:
            data = wacli("media", "download", "--chat", self.jid, "--id", mid, "--output", folder,
                         read_only=True, timeout=300) or {}
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            print("media:", mid, e, flush=True)
            return
        src = data.get("path") or ""
        if not os.path.isfile(src):
            return
        ext = os.path.splitext(src)[1].replace(".jfif", ".jpg")
        name = msg["media"].get("name") or f"{msg['media']['type']}-{mid[-6:]}{ext}"
        dest = unique_path(os.path.join(folder, time.strftime("%Y-%m-%d ", time.localtime(msg["ts"])) + name))
        os.replace(src, dest)
        self.index_media(mid, dest)

    def backfill_media(self):
        try:
            msgs = history(self.jid, 500)
        except (RuntimeError, subprocess.TimeoutExpired):
            return
        for m in [m for m in msgs if m.get("media") and m["id"] not in self.media][-30:]:
            self.download(m, wait=0)

    def tool_send_file(self, a):
        path = home_path(a.get("path"), default="")
        if not os.path.isfile(path):
            raise ToolError(f"{tilde(path)} is not a file")
        if not self.send_file(path, str(a.get("caption") or "")):
            raise ToolError("WhatsApp did not take the file")
        return f"sent {tilde(path)} into the chat"

    def webhook(self, body, signature):
        want = hmac.new(self.secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature.removeprefix("sha256="), want):
            return
        try:
            ev = json.loads(body)
        except ValueError:
            return
        if ev.get("Chat") != self.jid:
            return
        kind = ev.get("EventType") or "message"
        if kind == "message":
            reaction = norm_reaction(ev)
            if reaction:
                self.broadcast(reaction)
                return
            msg = norm_message(ev)
            if not visible(msg):
                return
            if msg.get("media"):
                msg["media"]["path"] = self.media.get(msg["id"], "")
                if not msg["media"]["path"]:
                    threading.Thread(target=self.download, args=(msg,), daemon=True).start()
            self.broadcast(msg)
            if not msg["from_me"]:
                self.jobs.put(msg)
        elif kind == "receipt":
            self.broadcast({"t": "receipt", "ids": ev.get("MessageIDs") or [], "type": ev.get("Type")})

    def http_server(self):
        daemon = self

        class Hook(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                daemon.webhook(body, self.headers.get("X-Wacli-Signature", ""))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hook)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv.server_address[1]

    def sync(self, port):
        cmd = [WACLI, "--lock-wait", "60s", "sync", "--follow", "--events", "--max-reconnect", "0",
               "--presence-mode", self.cfg.get("presence", "quiet"),
               "--webhook", f"http://127.0.0.1:{port}/hook", "--webhook-allow-private",
               "--webhook-events", "message,receipt", "--webhook-secret", self.secret]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True, bufsize=1)
        for line in proc.stderr:
            try:
                ev = json.loads(line)
            except ValueError:
                print("wacli:", line.rstrip(), flush=True)
                continue
            name, data = ev.get("event"), ev.get("data") or {}
            if name in ("connected", "disconnected", "reconnecting", "logged_out"):
                self.status = name
                self.broadcast({"t": "status", "status": name})
                print("wacli:", name, flush=True)
            elif name == "chat_presence" and data.get("chat_jid") == self.jid:
                self.broadcast({"t": "presence", "state": data.get("state", "")})
            elif name == "agent_status" and data.get("chat_jid") == self.jid:
                self.broadcast({"t": "presence", "state": data.get("activity", "")})
            elif name in ("warning", "error"):
                print("wacli:", name, json.dumps(data)[:300], flush=True)
        return proc.wait()

    def resolve_chat(self):
        while self.status != "connected":  # delegated sends need the live sync
            time.sleep(1)
        while not self.jid:
            cfg = load_config()
            self.jid = cfg.get("chat") or ""
            # While the setup walkthrough runs ("onboarded": false), the owner picks the chat there.
            searching = not self.jid and cfg.get("onboarded") is not False
            if searching:
                try:
                    self.jid = find_chat(cfg.get("name", "Muse")) or find_chat("Muse")
                except (RuntimeError, subprocess.TimeoutExpired):
                    pass
            if self.jid:
                self.cfg = cfg | {"chat": self.jid}
                save_config(self.cfg)
                self.broadcast(self.hello())
                break
            time.sleep(20 if searching else 2)
        threading.Thread(target=self.backfill_media, daemon=True).start()
        # The toolkit message is resent whenever its text changes (new tools).
        taught = os.path.join(STATE, "taught")
        version = hashlib.sha256(TEACH.encode()).hexdigest()[:12]
        for _ in range(5):
            try:
                with open(taught) as f:
                    if f.read().strip() == version:
                        break
            except FileNotFoundError:
                pass
            if self.send(TEACH):
                with open(taught, "w") as f:
                    f.write(version)
                break
            time.sleep(15)
        self.fetch_avatar()

    def fetch_avatar(self):
        try:
            src = os.path.expanduser(self.cfg.get("avatar") or "")
            if not src:
                url = ""
                if not self.jid.endswith("@bot"):
                    url = (wacli("profile", "picture-info", "--jid", self.jid, timeout=30) or {}).get("url", "")
                if not url and os.path.exists(AVATAR):
                    return
                src = os.path.join(STATE, "avatar.svg" if not url else "avatar.jpg")
                req = urllib.request.Request(url or MUSE_ICON, headers={"user-agent": "muse-chat/1.0"})
                with urllib.request.urlopen(req, timeout=30) as r, open(src, "wb") as f:
                    f.write(r.read())
            subprocess.run(["magick", "-background", "white", "-density", "384", src, "-flatten",
                            "-resize", "256x256^", "-gravity", "center", "-extent", "256x256",
                            "(", "-size", "256x256", "xc:none", "-fill", "white", "-draw", "circle 128,128 128,1", ")",
                            "-compose", "DstIn", "-composite", AVATAR + ".tmp.png"], check=True, timeout=30)
            os.replace(AVATAR + ".tmp.png", AVATAR)
            self.broadcast({"t": "avatar"})
        except Exception as e:  # the chat works without a picture
            print("avatar:", e, flush=True)

    # --- tool bridge
    def worker(self):
        """Act on a reply once Muse stops streaming edits into it."""
        latest = {}
        while True:
            try:
                msg = self.jobs.get(timeout=0.5)
                latest[msg["id"]] = (msg, time.time())
            except queue.Empty:
                pass
            settled = [m for m, t in latest.values() if time.time() - t >= STREAM_SETTLE]
            for msg in settled:
                del latest[msg["id"]]
                self.handle_reply(msg)

    def handle_reply(self, msg):
        if msg["id"] in self.seen:
            return
        self.seen = (self.seen + [msg["id"]])[-500:]
        with open(SEEN + ".tmp", "w") as f:
            json.dump(self.seen, f)
        os.replace(SEEN + ".tmp", SEEN)
        reqs = tool_requests(msg["text"])
        if not reqs:
            return
        if time.time() - msg["ts"] > 900:
            self.event({"tool": reqs[0].get("tool"), "summary": "skipped a request older than 15 minutes",
                        "state": "expired"})
            return
        results = []
        for req in reqs[:5]:
            results.append(f"[{req.get('tool')}] " + self.run_request(req))
        self.send(clip(PC + " result\n\n" + "\n\n".join(results), 6000))

    def event(self, ev):
        ev = {"t": "tool", "ts": time.time(), **ev}
        self.broadcast(ev)
        if ev.get("state") not in ("pending", "running", "touch"):
            append_event(ev)

    def run_request(self, req):
        name = req.get("tool")
        spec = TOOLS.get(name)
        summary = describe(req)
        eid = secrets.token_hex(4)
        arg, ref = tool_arg(req)
        base = {"id": eid, "tool": name, "summary": summary, "arg": arg, "ref": ref}
        if not spec:
            self.event({**base, "state": "error", "out": "unknown tool"})
            return f"unknown tool; available: {', '.join(TOOLS)}"
        tier = approval_tier(self.cfg, name)
        ok, how = self.approve(summary, json.dumps(req, ensure_ascii=False)[:300], tier)
        if not ok:
            self.event({**base, "state": "denied", "how": how})
            return f"the owner did not approve this ({how})"
        self.event({**base, "state": "running"})
        start = time.time()
        try:
            out = spec[0](req, self.cfg) if spec[0] else self.tool_send_file(req)
            state = "done"
        except ToolError as e:
            out, state = f"error: {e}", "error"
        except Exception as e:
            out, state = f"error: {type(e).__name__}: {e}", "error"
        first = next((ln.strip() for ln in str(out).splitlines() if ln.strip()), "")
        self.event({**base, "state": state, "how": how, "ms": int((time.time() - start) * 1000),
                    "out": REF_RE.sub(lambda mt: short_ref(mt.group(0)), first)[:90]})
        return out

    def approve(self, summary, detail, tier):
        aid = secrets.token_hex(8)
        os.makedirs(DEC_DIR, mode=0o700, exist_ok=True)
        dec = os.path.join(DEC_DIR, aid + ".dec")
        head = f"{self.cfg.get('name', 'Muse')} wants to {summary}"
        body = detail + ("\nApprove, then touch the sensor." if tier == "touch" else "")
        nid = notify("--print-id", "-u", "critical", *mark("approval.svg"), head, body,
                     "--action", "Approve", ANSWER, aid, "approve", DEC_DIR,
                     "--action", "Deny", ANSWER, aid, "deny", DEC_DIR)
        self.pending[aid] = {"summary": summary, "tier": tier, "state": "ask"}
        self.broadcast({"t": "approval", "id": aid, "summary": summary, "tier": tier, "state": "ask"})
        deadline = time.time() + int(self.cfg.get("approval_timeout", 300))
        choice = "timeout"
        while time.time() < deadline:
            if os.path.exists(dec):
                with open(dec) as f:
                    choice = f.read().strip()
                os.unlink(dec)
                break
            time.sleep(0.2)
        how = {"approve": "approved", "deny": "denied"}.get(choice, "timed out")
        if choice == "approve" and tier == "touch":
            self.pending[aid]["state"] = "touch"
            self.broadcast({"t": "approval", "id": aid, "summary": summary, "tier": tier, "state": "touch"})
            if nid:
                notify("-r", nid, "-u", "critical", *mark("approval.svg"), "Touch ID · confirm", head)
            if touch_prompt(aid, self.cfg.get("name", "Muse"), summary):
                how = "Touch ID"
            else:
                choice, how = "deny", "Touch ID failed"
        del self.pending[aid]
        self.broadcast({"t": "approval_done", "id": aid, "ok": choice == "approve"})
        if nid:
            verdict = "Approved" if choice == "approve" else ("Denied" if how != "timed out" else "Timed out")
            notify("-r", nid, "--transient", "-u", "normal",
                   *mark("approved.svg" if choice == "approve" else "denied.svg"), f"{verdict} · {head}", "")
        return choice == "approve", how

    def main(self):
        os.makedirs(STATE, exist_ok=True)
        threading.Thread(target=self.serve_clients, daemon=True).start()
        while not authenticated():
            self.status = "unlinked"
            time.sleep(15)
        port = self.http_server()
        threading.Thread(target=self.worker, daemon=True).start()
        threading.Thread(target=self.resolve_chat, daemon=True).start()
        code = self.sync(port)
        print(f"wacli sync exited {code}", flush=True)
        sys.exit(1)


def fire(tid):
    path = os.path.join(TASKS, tid + ".json")
    with open(path) as f:
        task = json.load(f)
    if task["mode"] == "muse":
        cfg = load_config()
        wacli("send", "text", "--to", cfg["chat"], "--message", "⏰ Scheduled task: " + task["text"], timeout=120)
    else:
        notify("-u", "critical", f"⏰ {cfg_name()}", task["text"])
    append_event({"t": "tool", "ts": time.time(), "tool": "schedule", "state": "done",
                  "summary": f"ran scheduled task {q(task['text'], 50)}", "how": "timer"})
    if task.get("once"):
        os.unlink(path)


def cfg_name():
    return load_config().get("name", "Muse")


# --------------------------------------------------------------------- TUI

def rgb(c, bg=False):
    if c is None:  # the terminal's own colors: nothing painted behind the chat
        return "\x1b[49m" if bg else "\x1b[39m"
    return f"\x1b[{48 if bg else 38};2;{c[0]};{c[1]};{c[2]}m"


def hexc(h):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


# Dark palette. BLUE is Meta's blue (#0082FB, the light end of the Meta logo and Muse app icon gradient):
# the accent for outgoing frames, the prompt, selection, links and read ticks. GREEN marks success only.
BG = None
TEXT = hexc("#e9edef")
DIM = hexc("#8696a0")
OUTDIM = hexc("#8fb3e8")  # metadata inside outgoing (blue-framed) bubbles
BLUE = hexc("#0082fb")
GREEN = hexc("#00a884")
AMBER = hexc("#ffd279")
RED = hexc("#f15c6d")
INLINE_C = hexc("#8a9aa6")  # incoming bubble and idle frames, a little brighter than the BLUE outgoing frames

BOLD, ITAL, MONO, STRIKE, LINK = 1, 2, 4, 8, 16
REACTIONS = ["👍", "❤️", "😂", "😮", "😢", "🙏"]


def cwidth(ch, prev=""):
    o = ord(ch)
    if ch == "\ufe0f":
        return 1 if prev and ord(prev) >= 0x2000 and cwidth(prev) == 1 else 0
    if o < 32 or 0x7f <= o < 0xa0 or o == 0x200d or ch == "\ufe0e" or 0x1f3fb <= o <= 0x1f3ff:
        return 0
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def swidth(s):
    w, prev = 0, ""
    for ch in s:
        w += cwidth(ch, prev)
        prev = ch
    return w


INLINE = re.compile(r"\*\*(.+?)\*\*|(?<!\w)\*(\S(?:[^*]*?\S)?)\*(?!\w)|(?<!\w)_(\S(?:[^_]*?\S)?)_(?!\w)"
                    r"|(?<!\w)~(\S(?:[^~]*?\S)?)~(?!\w)|`([^`\n]+)`")


def inline_styles(text, base=0):
    out, pos = [], 0
    for m in INLINE.finditer(text):
        out += [(c, base) for c in text[pos:m.start()]]
        for i, st in zip(range(1, 6), (BOLD, BOLD, ITAL, STRIKE, MONO)):
            if m.group(i) is not None:
                out += [(c, base | st) for c in m.group(i)]
        pos = m.end()
    return out + [(c, base) for c in text[pos:]]


def rich(text):
    """Message text -> styled chars; ```pc blocks shrink to one tool line."""
    if not BLOCK.search(text) and text.lstrip()[:1] in ("{", "["):
        reqs = tool_requests(text)
        if reqs:
            return [(c, ITAL) for c in "\n".join("⚙ " + describe(r) for r in reqs)]
    out, pos = [], 0
    for m in BLOCK.finditer(text):
        before = text[pos:m.start()].strip("\n")
        if before:
            out += inline_styles(before) + [("\n", 0)]
        reqs = tool_requests(m.group(0))
        if reqs:
            out += [(c, ITAL) for c in "\n".join("⚙ " + describe(r) for r in reqs)]
        else:
            out += [(c, MONO) for c in m.group(2).strip("\n")]
        out.append(("\n", 0))
        pos = m.end()
    out += inline_styles(text[pos:].strip("\n") if pos else text)
    while out and out[-1][0] == "\n":
        out.pop()
    return out


def wrap(chars, width):
    lines, cur, curw = [], [], 0

    def flush():
        nonlocal cur, curw
        while cur and cur[-1][0] == " ":
            cur.pop()
        lines.append(cur)
        cur, curw = [], 0

    words, word = [], []
    for ch in chars:
        if ch[0] == "\n":
            if word:
                words.append(word)
            words.append(None)
            word = []
        elif ch[0] == " ":
            word.append(ch)
            words.append(word)
            word = []
        else:
            word.append(ch)
    if word:
        words.append(word)
    for w in words:
        if w is None:
            flush()
            continue
        ww = swidth("".join(c for c, _ in w).rstrip(" "))
        if curw + ww > width and cur:
            flush()
        while swidth("".join(c for c, _ in w)) > width:
            take, tw, prev = [], 0, ""
            for c in w:
                cwc = cwidth(c[0], prev)
                if tw + cwc > width:
                    break
                take.append(c)
                tw += cwc
                prev = c[0]
            if cur:
                flush()
            cur, curw = take, tw
            flush()
            w = w[len(take):]
        cur += w
        curw += swidth("".join(c for c, _ in w))
    if cur or not lines:
        flush()
    return lines


def styled_str(chars, fg, bg):
    out, last = [], None
    for ch, st in chars:
        if st != last:
            sgr = "\x1b[0m" + rgb(bg, True) + rgb(BLUE if st & LINK else DIM if st & MONO else fg)
            if st & LINK:
                sgr += "\x1b[4m"
            if st & BOLD:
                sgr += "\x1b[1m"
            if st & ITAL:
                sgr += "\x1b[3m"
            if st & STRIKE:
                sgr += "\x1b[9m"
            out.append(sgr)
            last = st
        out.append(ch)
    return "".join(out)


def day_label(ts):
    d = dt.date.fromtimestamp(ts)
    today = dt.date.today()
    if d == today:
        return "Today"
    if d == today - dt.timedelta(days=1):
        return "Yesterday"
    if (today - d).days < 7:
        return d.strftime("%A")
    return d.strftime("%-d %B %Y")


class Line:
    __slots__ = ("pad", "body", "width", "ref", "img", "links")

    def __init__(self, pad=0, body="", width=0):
        self.pad, self.body, self.width = pad, body, width
        self.ref = None  # the message this row belongs to (clicks open its file)
        self.img = None  # (path, px_w, px_h, rows): sixel drawn at this row
        self.links = []  # (first col, last col, target), screen columns, 1-based


def link_chars(chars, shown):
    """Mark the shortened refs in styled chars as links."""
    text = "".join(c for c, _ in chars)
    for disp in shown:
        start = 0
        while (i := text.find(disp, start)) >= 0:
            for k in range(i, i + len(disp)):
                chars[k] = (chars[k][0], chars[k][1] | LINK)
            start = i + len(disp)
    return chars


def row_links(row, shown):
    """(start col, end col, target) of link runs in one wrapped row."""
    out, col, run, run_start, prev = [], 0, "", 0, ""
    for c, st in row + [("", 0)]:
        if st & LINK:
            if not run:
                run_start = col
            run += c
        elif run:
            target = next((t for d, t in shown.items() if run in d), None)
            if target:
                out.append((run_start, col, target))
            run = ""
        col += cwidth(c, prev) if c else 0
        prev = c
    return out


MEDIA_ICON = {"image": "📷", "sticker": "📷", "video": "🎬", "audio": "🎵", "dir": "📁"}
IMG_ROWS = 10  # inline image height, in rows

# Diagrams: Mermaid text in a reply is drawn with Pele (pele.run) as an inline
# image. A ```mermaid fence counts, and so does a bare block that opens with a
# diagram keyword line, since WhatsApp's rich replies drop code fences.
PELE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pele", "render.mjs")
DIAGRAMS = os.path.join(STATE, "diagrams")
DIAGRAM_KEYS = ("flowchart|graph|sequenceDiagram|classDiagram|stateDiagram(?:-v2)?|erDiagram|gantt|pie|mindmap|"
                "timeline|gitGraph|journey|xychart(?:-beta)?|quadrantChart|block(?:-beta)?|kanban|sankey(?:-beta)?|"
                "requirementDiagram|architecture(?:-beta)?|packet(?:-beta)?|radar(?:-beta)?|treemap(?:-beta)?|"
                "venn|treeView")
DIAGRAM_START = re.compile(rf"^\s*(?:{DIAGRAM_KEYS})(?:\s+(?:TB|TD|BT|RL|LR)|\s+title\b.*)?\s*$")


def segments(text):
    """("text", s) and ("diagram", mermaid source) parts of a message."""
    out, buf = [], []
    lines = text.split("\n")

    def flush():
        if buf:
            out.append(("text", "\n".join(buf)))
            buf.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```mermaid"):
            j = i + 1
            while j < len(lines) and not lines[j].strip().startswith("```"):
                j += 1
            flush()
            out.append(("diagram", "\n".join(lines[i + 1:j])))
            i = j + 1
            continue
        if DIAGRAM_START.match(line):
            j = i
            while j < len(lines) and lines[j].strip() and not lines[j].strip().startswith("```"):
                j += 1
            if j - i >= 2:
                flush()
                out.append(("diagram", "\n".join(lines[i:j])))
                i = j
                continue
        buf.append(line)
        i += 1
    flush()
    return out


def term_font():
    try:
        with open(os.path.expanduser("~/.config/foot/foot.ini")) as f:
            for line in f:
                if line.startswith("font="):
                    return line[5:].split(":")[0].split(",")[0].strip()
    except OSError:
        pass
    return "monospace"


class TUI:
    def __init__(self):
        self.cfg = load_config()
        self.name = self.cfg.get("name", "Muse")
        self.jid = self.cfg.get("chat", "")
        self.msgs = []
        self.events = []
        self.approvals = {}
        self.status = "offline"
        self.presence = ""
        self.input = []
        self.cur = 0
        self.scroll = 0
        self.sock = None
        self.sockbuf = b""
        self.last_connect = 0
        self.dirty = True
        self.avatar_drawn = False
        self.avatar_cache = {}
        self.resized = True
        self.notice = ""
        self.inbuf = b""
        self.paste = None
        self.skills = load_skills()
        self.notes = []  # local-only cards (slash command output), never sent
        self.pick = 0
        self.view = "chat"  # or "library"
        self.lib = {"tab": "shared", "sel": 0, "top": 0, "cwd": HOME, "hidden": False}
        self.lib_items_cache = []
        self.attach = None  # file waiting to be sent with the next message
        self.cell = None  # (px per column, px per row) once the terminal reports it
        self.view_h = 20
        self.bg = "#000000"
        self.dims, self.sixels = {}, {}
        self.hits, self.geo = {}, {}
        self.last_click = (0.0, -1)
        self.media_index = {}
        self.diagram_errors = {}
        self.font = term_font()
        self.react_to = None  # message picked for a reaction (reaction bar open)
        self.conn = {}  # connector key -> (state, detail); "checking" while a probe runs

    # --- data
    def load(self):
        if self.jid:
            try:
                self.msgs = history(self.jid)
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                self.notice = f"history: {e}"
        self.media_index = load_media_index()
        for m in self.msgs:
            if m.get("media"):
                m["media"]["path"] = self.media_index.get(m["id"], "")
        self.events = [e for e in read_events() if e.get("t") == "tool"]
        self.dirty = True

    def connect(self):
        self.last_connect = time.time()
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(SOCK)
            s.setblocking(False)
            self.sock = s
        except OSError:
            self.sock = None
            self.status = "offline"

    def tx(self, obj):
        if not self.sock:
            self.notice = "The Muse service is not running (systemctl --user start muse-chat)."
            self.dirty = True
            return False
        try:
            self.sock.sendall((json.dumps(obj) + "\n").encode())
            return True
        except OSError:
            self.sock = None
            return False

    def on_event(self, ev):
        kind = ev.get("t")
        self.dirty = True
        if kind == "hello":
            self.status = ev.get("status", "")
            self.name = ev.get("name") or self.name
            self.approvals = {p["id"]: p for p in ev.get("pending", [])}
            if ev.get("chat") and ev["chat"] != self.jid:
                self.jid = ev["chat"]
                self.load()
        elif kind == "status":
            self.status = ev.get("status", "")
        elif kind == "msg":
            if ev.get("chat") and self.jid and ev["chat"] != self.jid:
                return
            if not ev["from_me"]:
                self.presence = ""
            for i, m in enumerate(self.msgs):
                if (ev.get("nonce") and m.get("nonce") == ev["nonce"]) or (ev["id"] and m["id"] == ev["id"]):
                    self.msgs[i] = {**m, **ev, "status": max(m.get("status", 0), ev.get("status", 1))}
                    break
            else:
                self.msgs.append(ev)
        elif kind == "receipt":
            level = 3 if ev.get("type") in ("read", "played") else 2
            ids = set(ev.get("ids") or [])
            for m in self.msgs:
                if m["id"] in ids:
                    m["status"] = max(m.get("status", 1), level)
        elif kind == "presence":
            self.presence = {"composing": "typing…", "responding": "typing…",
                             "working": "working…"}.get(ev.get("state"), "")
        elif kind == "tool":
            self.events = [e for e in self.events if e.get("id") != ev.get("id") or not ev.get("id")] + [ev]
        elif kind == "approval":
            self.approvals[ev["id"]] = ev
        elif kind == "approval_done":
            self.approvals.pop(ev["id"], None)
        elif kind == "error":
            self.notice = ev.get("text", "")
            for m in self.msgs:
                if ev.get("nonce") and m.get("nonce") == ev["nonce"]:
                    m["status"] = -1
        elif kind == "avatar":
            self.avatar_cache.clear()
            self.avatar_drawn = False
        elif kind == "reaction":
            apply_reaction(self.msgs, ev)
        elif kind == "media":
            self.media_index[ev["id"]] = ev["path"]
            for m in self.msgs:
                if m["id"] == ev["id"] and m.get("media"):
                    m["media"]["path"] = ev["path"]

    def pump_socket(self):
        try:
            chunk = self.sock.recv(65536)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        if not chunk:
            self.sock = None
            self.status = "offline"
            self.dirty = True
            return
        self.sockbuf += chunk
        while b"\n" in self.sockbuf:
            line, self.sockbuf = self.sockbuf.split(b"\n", 1)
            try:
                self.on_event(json.loads(line))
            except ValueError:
                pass

    # --- layout
    def size(self):
        try:
            r, c, xp, yp = struct.unpack("HHHH", fcntl.ioctl(1, termios.TIOCGWINSZ, b"\0" * 8))
        except OSError:
            r, c, xp, yp = 24, 80, 0, 0
        return r, c, xp, yp

    def timeline(self, cols):
        items = [("m", m["ts"], m) for m in self.msgs] + [("n", n["ts"], n) for n in self.notes]
        items += [("e", e.get("ts", 0), e) for e in self.events if e.get("state") not in ("running",)
                  or time.time() - e.get("ts", 0) < 900]
        items.sort(key=lambda x: x[1])
        lines, last_day, last_side = [], None, None
        maxw = max(16, min(int(cols * 0.86), 120)) - 6  # text width; frame and padding take 6
        for kind, ts, it in items:
            day = day_label(ts)
            if day != last_day:
                lines += [Line()] + self.pill(day.upper() if day in ("Today", "Yesterday") else day, cols, DIM)
                last_day, last_side = day, None
            if kind == "e":
                lines += [Line()] + self.tool_pill(it, cols)
                last_side = "pill"
                continue
            if kind == "n":
                rows = wrap([(c, 0) for c in it["text"]], max(16, cols - 12))
                body = [(styled_str(r, DIM, BG), swidth("".join(c for c, _ in r))) for r in rows]
                inner = max(w for _, w in body)
                lines += [Line()] + self.box(body, inner, max(0, (cols - inner - 4) // 2), BG, INLINE_C)
                last_side = "pill"
                continue
            text = it["text"]
            if it["from_me"] and text.startswith(PC):
                first = text.split("\n", 1)[0]
                label = "Shared the PC toolkit with " + self.name if "toolkit" in first else "Sent results to " + self.name
                lines += [Line()] + self.pill("\U0001f5a5 " + label + " · " + time.strftime("%H:%M", time.localtime(ts)), cols, DIM)
                last_side = "pill"
                continue
            side = "out" if it["from_me"] else "in"
            lines += ([] if side == last_side else [Line()]) + self.bubble(it, maxw, cols)
            last_side = side
        for aid, ap in self.approvals.items():
            lines += [Line()] + self.approval_card(ap, cols)
        return lines

    @staticmethod
    def box(rows, inner, pad, bg, line, foot="", foot_w=0, badge="", badge_w=0):
        """Rows of (body, width) in a rounded box-drawing frame. The bottom edge
        carries `badge` on the left (reactions) and `foot` on the right (time)."""
        frame = rgb(BG, True) + rgb(line)
        out = [Line(pad, frame + "╭" + "─" * (inner + 2) + "╮", inner + 4)]
        for body, w in rows:
            out.append(Line(pad, frame + "│" + rgb(bg, True) + " " + body + "\x1b[0m" + rgb(bg, True) +
                            " " * (inner - w) + " " + frame + "│", inner + 4))
        left, lw = ("╰ " + badge + "\x1b[0m" + frame + " ", badge_w + 3) if badge else ("╰", 1)
        right, rw = (" " + foot + "\x1b[0m" + frame + " ─╯", foot_w + 4) if foot else ("╯", 1)
        out.append(Line(pad, frame + left + "─" * (inner + 4 - lw - rw) + right, inner + 4))
        return out

    def pill(self, text, cols, fg):
        w = swidth(text)
        return [Line(max(0, (cols - w) // 2), rgb(fg) + text, w)]

    def tool_pill(self, ev, cols):
        """A capability call as a REPL exchange: the command, then its result."""
        state = ev.get("state")
        icon, color = {"done": ("✓", GREEN), "error": ("✗", RED), "denied": ("✗", RED),
                       "running": ("…", AMBER)}.get(state, ("·", DIM))
        cmd = (ev.get("tool") or "tool").replace("_", ".", 1)
        arg = clean(ev.get("arg") if "arg" in ev else ev.get("summary", ""))
        room = max(10, cols - 8 - len(cmd))
        arg = arg if swidth(arg) <= room else arg[:room - 1] + "…"
        ref = ev.get("ref")
        head = Line(2, rgb(BLUE) + "❯ " + rgb(TEXT) + "\x1b[1m" + cmd + "\x1b[22m " +
                    (rgb(BLUE) + "\x1b[4m" if ref else rgb(OUTDIM)) + arg + "\x1b[24m", 3 + len(cmd) + swidth(arg))
        if ref:
            x0 = 2 + 1 + 2 + len(cmd) + 1
            head.links = [(x0, x0 + swidth(arg), ref)]
        result = clean({"denied": "blocked", "running": "running…"}.get(state) or ev.get("out") or state or "")
        meta = [s for s in (ev.get("how") if ev.get("how") not in (None, "auto") else "",
                            f"{ev['ms'] / 1000:.1f}s" if ev.get("ms") is not None and state == "done" else "") if s]
        tail = (" · " + " · ".join(meta)) if meta else ""
        room = max(10, cols - 10 - swidth(tail))
        result = result if swidth(result) <= room else result[:room - 1] + "…"
        body = Line(4, rgb(DIM) + "↳ " + rgb(color) + icon + " " + rgb(TEXT if state == "done" else color) + result +
                    rgb(DIM) + tail, 4 + swidth(result + tail))
        return [head, body]

    def approval_card(self, ap, cols):
        maxw = max(16, min(cols - 8, 70))
        rows = wrap([(c, BOLD) for c in f"{self.name} wants to {ap['summary']}"], maxw)
        if ap.get("state") == "touch":
            rows.append([(c, 0) for c in "Touch the fingerprint sensor to confirm"])
            accent = AMBER
        else:
            rows.append([(c, 0) for c in "y approve · n deny" + (" · then Touch ID" if ap.get("tier") == "touch" else "")])
            accent = BLUE
        body = [(styled_str(r, TEXT if i < len(rows) - 1 else accent, BG), swidth("".join(c for c, _ in r)))
                for i, r in enumerate(rows)]
        inner = max(w for _, w in body)
        return self.box(body, inner, max(0, (cols - inner - 4) // 2), BG, accent)

    def bubble(self, m, maxw, cols):
        mine = m["from_me"]
        bg, fg, meta_fg = BG, TEXT, (OUTDIM if mine else DIM)
        stamp = time.strftime("%H:%M", time.localtime(m["ts"]))
        status = m.get("status", 1)
        tick = ""
        if mine:
            tick = {-1: " !", 0: " ◷", 1: " ✓"}.get(status, " ✓✓")
        meta_w = swidth(stamp + tick)
        reacts = "".join((m.get("reactions") or {}).values())
        badge_w = swidth(reacts)
        links = {}  # body row -> [(start, end, target)] relative to the text column
        body, imgs = [], []  # imgs: (body row, (path, px_w, px_h, rows))
        md = m.get("media")
        if md:
            path = md.get("path") or ""
            have = bool(path) and os.path.exists(path)
            spec = self.image_spec(path, maxw) if have and md["type"] in ("image", "sticker") else None
            if spec:
                icols, irows, pw, ph = spec
                imgs.append((len(body), (path, pw, ph, irows)))
                body += [(rgb(DIM) + ("image" if k == irows // 2 else "").center(icols), icols)
                         for k in range(irows)]
            else:
                name = md.get("name") or (os.path.basename(path) if have else md["type"])
                for r in wrap([(c, BOLD) for c in f"{MEDIA_ICON.get(md['type'], '📄')} {name}"], maxw):
                    body.append((styled_str(r, TEXT, bg), swidth("".join(c for c, _ in r))))
                sub = f"{human_size(os.path.getsize(path))} · click to open" if have else "downloading…"
                body.append((rgb(DIM) + sub, swidth(sub)))
        for kind, part in segments(m["text"]):
            if kind == "diagram":
                png = self.diagram(part, maxw)
                fit = self.fit_image(png, maxw, max(4, self.view_h - 4)) if png else None
                if fit:
                    c, r, pw, ph = fit
                    imgs.append((len(body), (png, pw, ph, r)))
                    body += [(rgb(DIM) + ("diagram" if k == r // 2 else "").center(c), c) for k in range(r)]
                    continue
                part = "```\n" + part + "\n```"  # no diagram: show its source
            if part.strip():
                shown = {}

                def shorten(mt):
                    disp = short_ref(mt.group(0))
                    shown[disp] = ref_target(mt.group(0))
                    return disp

                text = REF_RE.sub(shorten, part.strip("\n"))
                for r in wrap(link_chars(rich(text), shown), maxw):
                    if shown:
                        links[len(body)] = row_links(r, shown)
                    body.append((styled_str(r, fg, bg), swidth("".join(c for c, _ in r))))
        inner = max([w for _, w in body] + [meta_w + 1 + (badge_w + 3 if reacts else 0)])
        # Edges line up with the message field: its frame spans columns 2..cols-1.
        pad = cols - inner - 5 if mine else 1
        meta = rgb(meta_fg) + stamp + (rgb(BLUE) if status >= 3 else "") + tick
        frame = AMBER if self.react_to is m else BLUE if mine else INLINE_C
        out = self.box(body, inner, pad, bg, frame, meta, meta_w, reacts, badge_w)
        for ln in out:
            ln.ref = m
        for row, img in imgs:
            out[1 + row].img = img
        for row, spans in links.items():
            out[1 + row].links = [(pad + 3 + a, pad + 3 + b, t) for a, b, t in spans]
        return out

    def diagram(self, src, maxw):
        """PNG of a Mermaid diagram drawn by Pele in this terminal's colors, cached on disk."""
        if not self.cell:
            return None
        cw, ch = self.cell
        px, fs = int(maxw * cw), max(12, round(ch * 0.78))
        key = hashlib.sha1(f"{src}|{px}|{fs}|{self.bg}|{self.font}|{BLUE}".encode()).hexdigest()[:16]
        path = os.path.join(DIAGRAMS, key + ".png")
        if os.path.exists(path):
            return path
        if key in self.diagram_errors:
            return None
        hexs = lambda c: "#%02x%02x%02x" % c
        try:
            p = subprocess.run([which("node", "bun"), PELE, str(px), self.bg, hexs(TEXT), hexs(DIM), hexs(DIM),
                                "#202c33", "#182229", hexs(INLINE_C), hexs(BLUE), self.font, str(fs)],
                               input=src, capture_output=True, text=True, timeout=20)
            doc = json.loads(p.stdout or "{}")
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            doc = {"error": str(e)}
        if not doc.get("svg"):
            self.diagram_errors[key] = doc.get("error", "could not draw")
            return None
        os.makedirs(DIAGRAMS, exist_ok=True)
        r = subprocess.run(["rsvg-convert", "-b", self.bg, "-o", path + ".tmp"], input=doc["svg"].encode(),
                           capture_output=True, timeout=20)
        if r.returncode != 0:
            self.diagram_errors[key] = "svg render failed"
            return None
        os.replace(path + ".tmp", path)
        return path

    # --- images
    def image_spec(self, path, maxw):
        """(cols, rows, px_w, px_h) for an inline image, or None."""
        if not self.cell:
            return None
        cw, ch = self.cell
        if path not in self.dims:
            p = subprocess.run(["magick", path + "[0]", "-auto-orient", "-format", "%w %h", "info:"],
                               capture_output=True, text=True, timeout=15)
            parts = p.stdout.split()
            self.dims[path] = (int(parts[0]), int(parts[1])) if len(parts) == 2 and p.returncode == 0 else None
        if not self.dims[path]:
            return None
        w, h = self.dims[path]
        ph = min(IMG_ROWS, max(3, self.view_h - 4)) * ch
        pw = ph * w / h
        if pw > maxw * cw:
            pw, ph = maxw * cw, maxw * cw * h / w
        pw, ph = int(pw), int(ph) // 6 * 6
        if pw < 6 or ph < 6:
            return None
        return math.ceil(pw / cw), math.ceil(ph / ch), pw, ph

    def sixel(self, path, pw, ph):
        key = (path, pw, ph)
        if key not in self.sixels:
            p = subprocess.run(["magick", path + "[0]", "-auto-orient", "-resize", f"{pw}x{ph}!",
                                "-background", self.bg, "-flatten", "+dither", "sixel:-"], capture_output=True, timeout=30)
            self.sixels[key] = p.stdout.decode("ascii", "replace") if p.returncode == 0 else ""
        return self.sixels[key]

    def fit_image(self, path, max_cols, max_rows):
        """(cols, rows, px_w, px_h) to show an image inside a box of cells."""
        if not self.cell:
            return None
        cw, ch = self.cell
        if path not in self.dims:
            self.image_spec(path, max_cols)
        if not self.dims.get(path):
            return None
        w, h = self.dims[path]
        scale = min(max_cols * cw / w, max_rows * ch / h, 1.0 if w > 64 else 4.0)
        pw, ph = int(w * scale), int(h * scale) // 6 * 6
        if pw < 6 or ph < 6:
            return None
        return math.ceil(pw / cw), math.ceil(ph / ch), pw, ph

    def palette(self):
        """Commands matching a "/word" being typed, as (name, description)."""
        text = "".join(self.input)
        if not text.startswith("/") or " " in text or "\n" in text:
            return []
        word = text[1:].lower()
        cmds = [(n, d) for n, d in BUILTINS.items()] + [(n, d) for n, (d, _) in self.skills.items()]
        return [c for c in cmds if c[0].startswith(word)] + \
               [c for c in cmds if word and word in c[0] and not c[0].startswith(word)]

    def palette_lines(self, cols):
        items = self.palette()[:8]
        if not items:
            return []
        self.pick = min(self.pick, len(items) - 1)
        namew = max(len(n) for n, _ in items) + 1
        room = max(0, cols - 8 - (namew + 5))
        body = []
        for i, (name, desc) in enumerate(items):
            sel = i == self.pick
            desc = desc if swidth(desc) <= room else desc[:max(0, room - 1)] + "…"
            text = (rgb(BLUE) + "\x1b[1m› " if sel else rgb(DIM) + "  ") + ("/" + name).ljust(namew + 1) + \
                   "\x1b[22m" + rgb(TEXT if sel else DIM) + "  " + desc
            w = 2 + namew + 1 + 2 + swidth(desc)
            body.append((text, w))
        inner = min(max(w for _, w in body), cols - 8)
        body = [(t, min(w, inner)) for t, w in body]
        return self.box(body, inner, 2, BG, INLINE_C)

    def input_rows(self, width):
        """Hard-wrapped input rows plus the cursor's (row, column)."""
        rows, row, w, prev = [""], 0, 0, ""
        crow = ccol = 0
        for i, ch in enumerate(self.input + ["\0"]):
            if i == self.cur:
                crow, ccol = row, w
            if ch == "\0":
                break
            if ch == "\n":
                rows.append("")
                row, w, prev = row + 1, 0, ""
                continue
            cw = cwidth(ch, prev)
            if w + cw > width:
                rows.append("")
                row, w = row + 1, 0
                if i == self.cur:
                    crow, ccol = row, 0
            rows[row] += ch
            w += cw
            prev = ch
        if ccol >= width:
            crow, ccol = crow + 1, 0
            if crow >= len(rows):
                rows.append("")
        return rows, crow, ccol

    def subtitle(self):
        if self.status == "offline":
            return "offline · service not running"
        if self.status == "unlinked":
            return "WhatsApp not linked"
        if self.status == "logged_out":
            return "logged out · run muse-chat to relink"
        if not self.jid:
            return "looking for your Muse chat…"
        if self.presence:
            return self.presence
        if self.status in ("reconnecting", "disconnected", "connecting"):
            return "connecting…"
        last = self.msgs[-1] if self.msgs else None
        if last and last["from_me"] and not last["text"].startswith(PC) and time.time() - last["ts"] < 600:
            return "working…"
        if any(e.get("state") == "running" for e in self.events[-5:]):
            return "using your PC…"
        return self.cfg.get("subtitle") or "Muse by Meta"

    def avatar(self, xp, yp, rows, cols):
        """Sixel bytes and cell width for the header avatar (2 rows tall)."""
        if not xp or not yp or not os.path.exists(AVATAR):
            return None, 4
        cw, ch = xp / cols, yp / rows
        px = int(2 * ch) // 6 * 6
        ncols = int(-(-px // cw))
        key = (px, os.path.getmtime(AVATAR))
        if key not in self.avatar_cache:
            p = subprocess.run(["magick", AVATAR, "-resize", f"{px}x{px}", "sixel:-"],
                               capture_output=True, timeout=10)
            self.avatar_cache = {key: p.stdout if p.returncode == 0 else None}
        return self.avatar_cache[key], ncols

    def draw(self):
        rows, cols, xp, yp = self.size()
        self.cell = (xp / cols, yp / rows) if xp and yp else None
        out = ["\x1b[?2026h\x1b[?25l"]
        if self.resized:
            out.append("\x1b[0m\x1b[2J")
            self.avatar_drawn = False
            self.resized = False
        six, acols = self.avatar(xp, yp, rows, cols)
        tx = 2 + acols + 2
        # header: avatar, name, status, then a rule
        for r, text in ((1, "\x1b[1m" + rgb(TEXT) + self.name), (2, rgb(DIM) + self.subtitle())):
            out.append(f"\x1b[{r};{tx}H\x1b[0m\x1b[K" + text)
        if not self.avatar_drawn:
            if six:
                out.append("\x1b[1;2H" + six.decode("ascii", "replace"))
            else:
                ini = (self.name[:1] or "M").upper()
                out.append("\x1b[1;2H" + rgb(BLUE) + "╭──╮\x1b[2;2H╰" + "\x1b[1m" + ini + "\x1b[22m─╯")
            self.avatar_drawn = True
        # top-right: the library button (click, or ctrl+l)
        label = "✕ Close" if self.view == "library" else "▤ Library"
        bx = cols - swidth(label) - 1
        self.geo["button"] = bx
        out.append(f"\x1b[1;{bx}H\x1b[0m" + rgb(BLUE) + "\x1b[1m" + label + "\x1b[22m")
        out.append(f"\x1b[2;{cols - 7}H" + rgb(DIM) + ("esc" if self.view == "library" else "ctrl+l").rjust(6))
        out.append("\x1b[3;1H\x1b[0m" + rgb(INLINE_C) + "─" * cols)
        if self.view == "library":
            self.draw_library(out, rows, cols)
            out.append("\x1b[0m\x1b[?2026l")
            os.write(1, "".join(out).encode())
            self.dirty = False
            return
        # input: a framed field of at most 5 rows, one free row beneath it
        tw = cols - 8
        in_rows, crow, ccol = self.input_rows(tw)
        first = max(0, min(crow - 4, len(in_rows) - 5))
        in_rows, crow = in_rows[first:first + 5], crow - first
        ih = len(in_rows)
        top_frame = rows - ih - 2
        top_input = top_frame + 1
        view_h = top_frame - 5  # header + rule above, gap + notice row below
        self.view_h = view_h
        lines = self.timeline(cols)
        max_scroll = max(0, len(lines) - view_h)
        self.scroll = min(self.scroll, max_scroll)
        end = len(lines) - self.scroll
        window = lines[max(0, end - view_h):end]
        window = [Line()] * (view_h - len(window)) + window
        pal = self.palette_lines(cols)
        if pal:
            window = window[:max(0, view_h - len(pal))] + pal[-view_h:]
        for i, ln in enumerate(window):
            out.append(f"\x1b[{4 + i};1H\x1b[0m\x1b[K" + " " * max(0, ln.pad) + ln.body + "\x1b[0m")
        self.hits = {4 + i: ln for i, ln in enumerate(window)}
        uncovered = len(window) - (len(pal) if pal else 0)
        for i, ln in enumerate(window):  # images only when wholly on screen
            if ln.img and i + ln.img[3] <= uncovered:
                six = self.sixel(*ln.img[:3])
                if six:
                    out.append(f"\x1b[{4 + i};{ln.pad + 3}H" + six)
        if self.scroll:
            label = f"↓ {self.scroll} lines · ctrl+end"
            out.append(f"\x1b[{3 + view_h};{max(1, cols - swidth(label) - 1)}H" + rgb(BLUE) + label)
        out.append(f"\x1b[{top_frame - 1};1H\x1b[0m\x1b[K")
        self.geo["chip"] = self.geo["react"] = None
        if self.react_to is not None:
            x, spans = 3, []
            out.append("  " + rgb(AMBER) + "React ")
            x += 6
            for i, e in enumerate(REACTIONS):
                out.append(rgb(TEXT) + e + rgb(DIM) + f"{i + 1}  ")
                spans.append((x, x + swidth(e) + 1, e))
                x += swidth(e) + 3
            mine_now = (self.react_to.get("reactions") or {}).get("me")
            out.append(rgb(DIM) + ("· 0 remove " if mine_now else "") + "· esc")
            self.geo["react"] = (top_frame - 1, spans)
        elif self.notice:
            out.append(rgb(RED) + " " + clean(self.notice)[:cols - 2])
        elif self.attach:
            try:
                size = human_size(os.path.getsize(self.attach))
            except OSError:
                size = "missing"
            chip = f"📎 {os.path.basename(self.attach)} · {size}"
            out.append("  " + rgb(BLUE) + "\x1b[1m" + chip + "\x1b[22m" + rgb(DIM) + "   ✕ ctrl+x")
            self.geo["chip"] = top_frame - 1
        line = rgb(BLUE if self.input else INLINE_C)
        inner = cols - 6  # text, a space, the send mark
        out.append(f"\x1b[{top_frame};2H\x1b[0m\x1b[K" + line + "╭" + "─" * (inner + 2) + "╮")
        for i, row in enumerate(in_rows):
            r = top_input + i
            out.append(f"\x1b[{r};1H\x1b[0m\x1b[K\x1b[{r};2H" + line + "│ ")
            if not self.input:
                out.append(rgb(DIM) + ("Add a caption" if self.attach else "Message").ljust(tw))
            else:
                out.append(rgb(TEXT) + row + " " * (tw - swidth(row)))
            mark = ("➤" if self.input or self.attach else " ") if i == ih - 1 else " "
            out.append(" " + rgb(BLUE) + "\x1b[1m" + mark + "\x1b[22m " + line + "│")
        out.append(f"\x1b[{top_input + ih};1H\x1b[0m\x1b[K\x1b[{top_input + ih};2H" + line + "╰" + "─" * (inner + 2) + "╯")
        out.append(f"\x1b[{rows};1H\x1b[0m\x1b[K")
        out.append(f"\x1b[0m\x1b[{top_input + crow};{4 + ccol}H\x1b[?25h\x1b[?2026l")
        os.write(1, "".join(out).encode())
        self.dirty = False

    def on_resize(self, *_):
        self.resized = self.dirty = True

    # --- library
    def check_connectors(self, only=None):
        """Probe connectors in the background; the view fills in as each answers."""
        cfg = load_config()
        for key, _, _ in connectors(cfg):
            if key == "mcp+" or (only and key != only):
                continue
            self.conn[key] = ("checking", "checking…")

            def probe(k=key):
                self.conn[k] = check_connector(k, cfg)
                self.dirty = True

            threading.Thread(target=probe, daemon=True).start()

    def run_step(self, key, n):
        state = self.conn.get(key, ("", ""))[0]
        steps = coach_steps(key, state, load_config())
        if not 0 <= n < len(steps):
            return
        kind, target = steps[n][1]
        if kind == "url":
            open_path(target)
            return
        if kind == "app":
            subprocess.Popen(target, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            return
        # A floating terminal over the console; recheck the connector when it closes.
        p = subprocess.Popen(["foot", f"--app-id={SETUP_APP_ID}", f"--title={steps[n][0][:60]}", *target],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def after():
            p.wait()
            self.check_connectors(None if key in ("mcp+",) or key.startswith("mcp:") else key)

        threading.Thread(target=after, daemon=True).start()

    def lib_items(self):
        L = self.lib
        if L["tab"] == "connect":
            return [{"name": name, "key": key, "what": what, "dir": False, "type": "conn", "path": "",
                     "state": self.conn.get(key, ("", ""))[0], "meta": self.conn.get(key, ("", ""))[1]}
                    for key, name, what in connectors(load_config())]
        if L["tab"] == "shared":
            items = []
            for m in reversed(self.msgs):
                md = m.get("media")
                if not md:
                    continue
                path = md.get("path") or ""
                items.append({"name": md.get("name") or (os.path.basename(path) if path else md["type"]),
                              "path": path, "type": md["type"], "dir": False,
                              "meta": ("You" if m["from_me"] else self.name) + " · " +
                                      time.strftime("%b %-d %H:%M", time.localtime(m["ts"]))})
            return items
        cwd = L["cwd"]
        items = [{"name": "..", "path": os.path.dirname(cwd), "type": "dir", "dir": True, "meta": ""}] \
            if cwd != "/" else []
        try:
            entries = [e for e in os.scandir(cwd) if L["hidden"] or not e.name.startswith(".")]
        except OSError:
            entries = []
        rows = []
        for e in entries:
            try:
                is_dir = e.is_dir()
                st = e.stat()
            except OSError:
                continue
            rows.append({"name": e.name, "path": e.path, "dir": is_dir,
                         "type": "dir" if is_dir else media_kind(e.name),
                         "meta": time.strftime("%b %-d", time.localtime(st.st_mtime)) +
                                 ("" if is_dir else " · " + human_size(st.st_size)),
                         "mtime": st.st_mtime})
        rows.sort(key=lambda r: (not r["dir"], r["name"].lower()))
        return items + rows

    def draw_library(self, out, rows, cols):
        L = self.lib
        items = self.lib_items()
        self.lib_items_cache = items
        shared = sum(1 for m in self.msgs if m.get("media"))
        # tabs
        out.append("\x1b[4;1H\x1b[0m\x1b[K")
        x, self.geo["tabs"] = 3, []
        ok = sum(1 for s, _ in self.conn.values() if s == "ok")
        tabs = (("shared", f"Shared · {shared}"), ("browse", f"Browse · {tilde(L['cwd'])}"),
                ("connect", f"Connect · {ok}/{len(self.conn)}" if self.conn else "Connect"))
        for key, label in tabs:
            active = L["tab"] == key
            out.append(f"\x1b[4;{x}H" + (rgb(BLUE) + "\x1b[1;4m" if active else rgb(DIM)) + label + "\x1b[0m")
            self.geo["tabs"].append((x, x + swidth(label), key))
            x += swidth(label) + 4
        out.append(f"\x1b[5;1H\x1b[0m\x1b[K")
        top, height = 6, rows - 7
        lw = max(30, int(cols * 0.5))
        self.geo.update(list_top=top, list_h=height, list_w=lw)
        L["sel"] = max(0, min(L["sel"], len(items) - 1))
        if L["sel"] < L["top"]:
            L["top"] = L["sel"]
        elif L["sel"] >= L["top"] + height:
            L["top"] = L["sel"] - height + 1
        for r in range(height):
            out.append(f"\x1b[{top + r};1H\x1b[0m\x1b[K")
            idx = L["top"] + r
            if idx >= len(items):
                continue
            it = items[idx]
            sel = idx == L["sel"]
            icon = MEDIA_ICON.get(it["type"], "📄")
            meta = it["meta"]
            if it["type"] == "conn":
                icon = rgb({"ok": GREEN, "warn": AMBER, "off": RED}.get(it["state"], DIM)) + \
                    ("+" if it["key"] == "mcp+" else "●" if it["state"] != "checking" else "◌")
                meta = {"ok": "ready", "warn": "works · fix", "off": "set up", "checking": "…"}.get(it["state"], "")
            room = lw - 7 - swidth(meta)
            name = clean(it["name"]) + ("/" if it["dir"] and it["name"] != ".." else "")
            if swidth(name) > room:
                name = name[:max(1, room - 1)] + "…"
            out.append(f"\x1b[{top + r};2H" + (rgb(BLUE) + "\x1b[1m› " if sel else "  ") + icon + " " +
                       rgb(TEXT) + name + "\x1b[22m")
            out.append(f"\x1b[{top + r};{lw - swidth(meta)}H" + rgb(BLUE if sel else DIM) + meta)
        if not items:
            msg = "Nothing shared yet · tab to browse your PC and send a file" if L["tab"] == "shared" \
                else "Empty folder"
            out.append(f"\x1b[{top + 1};4H" + rgb(DIM) + msg)
        hint = {"shared": "↑↓ select · enter open · tab next · esc chat",
                "browse": "↑↓ select · enter open folder / attach file · ⌫ up · . hidden · o open · tab next · esc chat",
                "connect": "↑↓ select · 1-9 run a step · enter first step · r recheck · tab next · esc chat"}[L["tab"]]
        out.append(f"\x1b[{rows};1H\x1b[0m\x1b[K  " + rgb(DIM) + hint[:cols - 3])
        if items and L["tab"] == "connect":
            self.draw_coach(out, items[L["sel"]], top, height, lw + 2, cols)
        elif items:
            self.draw_preview(out, items[L["sel"]], top, height, lw + 2, cols)

    def draw_coach(self, out, it, top, height, x0, cols):
        """The guided setup card: what the connector gives, its state, numbered steps."""
        inner = cols - x0 - 4
        if inner < 16 or height < 6:
            return
        color = {"ok": GREEN, "warn": AMBER, "off": RED}.get(it["state"], INLINE_C)
        frame = rgb(color)
        out.append(f"\x1b[{top};{x0}H" + frame + "╭" + "─" * (inner + 2) + "╮")
        for r in range(1, height - 1):
            out.append(f"\x1b[{top + r};{x0}H" + frame + "│" + " " * (inner + 2) + "│")
        out.append(f"\x1b[{top + height - 1};{x0}H" + frame + "╰" + "─" * (inner + 2) + "╯")
        fit = lambda s: s if swidth(s) <= inner else s[:inner - 1] + "…"
        y = top + 1
        rows = [(rgb(TEXT) + "\x1b[1m", it["name"]), (rgb(DIM), it["what"]), ("", "")]
        status = {"ok": "● Ready", "warn": "● Working, worth fixing", "off": "● Not set up",
                  "checking": "◌ Checking…"}.get(it["state"], "")
        if status:
            rows += [(rgb(color), status), (rgb(DIM), it["meta"] if it["state"] != "checking" else ""), ("", "")]
        steps = coach_steps(it["key"], it["state"], load_config())
        self.geo["steps"] = []
        if steps:
            rows.append((rgb(DIM), "Guided setup"))
        for kind, text in rows:
            for line in wrap([(c, 0) for c in text], inner) if text else [[]]:
                if y < top + height - 1:
                    out.append(f"\x1b[{y};{x0 + 2}H" + kind + fit("".join(c for c, _ in line)) + "\x1b[22m")
                y += 1
        for i, (label, (kind, _)) in enumerate(steps):
            mark = {"url": "↗", "app": "⧉"}.get(kind, "❯")
            for j, line in enumerate(wrap([(c, 0) for c in label], inner - 6)):
                if y >= top + height - 1:
                    break
                lead = rgb(BLUE) + "\x1b[1m" + f"{i + 1}" + "\x1b[22m " + rgb(OUTDIM) + mark + " " if j == 0 else "    "
                out.append(f"\x1b[{y};{x0 + 2}H" + lead + rgb(TEXT) + "".join(c for c, _ in line))
                self.geo["steps"].append((y, i))
                y += 1
        if not steps and it["state"] == "ok":
            out.append(f"\x1b[{min(y, top + height - 2)};{x0 + 2}H" + rgb(DIM) + "Nothing to do.")

    def draw_preview(self, out, it, top, height, x0, cols):
        inner = cols - x0 - 4
        if inner < 12 or height < 6:
            return
        frame = rgb(INLINE_C)
        out.append(f"\x1b[{top};{x0}H" + frame + "╭" + "─" * (inner + 2) + "╮")
        for r in range(1, height - 1):
            out.append(f"\x1b[{top + r};{x0}H" + frame + "│" + " " * (inner + 2) + "│")
        out.append(f"\x1b[{top + height - 1};{x0}H" + frame + "╰" + "─" * (inner + 2) + "╯")
        path = it["path"]
        info = [it["name"], it["meta"]]
        body_rows = height - 2 - len(info) - 1
        if it["type"] in ("image", "sticker") and path and os.path.exists(path):
            fit = self.fit_image(path, inner, body_rows)
            if fit:
                c, r, pw, ph = fit
                six = self.sixel(path, pw, ph)
                if six:
                    out.append(f"\x1b[{top + 1 + (body_rows - r) // 2};{x0 + 2 + (inner - c) // 2}H" + six)
        else:
            lines = self.preview_text(it, body_rows, inner)
            for i, line in enumerate(lines):
                out.append(f"\x1b[{top + 1 + i};{x0 + 2}H" + rgb(DIM) + line)
        for i, line in enumerate(info):
            text = line if swidth(line) <= inner else line[:inner - 1] + "…"
            out.append(f"\x1b[{top + height - 1 - len(info) + i};{x0 + 2}H" +
                       (rgb(TEXT) + "\x1b[1m" if i == 0 else rgb(DIM)) + text + "\x1b[22m")

    def preview_text(self, it, nrows, width):
        path = it["path"]
        if it["dir"]:
            try:
                n = len([e for e in os.listdir(path) if self.lib["hidden"] or not e.startswith(".")])
            except OSError:
                return ["(cannot open)"]
            return [f"{n} items"]
        if not path or not os.path.exists(path):
            return ["downloading…"]
        try:
            with open(path, "rb") as f:
                data = f.read(8192)
        except OSError:
            return ["(cannot read)"]
        if b"\0" in data:
            return [mimetypes.guess_type(path)[0] or "binary file"]
        out = []
        for line in data.decode("utf-8", "replace").splitlines():
            line = clean(line.expandtabs(4))
            out.append(line if swidth(line) <= width else line[:width - 1] + "…")
            if len(out) >= nrows:
                break
        return out

    def lib_activate(self):
        items = self.lib_items_cache
        if not items:
            return
        it = items[self.lib["sel"]]
        if it["dir"]:
            self.lib.update(cwd=it["path"], sel=0, top=0)
        elif self.lib["tab"] == "shared":
            if it["path"] and os.path.exists(it["path"]):
                open_path(it["path"])
            else:
                self.notice = "Still downloading."
        else:
            self.attach = it["path"]
            self.set_view("chat")

    def set_view(self, view):
        self.view = view
        self.resized = self.dirty = True  # repaint from scratch: drops stale images

    def lib_key(self, k):
        L = self.lib
        n = len(self.lib_items_cache)
        page = max(1, self.geo.get("list_h", 10) - 1)
        if k in ("\x1b", "\x0c", "q"):
            self.set_view("chat")
        elif k == "\t":
            order = ["shared", "browse", "connect"]
            L.update(tab=order[(order.index(L["tab"]) + 1) % 3], sel=0, top=0)
            if L["tab"] == "connect" and not self.conn:
                self.check_connectors()
            self.resized = True
        elif L["tab"] == "connect" and self.lib_items_cache and (k.isdigit() and k != "0" or k == "\r"):
            self.run_step(self.lib_items_cache[L["sel"]]["key"], 0 if k == "\r" else int(k) - 1)
        elif L["tab"] == "connect" and k == "r":
            self.check_connectors()
        elif k in ("\x1b[A", "k"):
            L["sel"] = max(0, L["sel"] - 1)
        elif k in ("\x1b[B", "j"):
            L["sel"] = min(n - 1, L["sel"] + 1)
        elif k == "\x1b[5~":
            L["sel"] = max(0, L["sel"] - page)
        elif k == "\x1b[6~":
            L["sel"] = min(n - 1, L["sel"] + page)
        elif k in ("\x1b[H", "\x1bOH", "g"):
            L["sel"] = 0
        elif k in ("\x1b[F", "\x1bOF", "G"):
            L["sel"] = n - 1
        elif k in ("\r", "\x1b[C", "l"):
            if k == "\r" or (self.lib_items_cache and self.lib_items_cache[L["sel"]]["dir"]):
                self.lib_activate()
        elif k in ("\x7f", "\x1b[D", "h") and L["tab"] == "browse":
            parent = os.path.dirname(L["cwd"])
            L.update(cwd=parent, sel=0, top=0)
        elif k == "." and L["tab"] == "browse":
            L.update(hidden=not L["hidden"], sel=0, top=0)
        elif k == "o" and self.lib_items_cache:
            it = self.lib_items_cache[L["sel"]]
            if it["path"] and os.path.exists(it["path"]):
                open_path(it["path"])
        elif k.startswith("\x1b[<"):
            self.mouse(k)

    # --- mouse
    def mouse(self, k):
        m = re.match(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])", k)
        if not m or m.group(4) != "M":
            return
        b, x, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        L = self.lib
        if b in (64, 65):
            if self.view == "library":
                n = len(self.lib_items_cache)
                L["sel"] = max(0, min(n - 1, L["sel"] + (3 if b == 65 else -3)))
            else:
                self.scroll = self.scroll + 3 if b == 64 else max(0, self.scroll - 3)
            return
        if b != 0:
            return
        if y <= 2 and x >= self.geo.get("button", 10 ** 6):
            self.set_view("chat" if self.view == "library" else "library")
            return
        if self.view == "library":
            for x0, x1, key in self.geo.get("tabs", []):
                if y == 4 and x0 <= x < x1 and L["tab"] != key:
                    L.update(tab=key, sel=0, top=0)
                    if key == "connect" and not self.conn:
                        self.check_connectors()
                    self.resized = True
                    return
            if L["tab"] == "connect" and x > self.geo.get("list_w", 0):
                for row, i in self.geo.get("steps", []):
                    if row == y and self.lib_items_cache:
                        self.run_step(self.lib_items_cache[L["sel"]]["key"], i)
                        return
            top, h = self.geo.get("list_top", 6), self.geo.get("list_h", 0)
            if top <= y < top + h and x <= self.geo.get("list_w", 0):
                idx = L["top"] + y - top
                if idx < len(self.lib_items_cache):
                    now = time.time()
                    double = idx == L["sel"] and self.last_click[1] == idx and now - self.last_click[0] < 0.45
                    L["sel"] = idx
                    self.last_click = (now, idx)
                    if double:
                        self.lib_activate()
            return
        if self.geo.get("chip") == y and self.attach:
            self.attach = None
            return
        react = self.geo.get("react")
        if react and react[0] == y:
            for x0, x1, e in react[1]:
                if x0 <= x <= x1:
                    self.send_reaction(e)
            return
        ln = self.hits.get(y)
        if not ln:
            return
        for x0, x1, target in ln.links:
            if x0 <= x < x1:
                open_path(target)
                return
        if not ln.ref or not (ln.pad < x <= ln.pad + ln.width):
            return
        md = ln.ref.get("media")
        if md:  # a file bubble opens its file; ctrl+r reacts to it
            if md.get("path") and os.path.exists(md["path"]):
                open_path(md["path"])
            else:
                self.notice = "Still downloading."
        elif ln.ref.get("id") and not ln.ref["text"].startswith(PC):
            self.react_to = None if self.react_to is ln.ref else ln.ref  # click a bubble to react

    def send_reaction(self, emoji):
        m, self.react_to = self.react_to, None
        if m and m.get("id"):
            current = (m.get("reactions") or {}).get("me")
            self.tx({"t": "react", "to": m["id"], "emoji": "" if emoji == current else emoji})

    def on_paste(self, text):
        """A dropped or pasted file path becomes an attachment."""
        lines = text.strip().splitlines()
        if len(lines) == 1:
            p = lines[0].strip().strip("'\"")
            if p.startswith("file://"):
                p = urllib.parse.unquote(urllib.parse.urlparse(p).path)
            p = os.path.expanduser(p)
            if os.path.isfile(p):
                self.attach = p
                return
        self.insert(text)

    # --- input
    def send_input(self):
        text = "".join(self.input).strip()
        if self.attach:
            path, nonce = self.attach, secrets.token_hex(4)
            if not self.tx({"t": "send_file", "path": path, "caption": text, "nonce": nonce}):
                return
            self.msgs.append({"t": "msg", "id": "", "nonce": nonce, "from_me": True, "text": text,
                              "ts": time.time(), "status": 0,
                              "media": {"type": media_kind(path), "name": os.path.basename(path), "path": path}})
            self.attach = None
            self.input, self.cur, self.scroll, self.notice = [], 0, 0, ""
            return
        if not text:
            return
        if text.startswith("/"):
            name, _, arg = text[1:].partition(" ")
            name = name.lower()
            if name not in BUILTINS and name not in self.skills:
                self.notice = f"No command /{name}. Type / to see them."
                return
            if name in BUILTINS:
                self.builtin(name)
                self.input, self.cur, self.notice = [], 0, ""
                return
            text = expand_skill(self.skills[name][1], arg.strip())
            if not text:
                return
        nonce = secrets.token_hex(4)
        if not self.tx({"t": "send", "text": text, "nonce": nonce}):
            return
        self.msgs.append({"t": "msg", "id": "", "nonce": nonce, "from_me": True, "text": text,
                          "ts": time.time(), "status": 0})
        self.input, self.cur, self.scroll, self.notice = [], 0, 0, ""

    def note(self, text):
        self.notes.append({"ts": time.time(), "text": clean(text)})
        self.scroll = 0

    def builtin(self, name):
        if name == "teach":
            self.tx({"t": "teach"})
        elif name == "tasks":
            try:
                self.note("Scheduled on this PC\n" + t_schedule_list({}, self.cfg))
            except ToolError as e:
                self.note(f"Scheduled tasks: {e}")
        elif name == "attach":
            self.lib.update(tab="browse", sel=0, top=0)
            self.set_view("library")
        elif name == "library":
            self.lib.update(tab="shared", sel=0, top=0)
            self.set_view("library")
        elif name == "connect":
            self.lib.update(tab="connect", sel=0, top=0)
            self.check_connectors()
            self.set_view("library")
        elif name == "skills":
            self.skills = load_skills()
            rows = [f"/{n}  {d}" for n, (d, _) in self.skills.items()]
            self.note("Skills (edit or add files in " + tilde(SKILLS_DIR) + ")\n" + "\n".join(rows))

    def insert(self, s):
        s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
        self.input[self.cur:self.cur] = list(s)
        self.cur += len(s)

    def key(self, k):
        self.dirty = True
        if self.view == "library":
            self.lib_key(k)
            return
        if k == "\x0c":
            self.set_view("library")
            return
        if k == "\x18":
            self.attach = None
            return
        if self.react_to is not None and k in [str(i) for i in range(len(REACTIONS) + 1)] + ["\x1b"]:
            if k == "\x1b":
                self.react_to = None
            elif k == "0":
                self.react_to and self.tx({"t": "react", "to": self.react_to["id"], "emoji": ""})
                self.react_to = None
            else:
                self.send_reaction(REACTIONS[int(k) - 1])
            return
        if k == "\x12":  # ctrl+r: react to the latest reply
            self.react_to = next((m for m in reversed(self.msgs) if not m["from_me"] and m.get("id")), None)
            return
        if self.approvals and not self.input and k in ("y", "Y", "n", "N"):
            aid = next(iter(a for a, v in self.approvals.items() if v.get("state") == "ask"), None)
            if aid:
                self.tx({"t": "answer", "id": aid, "choice": "approve" if k in "yY" else "deny"})
            return
        pal = self.palette()
        if pal and k in ("\x1b[A", "\x1b[B", "\t", "\r"):
            self.pick = min(max(0, self.pick + {"\x1b[A": -1, "\x1b[B": 1}.get(k, 0)), min(len(pal), 8) - 1)
            if k in ("\t", "\r"):
                name = pal[self.pick][0]
                needs_input = name in self.skills and "{input}" in self.skills[name][1]
                self.input = list("/" + name + (" " if needs_input or k == "\t" else ""))
                self.cur = len(self.input)
                self.pick = 0
                if k == "\r" and not needs_input:
                    self.send_input()
            return
        if k == "\r":
            self.send_input()
        elif k == "\n":
            self.insert("\n")
        elif k in ("\x7f", "\x08"):
            if self.cur:
                self.cur -= 1
                del self.input[self.cur]
        elif k == "\x1b[3~":
            if self.cur < len(self.input):
                del self.input[self.cur]
        elif k in ("\x1b[D", "\x02"):
            self.cur = max(0, self.cur - 1)
        elif k in ("\x1b[C", "\x06"):
            self.cur = min(len(self.input), self.cur + 1)
        elif k in ("\x1b[H", "\x1bOH", "\x01"):
            self.cur = 0
        elif k in ("\x1b[F", "\x1bOF", "\x05"):
            self.cur = len(self.input)
        elif k == "\x15":
            del self.input[:self.cur]
            self.cur = 0
        elif k == "\x17":
            i = self.cur
            while i and self.input[i - 1] == " ":
                i -= 1
            while i and self.input[i - 1] not in " \n":
                i -= 1
            del self.input[i:self.cur]
            self.cur = i
        elif k == "\x03":
            self.input, self.cur = [], 0
        elif k == "\x04" and not self.input:
            raise SystemExit
        elif k in ("\x1b[5~", "\x1b[1;5A"):
            self.scroll += max(1, self.size()[0] // 2)
        elif k in ("\x1b[6~", "\x1b[1;5B"):
            self.scroll = max(0, self.scroll - max(1, self.size()[0] // 2))
        elif k == "\x1b[A":
            self.scroll += 1
        elif k == "\x1b[B":
            self.scroll = max(0, self.scroll - 1)
        elif k in ("\x1b[1;5F", "\x1b[4~", "\x1b[8~"):
            self.scroll = 0
        elif k.startswith("\x1b[<"):
            self.mouse(k)
        elif not k.startswith("\x1b") and k.isprintable():
            self.insert(k)

    def keys(self, data):
        """Split raw input into keys; bracketed paste arrives as one insert."""
        self.inbuf += data
        out = []
        while self.inbuf:
            if self.paste is not None:
                end = self.inbuf.find(b"\x1b[201~")
                if end < 0:
                    self.paste += self.inbuf
                    self.inbuf = b""
                    break
                self.paste += self.inbuf[:end]
                self.inbuf = self.inbuf[end + 6:]
                out.append(("paste", self.paste.decode("utf-8", "replace")))
                self.paste = None
                continue
            if self.inbuf.startswith(b"\x1b[200~"):
                self.paste, self.inbuf = b"", self.inbuf[6:]
                continue
            if self.inbuf[:1] == b"\x1b":
                m = re.match(rb"\x1b(\[<[\d;]*[Mm]|\[[\d;]*[~A-Za-z]|O[A-Za-z])", self.inbuf)
                if m:
                    out.append(("key", m.group(0).decode()))
                    self.inbuf = self.inbuf[m.end():]
                    continue
                if len(self.inbuf) < 3 and not self.inbuf[1:2].isalpha():
                    break  # partial sequence; wait for the rest
                out.append(("key", "\x1b"))
                self.inbuf = self.inbuf[1:]
                continue
            b0 = self.inbuf[0]
            n = 1 if b0 < 0x80 else 2 if b0 >> 5 == 6 else 3 if b0 >> 4 == 14 else 4
            if len(self.inbuf) < n:
                break
            out.append(("key", self.inbuf[:n].decode("utf-8", "replace")))
            self.inbuf = self.inbuf[n:]
        return out

    def run(self):
        if not self.sock:
            self.connect()
        if not self.sock:
            subprocess.run(["systemctl", "--user", "start", SERVICE], capture_output=True, timeout=20)
            time.sleep(0.5)
            self.connect()
        self.load()
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        signal.signal(signal.SIGWINCH, self.on_resize)
        os.write(1, b"\x1b[?1049h\x1b[?2004h\x1b[?1000h\x1b[?1006h\x1b]0;" + self.name.encode() + b"\x07")
        tty.setraw(fd)
        self.bg = term_bg(fd)
        try:
            tick = 0
            while True:
                if self.cell is None and self.size()[2]:
                    self.dirty = True  # pixel size just arrived: images can show now
                if self.dirty or self.resized:
                    self.draw()
                rl = [fd] + ([self.sock] if self.sock else [])
                try:
                    ready, _, _ = select.select(rl, [], [], 0.05 if self.inbuf == b"\x1b" else 1.0)
                except InterruptedError:
                    continue
                if not ready and self.inbuf == b"\x1b":
                    self.inbuf = b""  # a lone Escape press
                    self.key("\x1b")
                if fd in ready:
                    data = os.read(fd, 65536)
                    if not data:
                        break
                    for kind, val in self.keys(data):
                        if kind == "paste":
                            self.on_paste(val)
                            self.dirty = True
                        else:
                            self.key(val)
                if self.sock and self.sock in ready:
                    self.pump_socket()
                if not self.sock and time.time() - self.last_connect > 3:
                    self.connect()
                    if self.sock:
                        self.load()
                tick += 1
                if tick % 30 == 0:
                    self.dirty = True  # clock-driven labels (working…, day names)
        except SystemExit:
            pass
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
            os.write(1, b"\x1b[?1006l\x1b[?1000l\x1b[?2004l\x1b[0m\x1b[?1049l")


# -------------------------------------------------------------- entrypoints

def show_qr(code):
    """Draw the pairing QR as large as the (half-height) console allows."""
    try:
        rows, cols, xp, yp = struct.unpack("HHHH", fcntl.ioctl(1, termios.TIOCGWINSZ, b"\0" * 8))
    except OSError:
        rows, cols, xp, yp = 24, 80, 0, 0
    head = ("\x1b[2J\x1b[H\x1b[1mLink WhatsApp to Muse chat\x1b[0m   "
            "phone: WhatsApp → Settings → Linked devices → Link a device\n")
    if xp and yp:
        px = min(int((rows - 2) * yp / rows), int(cols * xp / cols)) // 6 * 6
        png = subprocess.run(["qrencode", "-t", "PNG", "-m", "2", "-s", "8", "--foreground=0e0e0e",
                              "--background=f0eee9", "-o", "-", code],
                             capture_output=True).stdout
        six = subprocess.run(["magick", "png:-", "-filter", "point", "-resize", f"{px}x{px}", "sixel:-"],
                             input=png, capture_output=True).stdout
        out = head.encode() + six
    else:
        out = (head + subprocess.run(["qrencode", "-t", "UTF8", "-m", "1", code],
                                     capture_output=True, text=True).stdout).encode()
    os.write(1, out)


def link():
    """Pair this PC as a WhatsApp linked device, in this terminal."""
    proc = subprocess.Popen([WACLI, "auth", "--events", "--idle-exit", "45s", "--history-days", "30"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    for line in proc.stderr:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        name = ev.get("event")
        if name == "qr_code":
            show_qr(ev["data"]["code"])
        elif name == "connected":
            os.write(1, "\x1b[2J\x1b[H\x1b[1mLinked.\x1b[0m Syncing your chats…\n".encode())
    code = proc.wait()
    if code != 0 or not authenticated():
        print("\nNot linked. Run muse-chat again to retry.")
        return False
    subprocess.run(["systemctl", "--user", "enable", "--now", SERVICE], capture_output=True, timeout=30)
    return True


def chat_candidates(name):
    """Chats that could be the agent: Muse agents chat from @bot JIDs; a name
    match counts too. Name matches first, then most recent."""
    chats = wacli("chats", "list", "--limit", "300", read_only=True) or []
    if isinstance(chats, dict):
        chats = chats.get("chats") or []
    want = name.lower()
    found = [c for c in chats if c.get("jid", "").endswith("@bot") or want in (c.get("name") or "").lower()]
    found.sort(key=lambda c: str(c.get("last_message_ts", "")), reverse=True)
    found.sort(key=lambda c: want not in (c.get("name") or "").lower())
    return found


def pick_chat(name):
    """Wait for the agent's chat to sync, then let the owner choose it. JID or ""."""
    print(f"Looking for {name} in your WhatsApp chats.\n"
          f"New to it? On your phone, open the {name} chat and send it any message.\n")
    waiting = False
    while True:
        try:
            found = chat_candidates(name)
        except (RuntimeError, subprocess.TimeoutExpired):
            found = []
        if not found:
            if not waiting:
                print("Waiting for the chat to arrive… (Enter checks again, q quits)")
                waiting = True
            if select.select([sys.stdin], [], [], 5)[0] and sys.stdin.readline().strip().lower() == "q":
                return ""
            continue
        for i, c in enumerate(found[:9], 1):
            last = parse_ts(c.get("last_message_ts")) if c.get("last_message_ts") else 0
            when = ""
            if last > 0:  # wacli reports Go's zero time for chats without messages
                t = time.localtime(last)
                fmt = "%b %d, %H:%M" if t.tm_year == time.localtime().tm_year else "%b %d %Y"
                when = "  · last message " + time.strftime(fmt, t)
            print(f"  {i}. {clean(c.get('name') or c.get('jid'))}\x1b[2m{when}\x1b[0m")
        pick = input(f"\nWhich one is {name}? [1] (r refreshes, q quits) ").strip().lower()
        if pick == "q":
            return ""
        if pick in ("", *map(str, range(1, len(found[:9]) + 1))):
            return found[int(pick or 1) - 1]["jid"]
        print()


def onboard():
    """First run: walk a new owner from nothing to a working chat. True when set up."""
    cfg = load_config()
    save_config(cfg | {"onboarded": False})  # the daemon leaves picking the chat to us

    def page(n, title):
        os.write(1, b"\x1b[2J\x1b[H")
        print(f"\x1b[2mMuse chat setup · {n}/4\x1b[0m\n\n\x1b[1m{title}\x1b[0m\n")

    try:
        page(1, "Your agent")
        print("Muse chat puts your Muse agent's WhatsApp chat in this terminal and lets the\n"
              "agent use this PC (files, Google Drive, reminders, web search). Nothing runs\n"
              "on this PC until you approve it.\n")
        name = input(f"What is your agent called in WhatsApp? [{cfg.get('name', 'Muse')}] ").strip() \
            or cfg.get("name", "Muse")

        page(2, "This PC")
        needs = [(WACLI, "wacli", "links WhatsApp", "run install.sh from the muse-chat repo"),
                 ("qrencode", "qrencode", "draws the link code", "sudo pacman -S qrencode"),
                 ("magick", "ImageMagick", "sharp link code and pictures", "sudo pacman -S imagemagick"),
                 (NOTIFY, "Omarchy notifications", "approval popups", "approve in the chat with y/n instead"),
                 ("fprintd-verify", "fprintd", "Touch ID approvals", "sudo pacman -S fprintd"),
                 ("node", "Node.js", "diagrams in replies", "sudo pacman -S nodejs npm"),
                 ("rclone", "rclone", "Google Drive tools", "sudo pacman -S rclone")]
        for cmd, label, what, fix in needs:
            ok = shutil.which(cmd)
            print(f"  {'✓' if ok else '✗'} {label:<22} {what}" + ("" if ok else f"  · {fix}"))
        if not (shutil.which(WACLI) and shutil.which("qrencode")):
            print("\nwacli and qrencode are required. Install them, then run muse-chat again.")
            return False
        input("\nPress Enter to continue. ")

        page(3, "Link WhatsApp")
        if authenticated():
            print("✓ This PC is already a linked device.")
        else:
            print("This PC becomes a linked device, like WhatsApp Web.\n"
                  "On your phone: WhatsApp → Settings → Linked devices → Link a device,\n"
                  "then scan the code that appears here.\n")
            input("Press Enter to show the code. ")
            if not link():
                return False
        subprocess.run(["systemctl", "--user", "enable", "--now", SERVICE], capture_output=True, timeout=30)

        page(4, f"Find {name}")
        jid = pick_chat(name)
        if not jid:
            return False
        policy = default_approval_tier(cfg)
        touch = check_connector("touchid", cfg)[0] == "ok"
        if policy == "touch" and not touch:  # no enrolled finger: Touch ID could never approve
            policy = "ask"
        save_config(load_config() | {"name": name, "chat": jid, "default_policy": policy, "onboarded": True})
        if cfg.get("chat") and cfg["chat"] != jid:  # the running daemon still holds the old chat
            subprocess.run(["systemctl", "--user", "restart", SERVICE], capture_output=True, timeout=30)

        os.write(1, b"\x1b[2J\x1b[H")
        print("\x1b[1mAll set.\x1b[0m\n")
        print(f"  • {name} is linked to this chat.")
        print(f"  • Before anything runs on this PC you approve it: "
              f"{'popup, then Touch ID' if policy == 'touch' else 'popup or y/n in the chat'}.")
        if not touch:
            print("    Enroll a finger later (fprintd-enroll) to add Touch ID.")
        print(f"  • This PC's first message teaches {name} its tools.")
        print("\n  In the chat, / lists commands; ctrl+l opens the library.")
        print("  muse-chat doctor shows the link state; muse-chat onboard runs this again.\n")
        input("Press Enter to open the chat. ")
        return True
    except (KeyboardInterrupt, EOFError):
        print()
        return False


def doctor():
    cfg = load_config()
    active = subprocess.run(["systemctl", "--user", "is-active", SERVICE], capture_output=True, text=True).stdout.strip()
    print(f"wacli      {WACLI}")
    print(f"linked     {authenticated()}")
    print(f"chat       {cfg.get('chat') or '(not found yet)'}")
    print(f"service    {active}")
    print(f"socket     {os.path.exists(SOCK)}")
    print(f"avatar     {os.path.exists(AVATAR)}")
    print(f"tasks      {len(tasks())}")


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "chat"
    if cmd == "daemon":
        Daemon().main()
    elif cmd == "open":
        me = os.path.join(BIN, "muse-chat")
        if shutil.which("omarchy-launch-tui"):
            os.execvp("omarchy-launch-tui", ["omarchy-launch-tui", "--app-id=org.ouros.muse", "--title=Muse", me])
        os.execvp("foot", ["foot", "--app-id=org.ouros.muse", "--title=Muse", me])
    elif cmd == "teach":
        cfg = load_config()
        if not cfg.get("chat"):
            sys.exit("No Muse chat found yet.")
        print(wacli("send", "text", "--to", cfg["chat"], "--message", TEACH, timeout=90))
    elif cmd == "fire":
        fire(argv[2])
    elif cmd == "doctor":
        doctor()
    elif cmd == "touchid":
        touchid_view(argv[2], argv[3], argv[4])
    elif cmd == "setup":
        setup_cli(argv[2:])
    elif cmd in ("chat", "onboard"):
        cfg = load_config()
        if cmd == "chat" and not cfg.get("onboarded") and cfg.get("chat") and authenticated():
            save_config(cfg | {"onboarded": True})  # set up before the walkthrough existed
        elif cmd == "onboard" or not cfg.get("onboarded"):
            if not onboard():
                input("Setup stopped. Press Enter to close.")
                return
        elif not authenticated() and not link():
            input("Press Enter to close.")
            return
        TUI().run()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
