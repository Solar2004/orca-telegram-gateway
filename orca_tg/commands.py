"""Telegram slash commands.

Each command is a small function registered with ``@command``. To add one,
write a handler ``def handler(ctx: CommandContext, args: str) -> Reply`` and
decorate it; it is listed in /help and in Telegram's command menu
(``setMyCommands``) automatically. ``modes`` says on which gateways it is
offered: ``"unified"``, ``"per-bot"`` or both.

Besides the static commands, every Orca bot served by a unified gateway gets
a dynamic shortcut ``/<slug> <text>`` (e.g. ``/main_delivery check the PR``),
equivalent to ``/to <bot> <text>``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .config import Config, ConfigError, Gateway, OrcaBot
from .orca import OrcaAPI, OrcaError

STATUS_LABELS = {"needs_you": "Needs you", "in_progress": "In progress", "waiting": "Waiting", "planned": "Planned"}
STATUS_ORDER = ["needs_you", "in_progress", "waiting", "planned"]


@dataclass
class Reply:
    """What a command does: answer in Telegram and/or start a conversation with an Orca bot."""
    text: str = ""
    deliver_to: str | None = None  # Orca bot name to deliver ``deliver_text`` to
    deliver_text: str = ""


@dataclass
class CommandContext:
    cfg: Config
    gateway: Gateway
    orca: OrcaAPI


@dataclass
class Command:
    name: str
    description: str
    handler: Callable[[CommandContext, str], Reply]
    modes: tuple[str, ...] = ("unified", "per-bot")
    usage: str = ""


REGISTRY: dict[str, Command] = {}


def command(name: str, description: str, *, modes=("unified", "per-bot"), usage: str = ""):
    def wrap(fn):
        REGISTRY[name] = Command(name, description, fn, tuple(modes), usage or f"/{name}")
        return fn
    return wrap


def mode_of(gw: Gateway) -> str:
    return "unified" if gw.unified else "per-bot"


def available(gw: Gateway) -> list[Command]:
    return [c for c in REGISTRY.values() if mode_of(gw) in c.modes]


def bot_shortcuts(cfg: Config, gw: Gateway) -> dict[str, OrcaBot]:
    if not gw.unified:
        return {}
    return {cfg.bots[name].slug: cfg.bots[name] for name in gw.bots if cfg.bots[name].slug not in REGISTRY}


def menu(cfg: Config, gw: Gateway) -> list[dict]:
    """Payload for setMyCommands."""
    items = [{"command": c.name, "description": c.description[:256]} for c in available(gw)]
    for slug, bot in bot_shortcuts(cfg, gw).items():
        items.append({"command": slug, "description": f"Message {bot.name}"[:256]})
    return items[:100]


def parse(text: str) -> tuple[str, str] | None:
    """'/to@MyBot sleepe hi' -> ('to', 'sleepe hi'). Returns None if not a command."""
    if not text.startswith("/"):
        return None
    head, _, rest = text[1:].partition(" ")
    if "\n" in head:
        head, _, extra = head.partition("\n")
        rest = extra + (" " + rest if rest else "")
    name = head.split("@", 1)[0].lower()
    return (name, rest.strip()) if name else None


def dispatch(ctx: CommandContext, text: str) -> Reply | None:
    """Run the command in ``text``; None if ``text`` is not a command."""
    parsed = parse(text)
    if not parsed:
        return None
    name, args = parsed
    cmd = REGISTRY.get(name)
    if cmd and mode_of(ctx.gateway) in cmd.modes:
        return cmd.handler(ctx, args)
    shortcut = bot_shortcuts(ctx.cfg, ctx.gateway).get(name)
    if shortcut:
        return _to(ctx, shortcut, args)
    return Reply(text=f"Unknown command /{name}. Send /help for the list.")


def served(ctx: CommandContext) -> list[OrcaBot]:
    return [ctx.cfg.bots[n] for n in ctx.gateway.bots]


def resolve_served(ctx: CommandContext, name: str) -> OrcaBot:
    bot = ctx.cfg.bot(name)
    if bot.name not in ctx.gateway.bots:
        raise ConfigError(f"{bot.name} is not on this gateway")
    return bot


def _to(ctx: CommandContext, bot: OrcaBot, text: str) -> Reply:
    if not text:
        return Reply(text=f"Usage: /{bot.slug} <message>")
    return Reply(text="", deliver_to=bot.name, deliver_text=text)


# -- commands ---------------------------------------------------------------

@command("help", "How this gateway works")
def cmd_help(ctx: CommandContext, args: str) -> Reply:
    lines = []
    if ctx.gateway.unified:
        lines.append("One chat for all your Orca bots. Reply to a bot's message to answer that bot.")
    else:
        lines.append(f"Gateway for {ctx.gateway.bots[0]}. Reply to one of its messages to answer it.")
    lines.append("")
    for c in available(ctx.gateway):
        lines.append(f"{c.usage} – {c.description}")
    shortcuts = bot_shortcuts(ctx.cfg, ctx.gateway)
    if shortcuts:
        lines.append("")
        lines.append("Shortcuts: " + ", ".join(f"/{s}" for s in shortcuts) + " <text>")
    return Reply(text="\n".join(lines))


@command("bots", "List the Orca bots here and their status")
def cmd_bots(ctx: CommandContext, args: str) -> Reply:
    try:
        infos = {b.name: b for b in ctx.orca.list_bots()}
    except OrcaError as exc:
        return Reply(text=f"Could not reach Orca: {exc}")
    lines = []
    for bot in served(ctx):
        info = infos.get(bot.name)
        state = "not found in Orca" if not info else "paused" if info.paused else "active"
        counts = ""
        if info:
            try:
                items = ctx.orca.items(bot.name)
                needs = sum(1 for i in items if i.status == "needs_you")
                counts = f" · {len(items)} open" + (f", {needs} need you" if needs else "")
            except OrcaError:
                pass
        short = f" /{bot.slug}" if ctx.gateway.unified else ""
        lines.append(f"{bot.label + ' ' if bot.label else ''}{bot.name}{short} – {state}{counts}")
    return Reply(text="\n".join(lines) or "No bots configured.")


@command("to", "Send a message to an Orca bot", modes=("unified",), usage="/to <bot> <text>")
def cmd_to(ctx: CommandContext, args: str) -> Reply:
    # Bot names can contain spaces ("Main delivery"): try the longest prefix that names a bot.
    words = args.split()
    for n in range(len(words), 0, -1):
        candidate = " ".join(words[:n])
        try:
            bot = resolve_served(ctx, candidate)
        except ConfigError:
            continue
        return _to(ctx, bot, args.split(None, n)[n] if len(args.split(None, n)) > n else "")
    names = ", ".join(b.slug for b in served(ctx))
    return Reply(text=f"Usage: /to <bot> <text>. Bots: {names}")


@command("status", "Open items of a bot (Needs you first)", usage="/status [bot]")
def cmd_status(ctx: CommandContext, args: str) -> Reply:
    if args:
        try:
            bots = [resolve_served(ctx, args)]
        except ConfigError as exc:
            return Reply(text=str(exc))
    else:
        bots = served(ctx)
    blocks = []
    for bot in bots:
        try:
            items = ctx.orca.items(bot.name)
        except OrcaError as exc:
            blocks.append(f"{bot.name}: could not read items ({exc})")
            continue
        if not items:
            blocks.append(f"{bot.name}: nothing open")
            continue
        items.sort(key=lambda i: STATUS_ORDER.index(i.status) if i.status in STATUS_ORDER else 99)
        lines = [f"{bot.label + ' ' if bot.label else ''}{bot.name}:"]
        for it in items[:15]:
            lines.append(f"• #{it.number} {STATUS_LABELS.get(it.status, it.status)}: {it.title}")
            if it.status == "needs_you" and it.question:
                lines.append(f"   ↳ {it.question[:200]}")
        if len(items) > 15:
            lines.append(f"… and {len(items) - 15} more")
        blocks.append("\n".join(lines))
    return Reply(text="\n\n".join(blocks))


__all__ = ["REGISTRY", "Command", "CommandContext", "Reply", "command", "dispatch", "menu", "parse"]
