"""Inbound: Telegram updates -> allowlist -> routing -> Orca bot chat.

Routing rules, in order:

1. Only private messages from an allowlisted user id are looked at; anything
   else is dropped without a reply.
2. A message starting with ``/`` is a command (see ``commands.py``).
3. A reply (Telegram reply-to) to a message the gateway sent goes to the Orca
   bot that sent it, in the Orca chat it was sent from when known.
4. Anything else: per-bot gateways follow ``non_reply`` (hint, deliver to the
   bot's Home Chat, or ignore); the unified gateway answers with a hint,
   because it cannot know which bot is meant.

Delivery goes through a persistent queue, so an Orca outage only delays it.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import commands
from .config import Config, Gateway
from .orca import OrcaAPI, OrcaError
from .store import Store
from .telegram import BotAPI, TelegramError

log = logging.getLogger(__name__)

DOWNLOAD_LIMIT = 20 * 1024 * 1024  # getFile only serves files up to 20 MB
MAX_ATTEMPTS = 5
MEDIA_KEYS = ("photo", "video", "voice", "audio", "document", "video_note", "animation")


@dataclass
class Attachment:
    kind: str
    path: Path | None
    size: int | None
    note: str = ""


@dataclass
class Outcome:
    action: str  # dropped | ignored | command | queued | hint | delivered
    bot: str | None = None
    detail: str = ""
    attachments: list[Attachment] = field(default_factory=list)


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80] or "file"


class Processor:
    def __init__(self, cfg: Config, store: Store, api: BotAPI, gw: Gateway, orca: OrcaAPI):
        self.cfg, self.store, self.api, self.gw, self.orca = cfg, store, api, gw, orca

    # -- Telegram helpers --------------------------------------------------------
    def say(self, chat_id: int, text: str, reply_to: int | None = None) -> None:
        params: dict = {"chat_id": chat_id, "text": text[:4096], "link_preview_options": {"is_disabled": True}}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        try:
            self.api.call("sendMessage", params)
        except TelegramError as exc:
            log.warning("[%s] could not answer: %s", self.gw.key, exc)

    def react(self, chat_id: int, message_id: int, emoji: str) -> None:
        try:
            self.api.call("setMessageReaction", {"chat_id": chat_id, "message_id": message_id,
                                                 "reaction": [{"type": "emoji", "emoji": emoji}]})
        except TelegramError:
            pass

    def download(self, msg: dict) -> list[Attachment]:
        out: list[Attachment] = []
        for key in MEDIA_KEYS:
            if key not in msg:
                continue
            obj = msg[key][-1] if key == "photo" else msg[key]  # photo: largest size is last
            size = obj.get("file_size")
            if size and size > DOWNLOAD_LIMIT:
                out.append(Attachment(key, None, size, "too large for the Bot API to download (20 MB limit)"))
                continue
            try:
                info = self.api.call("getFile", {"file_id": obj["file_id"]})
                remote = info.get("file_path", "")
                ext = Path(obj.get("file_name") or remote).suffix or {"photo": ".jpg", "voice": ".ogg"}.get(key, "")
                stem = _safe(Path(obj["file_name"]).stem) if obj.get("file_name") else key
                stamp = time.strftime("%Y%m%d-%H%M%S")
                dest = self.cfg.inbox_dir / self.gw.key / f"{stamp}-{msg['message_id']}-{stem}{ext}"
                self.api.download(remote, dest)
                out.append(Attachment(key, dest, size or dest.stat().st_size))
            except TelegramError as exc:
                out.append(Attachment(key, None, size, f"download failed: {exc}"))
        if "sticker" in msg:
            out.append(Attachment("sticker", None, None, f"sticker {msg['sticker'].get('emoji', '')}".strip()))
        if "location" in msg:
            loc = msg["location"]
            out.append(Attachment("location", None, None, f"location {loc['latitude']},{loc['longitude']}"))
        if "contact" in msg:
            c = msg["contact"]
            out.append(Attachment("contact", None, None,
                                  f"contact {c.get('first_name', '')} {c.get('phone_number', '')}".strip()))
        return out

    # -- message composition -----------------------------------------------------
    def compose(self, bot: str, messages: list[dict], attachments: list[Attachment], *, original: str | None,
                is_reply: bool) -> tuple[str, str]:
        owner = self.cfg.owner_name
        first = messages[0]
        text = "\n".join(m.get("text") or m.get("caption") or "" for m in messages).strip()
        via = "the unified Telegram chat" if self.gw.unified else "Telegram"
        if is_reply:
            subject = f"Telegram reply from {owner}"
            lines = [f"{owner} replied on {via} to your message:"]
            lines += [f"> {line}" for line in (original or "(message text not stored)").splitlines()[:8]]
            lines.append("")
            lines.append("Their reply:")
        else:
            subject = f"Telegram message from {owner}"
            lines = [f"{owner} wrote to you on {via}:"]
        lines.append(text or "(no text)")
        if attachments:
            lines += ["", "Attachments:"]
            for a in attachments:
                if a.path:
                    lines.append(f"- {a.kind}: {a.path} ({(a.size or 0) / 1024:.0f} KB)")
                else:
                    lines.append(f"- {a.kind}: {a.note}")
        quoted = bot if " " not in bot else f'"{bot}"'
        lines += ["", f"To answer on Telegram: orca-tg send --bot {quoted} --reply-to {self.gw.key}/"
                      f"{first['message_id']} \"...\" (add --file <path> for images, videos or documents)."]
        return subject, "\n".join(lines)

    # -- entry points --------------------------------------------------------------
    def handle_batch(self, updates: list[dict]) -> list[Outcome]:
        """Handle a getUpdates batch. Album parts (same media_group_id) become one delivery."""
        outcomes: list[Outcome] = []
        groups: list[tuple[int, list[dict]]] = []
        index: dict[str, int] = {}
        for upd in updates:
            msg = upd.get("message")
            gid = msg.get("media_group_id") if msg else None
            if gid and gid in index:
                groups[index[gid]][1].append(msg)
                continue
            if gid:
                index[gid] = len(groups)
            groups.append((upd["update_id"], [msg] if msg else []))
        for update_id, msgs in groups:
            try:
                out = self.handle(update_id, msgs)
                outcomes.append(out)
                if out.action != "dropped":  # dropped ones are logged in handle()
                    log.info("[%s] update %s: %s%s%s", self.gw.key, update_id, out.action,
                             f" → {out.bot}" if out.bot else "", f" ({out.detail})" if out.detail else "")
            except Exception:  # one bad update must not kill the gateway
                log.exception("[%s] failed to handle update %s", self.gw.key, update_id)
                outcomes.append(Outcome("ignored", detail="error"))
        return outcomes

    def handle(self, update_id: int, msgs: list[dict]) -> Outcome:
        if not msgs:
            return Outcome("ignored", detail="not a new message")
        msg = msgs[0]
        sender = (msg.get("from") or {}).get("id")
        chat = msg.get("chat") or {}
        if sender not in self.cfg.allowed_user_ids:
            log.info("[%s] dropped message from a user id not in the allowlist", self.gw.key)
            return Outcome("dropped", detail="not allowed")
        if chat.get("type") != "private":
            return Outcome("dropped", detail="not a private chat")
        chat_id = chat["id"]
        text = msg.get("text") or msg.get("caption") or ""

        ctx = commands.CommandContext(self.cfg, self.gw, self.orca)
        reply = commands.dispatch(ctx, text) if text.startswith("/") else None
        if reply is not None:
            if reply.text:
                self.say(chat_id, reply.text, reply_to=msg["message_id"])
            if not reply.deliver_to:
                return Outcome("command", detail=commands.parse(text)[0] if commands.parse(text) else "")
            edited = [dict(m) for m in msgs]
            key = "text" if "text" in edited[0] else "caption"
            edited[0][key] = reply.deliver_text
            return self.queue(update_id, reply.deliver_to, None, edited, original=None, is_reply=False)

        target = msg.get("reply_to_message")
        if target:
            ref = self.store.lookup(self.gw.key, chat_id, target["message_id"])
            if ref:  # a message a bot sent, or an earlier message of the owner routed to a bot
                return self.queue(update_id, ref.bot, ref.orca_chat, msgs, original=ref.excerpt, is_reply=True)
            if not self.gw.unified:
                original = target.get("text") or target.get("caption")
                return self.queue(update_id, self.gw.bots[0], None, msgs, original=original, is_reply=True)
            self.say(chat_id, "I don't know which bot sent that message. Reply to a message with a bot label, "
                              "or use /to <bot> <text>.", reply_to=msg["message_id"])
            return Outcome("hint", detail="unknown reply target")

        if not self.gw.unified and self.cfg.non_reply == "home":
            return self.queue(update_id, self.gw.bots[0], None, msgs, original=None, is_reply=False)
        if self.cfg.non_reply == "ignore":
            return Outcome("ignored", detail="not a reply")
        if self.gw.unified:
            shortcuts = " ".join(f"/{self.cfg.bots[b].slug}" for b in self.gw.bots)
            hint = f"Reply to a bot's message to answer it, or start one with /to <bot> <text> ({shortcuts})."
        else:
            hint = f"Reply to one of my messages so it reaches {self.gw.bots[0]}. /help for more."
        self.say(chat_id, hint, reply_to=msg["message_id"])
        return Outcome("hint", detail="not a reply")

    def queue(self, update_id: int, bot: str, orca_chat: str | None, msgs: list[dict], *, original: str | None,
              is_reply: bool) -> Outcome:
        attachments = [a for m in msgs for a in self.download(m)]
        subject, body = self.compose(bot, msgs, attachments, original=original, is_reply=is_reply)
        first = msgs[0]
        chat_id = first["chat"]["id"]
        for m in msgs:
            self.store.record(self.gw.key, chat_id, m["message_id"], bot, direction="in", kind="text",
                              excerpt=m.get("text") or m.get("caption") or "", orca_chat=orca_chat)
        self.store.enqueue(self.gw.key, update_id, bot, orca_chat, chat_id, first["message_id"], subject, body)
        delivered = self.flush()
        return Outcome("delivered" if delivered else "queued", bot=bot, attachments=attachments)

    def flush(self) -> int:
        """Try to deliver everything pending for this gateway. Returns how many went through."""
        done = 0
        for item in self.store.pending(self.gw.key):
            try:
                where = self.orca.deliver(item.bot, item.subject, item.body, chat=item.orca_chat)
            except OrcaError as exc:
                failed = item.attempts + 1 >= MAX_ATTEMPTS
                self.store.mark(item.id, "failed" if failed else "pending", str(exc))
                log.warning("[%s] delivery to %s failed (attempt %d): %s", self.gw.key, item.bot,
                            item.attempts + 1, exc)
                if failed:
                    self.say(item.chat_id, f"⚠️ Could not deliver this to {item.bot}: {exc}", item.message_id)
                continue
            self.store.mark(item.id, "delivered")
            log.info("[%s] delivered message %s to %s (%s)", self.gw.key, item.message_id, item.bot, where)
            self.react(item.chat_id, item.message_id, "👍")
            done += 1
        return done
