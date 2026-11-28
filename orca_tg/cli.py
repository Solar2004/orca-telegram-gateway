"""``orca-tg`` command line."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from . import __version__, commands, remind
from .config import Config, ConfigError, load_config
from .daemon import run_daemon
from .media import METHODS, MediaError
from .orca import OrcaCLI, OrcaError
from .send import parse_reply_ref, resolve_gateway, send
from .store import Store
from .telegram import TelegramError, make_api


class RedactFilter(logging.Filter):
    """Belt and braces: scrub every configured token from log output."""

    def __init__(self, secrets: list[str]):
        super().__init__()
        self.secrets = [s for s in secrets if s]

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if any(s in msg for s in self.secrets):
            for s in self.secrets:
                msg = msg.replace(s, "<token>")
            record.msg, record.args = msg, None
        return True


def setup_logging(cfg: Config | None, verbose: bool) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    if cfg:
        handler.addFilter(RedactFilter(cfg.tokens()))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.DEBUG if verbose else logging.INFO)


def detect_bot() -> str | None:
    """The Orca bot running this command: $ORCA_TG_BOT, else the bot.json of the bot home we are in."""
    if os.environ.get("ORCA_TG_BOT"):
        return os.environ["ORCA_TG_BOT"]
    for d in [Path.cwd(), *Path.cwd().parents]:
        f = d / "bot.json"
        if f.is_file() and d.parent.name == "bots":
            try:
                return json.loads(f.read_text())["name"]
            except (ValueError, KeyError):
                return None
    return None


def cmd_send(cfg: Config, args) -> int:
    bot = args.bot or detect_bot()
    if not bot:
        raise ConfigError("which bot? pass --bot \"<Orca bot name>\" (or run from the bot's home)")
    text = " ".join(args.text)
    if text == "-":
        text = sys.stdin.read()
    reply_gw, reply_id = parse_reply_ref(args.reply_to)
    gw = resolve_gateway(cfg, bot, args.via, reply_gw)
    # Inside an Orca agent session this is the chat the bot is talking in, so replies come back there.
    orca_chat = args.orca_chat or os.environ.get("ORCA_AGENT_SESSION_ID") or None
    store = Store(cfg.db_path)
    try:
        sent = send(cfg, store, make_api(gw.token, gw.key), gw, bot, text, [Path(f) for f in args.file],
                    kind=args.kind, reply_to=reply_id, silent=args.silent, orca_chat=orca_chat)
    finally:
        store.close()
    if args.json:
        print(json.dumps([{"ref": s.ref, "message_id": s.message_id, "kind": s.kind} for s in sent]))
    else:
        for s in sent:
            print(f"sent {s.kind} {s.ref}")
    return 0


def cmd_check(cfg: Config, args) -> int:
    ok = True
    print(f"config: {cfg.path} (mode {cfg.mode}, {len(cfg.gateways)} gateway(s))")
    orca = OrcaCLI(cfg.orca_bin)
    try:
        known = {b.name for b in orca.list_bots()}
        print(f"orca: reachable ({cfg.orca_bin})")
        for name in cfg.bots:
            if name not in known:
                ok = False
                print(f"  ✗ bot {name!r} not found in `orca bot list`")
    except OrcaError as exc:
        ok = False
        print(f"orca: ✗ {exc}")
    for gw in cfg.gateways.values():
        api = make_api(gw.token, gw.key)
        try:
            me = api.call("getMe")
            line = f"{gw.key}: @{me.get('username')} – {gw.describe()}"
            try:
                api.call("getChat", {"chat_id": gw.chat_id})
                line += " – chat with owner OK"
            except TelegramError:
                ok = False
                line += " – ✗ owner has not pressed Start in this bot yet"
            print(line)
        except TelegramError as exc:
            ok = False
            print(f"{gw.key}: ✗ {exc}")
    store = Store(cfg.db_path)
    print(f"store: {cfg.db_path} {store.stats()}")
    store.close()
    return 0 if ok else 1


def cmd_map(cfg: Config, args) -> int:
    store = Store(cfg.db_path)
    for r in store.recent(args.limit):
        print(f"{r.gateway}/{r.message_id}\t{r.direction}\t{r.bot}\t{r.kind}\t{r.orca_chat or '-'}\t"
              f"{r.excerpt[:60]!r}")
    store.close()
    return 0


def cmd_commands(cfg: Config, args) -> int:
    for gw in cfg.gateways.values():
        menu = commands.menu(cfg, gw)
        if not args.print_only:
            make_api(gw.token, gw.key).call("setMyCommands", {"commands": menu})
        print(f"{gw.key}: " + " ".join("/" + c["command"] for c in menu))
    return 0


def cmd_whoami(cfg: Config, args) -> int:
    """Show who has written to each gateway (to find your user id). Does not consume updates."""
    for gw in cfg.gateways.values():
        try:
            updates = make_api(gw.token, gw.key).call("getUpdates", {"timeout": 0})
        except TelegramError as exc:
            print(f"{gw.key}: ✗ {exc} (stop the daemon first if it is running)")
            continue
        seen = {}
        for u in updates:
            f = (u.get("message") or {}).get("from") or {}
            if f.get("id"):
                seen[f["id"]] = f"@{f.get('username', '-')} {f.get('first_name', '')}".strip()
        allowed = lambda uid: " (allowed)" if uid in cfg.allowed_user_ids else ""
        print(f"{gw.key}: " + (", ".join(f"{uid} {who}{allowed(uid)}" for uid, who in seen.items())
                                or "no messages yet – press Start in the bot and send it anything"))
    return 0


def cmd_hook(cfg: Config, args) -> int:
    """Sync the reminder Stop hook into bot homes: added where `remind = true`, removed elsewhere."""
    homes = remind.bot_homes(args.bots_dir.expanduser())
    command = f"{args.bin} hook stop"
    runs = remind.last_runs(cfg)
    for name, bot in cfg.bots.items():
        home = homes.get(name)
        if not home:
            print(f"{name}: ✗ no bot home with this name in {args.bots_dir}")
            continue
        want = bot.remind and args.action == "install"
        if args.action == "status":
            on = remind.settings_path(home).exists() and remind.HOOK_COMMAND in remind.settings_path(home).read_text()
            last = runs.get(name, "never ran")
            print(f"{name}: remind={'on' if bot.remind else 'off'} hook={'installed' if on else 'absent'} "
                  f"last: {last} ({home})")
            continue
        print(f"{name}: {remind.set_hook(home, want, command)} ({remind.settings_path(home)})")
    return 0



def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="orca-tg", description="Telegram gateways for Orca bots")
    p.add_argument("--config", type=Path, help="config file (default ~/.config/orca-telegram-gateway/config.toml)")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("send", help="send text and/or files to the owner on Telegram")
    s.add_argument("text", nargs="*", help="message text ('-' reads stdin)")
    s.add_argument("--bot", help="Orca bot name (default: $ORCA_TG_BOT or the bot home you are in)")
    s.add_argument("--file", action="append", default=[], help="file to send (repeatable)")
    s.add_argument("--as", dest="kind", choices=list(METHODS), help="force how files are sent")
    s.add_argument("--reply-to", help="thread under a message: <gateway>/<message_id> or <message_id>")
    s.add_argument("--via", choices=["bot", "unified"], help="in 'both' mode: which gateway to use")
    s.add_argument("--silent", action="store_true", help="no notification sound")
    s.add_argument("--orca-chat", help="Orca chat id replies should land in (default: this session)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_send)

    d = sub.add_parser("daemon", help="run the gateway (long polling)")
    d.add_argument("--dry-run", action="store_true", help="log Orca deliveries instead of sending them")
    d.set_defaults(func=None)

    c = sub.add_parser("check", help="check config, tokens, chats and Orca")
    c.set_defaults(func=cmd_check)

    m = sub.add_parser("map", help="show recent entries of the message map")
    m.add_argument("--limit", type=int, default=20)
    m.set_defaults(func=cmd_map)

    w = sub.add_parser("whoami", help="list the Telegram user ids that have written to the gateways")
    w.set_defaults(func=cmd_whoami)

    k = sub.add_parser("commands", help="register the command menu in Telegram (setMyCommands)")
    k.add_argument("--print-only", action="store_true")
    k.set_defaults(func=cmd_commands)

    h = sub.add_parser("hook", help="reminder Stop hook for bots with remind = true")
    h.add_argument("action", choices=["install", "uninstall", "status", "stop"],
                   help="install/uninstall: sync into bot homes; status; stop: run the hook (reads stdin)")
    h.add_argument("--bots-dir", type=Path, default=Path("~/.orca/bots"))
    h.add_argument("--bin", default=str(Path("~/.local/bin/orca-tg").expanduser()),
                   help="orca-tg path written into the hook command")
    h.set_defaults(func=cmd_hook)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "hook" and args.action == "stop":
        out = remind.run_stop_hook(sys.stdin.read(), lambda: load_config(args.config, require_tokens=False))
        if out:
            print(out)
        return 0
    cfg = None
    try:
        cfg = load_config(args.config, require_tokens=args.cmd != "hook")
        setup_logging(cfg, args.verbose)
        if args.cmd == "daemon":
            return run_daemon(cfg, OrcaCLI(cfg.orca_bin, dry_run=args.dry_run))
        return args.func(cfg, args)
    except (ConfigError, MediaError, TelegramError, OrcaError) as exc:
        msg = str(exc)
        for t in cfg.tokens() if cfg else []:
            msg = msg.replace(t, "<token>")
        print(f"orca-tg: {msg}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
