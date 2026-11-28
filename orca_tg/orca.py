"""Thin wrapper around the ``orca`` CLI.

Inbound Telegram messages reach an Orca bot through
``orca orchestration send --to "bot:<name>" --type handoff``: it wakes the bot
in its Home Chat (or in a given chat with ``--chat <id>``), needs no public
endpoint and no webhook URL, and works from a plain systemd user service.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)


class OrcaError(Exception):
    pass


@dataclass
class BotInfo:
    name: str
    paused: bool
    specialty: str = ""


@dataclass
class Item:
    number: int
    title: str
    status: str
    question: str = ""


class OrcaAPI(Protocol):
    def deliver(self, bot: str, subject: str, body: str, chat: str | None = None) -> str: ...

    def list_bots(self) -> list[BotInfo]: ...

    def items(self, bot: str) -> list[Item]: ...


# Sender handle for mail from the gateway. Orca asks a sender outside an Orca terminal (the
# systemd service) to name itself with --from; inside one, it uses that terminal.
SENDER = "telegram-gateway"


class OrcaCLI:
    def __init__(self, binary: str, *, dry_run: bool = False, timeout: int = 90):
        self.binary = binary
        self.dry_run = dry_run
        self.timeout = timeout

    def _sender(self) -> list[str]:
        return [] if os.environ.get("ORCA_TERMINAL_HANDLE") else ["--from", SENDER]

    def _run(self, args: list[str]) -> str:
        try:
            proc = subprocess.run([self.binary, *args], capture_output=True, text=True, timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OrcaError(f"orca {args[0]} failed: {exc}") from None
        if proc.returncode != 0:
            msg = (proc.stderr or proc.stdout).strip().splitlines()
            raise OrcaError(f"orca {' '.join(args[:2])} exited {proc.returncode}: {msg[-1] if msg else ''}")
        return proc.stdout

    def _json(self, args: list[str]) -> dict:
        out = self._run([*args, "--json"])
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            raise OrcaError(f"orca {' '.join(args[:2])}: unexpected output") from None
        if not data.get("ok", True):
            raise OrcaError(f"orca {' '.join(args[:2])}: {data.get('error')}")
        return data.get("result", data)

    def deliver(self, bot: str, subject: str, body: str, chat: str | None = None) -> str:
        with tempfile.NamedTemporaryFile("w", suffix=".md", prefix="orca-tg-", delete=False) as fh:
            fh.write(body)
            body_path = fh.name
        try:
            base = ["orchestration", "send", "--to", f"bot:{bot}", "--type", "handoff", "--subject", subject,
                    "--body-file", body_path, *self._sender()]
            if self.dry_run:
                log.info("[dry-run] would run: orca %s%s", " ".join(base), f" --chat {chat}" if chat else "")
                return "dry-run"
            if chat and not self._is_open_chat(bot, chat):
                log.info("chat %s is not an open chat of %s; delivering to its Home Chat", chat, bot)
                chat = None
            if chat:
                try:
                    self._run([*base, "--chat", chat])
                    return f"chat:{chat}"
                except OrcaError as exc:
                    # The chat may be gone, or the id was not a chat of this bot: fall back to Home Chat.
                    log.warning("delivery to %s chat %s failed (%s); falling back to Home Chat", bot, chat, exc)
            self._run(base)
            return "home"
        finally:
            Path(body_path).unlink(missing_ok=True)

    def _is_open_chat(self, bot: str, chat: str) -> bool:
        """The sender's session id is recorded as its chat; only trust it if it is an open chat of that bot
        (a message sent from a worker terminal or by hand has a session id that is not a bot chat)."""
        try:
            chats = self._json(["bot", "chats", "--bot", bot]).get("chats", [])
        except OrcaError:
            return True  # can't tell: try it, deliver() falls back to Home Chat on failure
        return any(c.get("id") == chat and not c.get("closed") for c in chats)

    def list_bots(self) -> list[BotInfo]:
        result = self._json(["bot", "list"])
        return [BotInfo(b["name"], bool(b.get("paused")), b.get("specialty", "")) for b in result.get("bots", [])]

    def items(self, bot: str) -> list[Item]:
        result = self._json(["bot", "item", "list", "--bot", bot])
        out = []
        for it in result.get("items", []):
            q = it.get("question") or {}
            out.append(Item(it.get("number", 0), it.get("title", ""), it.get("status", ""), q.get("gist") or ""))
        return out
