"""Stop hook that reminds an Orca bot to send its owner a result on Telegram.

Installed per bot (``orca-tg hook install``) into the bot home's ``.claude/settings.json``.
When the bot's turn ends, the hook reads the turn from the transcript and blocks the stop
once, with a reminder, when all of this holds:

- the bot has ``remind = true`` in the gateway config;
- the turn was started by Orca mail carrying a result (a worker's ``worker_done`` or a
  ``handoff``, which includes Telegram replies), or the bot closed an item or set one to
  Needs you during the turn;
- the turn was not started by the owner typing in the chat (they are at the computer);
- nothing was sent with ``orca-tg send`` during the turn.

The reminder fires at most once per turn (``stop_hook_active``), and the hook never fails
the turn: any error means "no reminder".
"""

from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

HOOK_COMMAND = "orca-tg hook stop"
MAIL_RE = re.compile(r"^──── From: .*?\((?P<type>[a-z_]+)\) ────\s*\nSubject: (?P<subject>[^\n]*)", re.M)
RESULT_MAIL_TYPES = {"worker_done", "handoff"}
ITEM_RE = re.compile(r"\bbot item (done\b|set\b.*--status[ =](done|needs-you)\b)")
SEND_RE = re.compile(r"\borca-tg\b.*\bsend\b|\borca_tg\b.*\bsend\b")


@dataclass
class Turn:
    prompts: list[str] = field(default_factory=list)  # user texts that started the turn
    commands: list[str] = field(default_factory=list)  # Bash commands the bot ran


def _texts(content) -> list[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return []


def _is_tool_result(content) -> bool:
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def _is_feedback(text: str) -> bool:
    return text.startswith(("Stop hook feedback", "<system-reminder>", "<local-command", "<command-"))


def last_turn(records: list[dict]) -> Turn:
    """The last turn: Bash commands since the owner/Orca text that started it, and that text."""
    turn = Turn()
    i = len(records) - 1
    while i >= 0:
        r = records[i]
        msg = r.get("message") or {}
        if r.get("type") == "assistant":
            for b in msg.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Bash":
                    turn.commands.append(str((b.get("input") or {}).get("command", "")))
        elif r.get("type") == "user" and not r.get("isMeta") and not _is_tool_result(msg.get("content")):
            texts = [t for t in _texts(msg.get("content")) if t and not _is_feedback(t)]
            if texts:
                # The prompt block: this record and the user texts right before it (Orca injects context
                # as separate records ahead of the message itself).
                while True:
                    turn.prompts[:0] = texts
                    i -= 1
                    if i < 0 or records[i].get("type") != "user":
                        return turn
                    prev = records[i].get("message") or {}
                    if _is_tool_result(prev.get("content")):
                        return turn
                    texts = [t for t in _texts(prev.get("content")) if t and not _is_feedback(t)]
        i -= 1
    return turn


def is_owner_text(text: str) -> bool:
    """Text the owner typed, as opposed to Orca mail or context Orca injects."""
    t = text.lstrip()
    return bool(t) and not t.startswith(("────", "[Orca", "[Your SOUL.md", "<"))


def reason_for(turn: Turn) -> str | None:
    """Why the owner should hear about this turn on Telegram, or None."""
    if any(SEND_RE.search(c) for c in turn.commands):
        return None
    if any(is_owner_text(p) for p in turn.prompts):
        return None
    for p in turn.prompts:
        for m in MAIL_RE.finditer(p):
            if m.group("type") in RESULT_MAIL_TYPES:
                return f'{m.group("type")} "{m.group("subject").strip()[:80]}"'
    for c in turn.commands:
        if ITEM_RE.search(c):
            return "an item was closed or set to Needs you"
    return None


def read_transcript(path: Path) -> list[dict]:
    out = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def bot_name_for(cwd: Path) -> str | None:
    for d in [cwd, *cwd.parents]:
        f = d / "bot.json"
        if f.is_file() and d.parent.name == "bots":
            try:
                return json.loads(f.read_text())["name"]
            except (ValueError, KeyError):
                return None
    return None


def reminder(owner: str, why: str) -> str:
    return (f"[telegram-gateway] This turn produced a result for {owner} ({why}) and nothing was sent "
            f"to Telegram. If {owner} should see it away from the computer, send a short summary, with any "
            f"image or video, with `orca-tg send` (skill telegram-gateway). If it doesn't need to reach "
            f"them, say so in one line and stop.")


def _log(cfg, bot: str, result: str) -> None:
    """One line per hook run in <data_dir>/hook.log, so `orca-tg hook status` can show it ran."""
    try:
        path = Path(cfg.data_dir).expanduser() / "hook.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{bot}\t{result}\n")
    except OSError:
        pass


def last_runs(cfg) -> dict[str, str]:
    path = Path(cfg.data_dir).expanduser() / "hook.log"
    runs: dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines()[-500:]:
            parts = line.split("\t")
            if len(parts) == 3:
                runs[parts[1]] = f"{parts[0]} {parts[2]}"
    return runs


def run_stop_hook(stdin_text: str, load_config) -> str:
    """Return the hook's stdout ("" = let the turn end)."""
    try:
        data = json.loads(stdin_text or "{}")
        if data.get("stop_hook_active"):
            return ""
        bot = bot_name_for(Path(data.get("cwd") or ".").resolve())
        if not bot:
            return ""
        cfg = load_config()
        entry = next((b for b in cfg.bots.values() if b.name == bot), None)
        if not entry or not entry.remind:
            return ""
        transcript = Path(data.get("transcript_path") or "")
        if not transcript.is_file():
            _log(cfg, bot, "no transcript")
            return ""
        why = reason_for(last_turn(read_transcript(transcript)))
        _log(cfg, bot, f"reminded: {why}" if why else "no reminder")
        if not why:
            return ""
        return json.dumps({"decision": "block", "reason": reminder(cfg.owner_name, why)})
    except Exception as exc:  # a reminder must never break the bot's turn
        print(f"orca-tg hook: {exc}", file=sys.stderr)
        return ""


# --- install into bot homes -------------------------------------------------------------------

def settings_path(home: Path) -> Path:
    return home / ".claude" / "settings.json"


def _is_ours(entry: dict) -> bool:
    return any(h.get("command", "").endswith(HOOK_COMMAND) for h in entry.get("hooks", []))


def set_hook(home: Path, enabled: bool, command: str) -> str:
    """Add or remove our Stop hook in a bot home's .claude/settings.json, keeping everything else."""
    path = settings_path(home)
    settings = json.loads(path.read_text()) if path.exists() else {}
    stops = settings.setdefault("hooks", {}).setdefault("Stop", [])
    present = any(_is_ours(e) for e in stops)
    if enabled == present:
        return "unchanged"
    if enabled:
        stops.append({"hooks": [{"type": "command", "command": command, "timeout": 20}]})
    else:
        stops[:] = [e for e in stops if not _is_ours(e)]
        if not stops:
            del settings["hooks"]["Stop"]
        if not settings["hooks"]:
            del settings["hooks"]
    if not settings and path.exists():
        path.unlink()
        return "removed"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings, indent=2) + "\n")
    tmp.replace(path)
    return "added" if enabled else "removed"


def bot_homes(bots_dir: Path) -> dict[str, Path]:
    homes = {}
    for f in sorted(bots_dir.glob("*/bot.json")):
        try:
            homes[json.loads(f.read_text())["name"]] = f.parent
        except (ValueError, KeyError, OSError):
            continue
    return homes
