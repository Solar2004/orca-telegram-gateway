"""Configuration loading.

The config file is TOML (parsed with the stdlib ``tomllib``). Tokens never live
in it: each gateway names an environment variable, which is looked up first in
the process environment and then in a ``secrets.env`` file (``KEY=value``
lines, chmod 600, kept outside any repository).

Vocabulary:

* **Orca bot** – a bot in Orca (``orca bot list``), e.g. "Main delivery".
* **Gateway** – one Telegram bot (one BotFather token). In ``per-bot`` mode
  every Orca bot has its own gateway; in ``unified`` mode a single gateway
  serves all of them; ``both`` runs both kinds side by side.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "orca-telegram-gateway"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "orca-telegram-gateway"
DEFAULT_CONFIG = CONFIG_DIR / "config.toml"
DEFAULT_SECRETS = CONFIG_DIR / "secrets.env"

MODES = ("per-bot", "unified", "both")
NON_REPLY_MODES = ("hint", "home", "ignore")
UNIFIED_KEY = "unified"


class ConfigError(Exception):
    pass


def slugify(name: str) -> str:
    """Orca bot name -> Telegram-command-safe slug ("Main delivery" -> "main_delivery")."""
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return (slug or "bot")[:32]


@dataclass
class OrcaBot:
    name: str
    slug: str
    label: str = ""  # optional emoji shown in unified mode
    token_env: str = ""  # per-bot gateway token: environment/secrets.env variable ...
    token_file: str = ""  # ... or a chmod-600 file holding only the token
    remind: bool = False  # Stop hook nudges the bot to send results it did not send (`orca-tg hook`)


@dataclass
class Gateway:
    key: str  # "unified" or the bot slug; also the key in the message map
    token_env: str
    chat_id: int  # Telegram chat the gateway posts to (the owner's private chat)
    bots: list[str]  # Orca bot names it serves
    unified: bool
    token: str = field(default="", repr=False)

    def describe(self) -> str:
        return f"unified gateway ({', '.join(self.bots)})" if self.unified else f"gateway for {self.bots[0]}"


@dataclass
class Config:
    allowed_user_ids: set[int]
    bots: dict[str, OrcaBot]
    gateways: dict[str, Gateway]
    mode: str = "per-bot"
    owner_name: str = "Your owner"
    send_via: str = "bot"  # in "both" mode: which gateway `send` uses by default
    non_reply: str = "hint"
    data_dir: Path = DATA_DIR
    orca_bin: str = ""
    max_upload_mb: int = 50
    poll_timeout: int = 50
    path: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "gateway.sqlite3"

    @property
    def inbox_dir(self) -> Path:
        return self.data_dir / "inbox"

    def bot(self, name: str) -> OrcaBot:
        """Resolve an Orca bot by exact name, case-insensitive name, slug or unique prefix."""
        if name in self.bots:
            return self.bots[name]
        needle = name.strip().lower()
        for bot in self.bots.values():
            if needle in (bot.name.lower(), bot.slug):
                return bot
        matches = [b for b in self.bots.values() if b.name.lower().startswith(needle) or b.slug.startswith(needle)]
        if len(matches) == 1:
            return matches[0]
        raise ConfigError(f"bot {name!r} is not configured (known: {', '.join(self.bots)})")

    def gateway_for(self, bot_name: str, via: str | None = None) -> Gateway:
        """Gateway that outbound messages of ``bot_name`` go through."""
        bot = self.bot(bot_name)
        via = via or ("unified" if self.mode == "unified" else "bot" if self.mode == "per-bot" else self.send_via)
        if via == "unified":
            gw = self.gateways.get(UNIFIED_KEY)
            if gw and bot.name in gw.bots:
                return gw
            raise ConfigError(f"{bot.name!r} is not served by a unified gateway")
        gw = self.gateways.get(bot.slug)
        if gw:
            return gw
        raise ConfigError(f"{bot.name!r} has no per-bot gateway (token_env missing or mode is unified)")

    def tokens(self) -> list[str]:
        return [g.token for g in self.gateways.values() if g.token]


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def secrets_file_is_private(path: Path) -> bool:
    return not (path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO))


def find_orca_bin(configured: str = "") -> str:
    if configured:
        return os.path.expanduser(configured)
    found = shutil.which("orca")
    if found:
        return found
    shim = Path.home() / ".config/orca/linux-orca-cli-shim/orca"
    return str(shim) if shim.exists() else "orca"


def load_config(path: Path | None = None, *, require_tokens: bool = True) -> Config:
    path = Path(os.environ.get("ORCA_TG_CONFIG") or path or DEFAULT_CONFIG).expanduser()
    if not path.exists():
        raise ConfigError(f"config file not found: {path} (see config.example.toml)")
    with path.open("rb") as fh:
        raw = tomllib.load(fh)
    return build_config(raw, path=path, require_tokens=require_tokens)


def build_config(raw: dict, *, path: Path | None = None, require_tokens: bool = True,
                 environ: Mapping[str, str] | None = None) -> Config:
    env: Mapping[str, str] = os.environ if environ is None else environ
    allowed = raw.get("allowed_user_ids") or []
    if not isinstance(allowed, list) or not allowed or not all(isinstance(x, int) for x in allowed):
        raise ConfigError("allowed_user_ids must be a non-empty list of Telegram user ids (integers)")
    owner_chat = int(raw.get("chat_id", allowed[0]))

    mode = raw.get("mode", "per-bot")
    if mode not in MODES:
        raise ConfigError(f"mode must be one of {MODES}")
    send_via = raw.get("send_via", "bot")
    if send_via not in ("bot", "unified"):
        raise ConfigError("send_via must be 'bot' or 'unified'")
    non_reply = raw.get("non_reply", "hint")
    if non_reply not in NON_REPLY_MODES:
        raise ConfigError(f"non_reply must be one of {NON_REPLY_MODES}")

    secrets_path = Path(raw.get("secrets_file", DEFAULT_SECRETS)).expanduser()
    secrets: dict[str, str] = {}
    if secrets_path.exists():
        if not secrets_file_is_private(secrets_path):
            raise ConfigError(f"{secrets_path} is readable by others; run: chmod 600 {secrets_path}")
        secrets = parse_env_file(secrets_path)

    def token_for(section: dict, where: str) -> str:
        var, file = section.get("token_env", ""), section.get("token_file", "")
        token = ""
        if file:
            fpath = Path(file).expanduser()
            if fpath.exists():
                if not secrets_file_is_private(fpath):
                    raise ConfigError(f"{fpath} is readable by others; run: chmod 600 {fpath}")
                token = fpath.read_text().strip()
        if var and not token:
            token = env.get(var) or secrets.get(var, "")
        if require_tokens and not token:
            source = f"file {file}" if file else f"variable {var} (environment or {secrets_path})"
            raise ConfigError(f"{where}: no token found in {source}")
        return token

    bots: dict[str, OrcaBot] = {}
    for name, section in (raw.get("bots") or {}).items():
        section = section or {}
        bot = OrcaBot(name=name, slug=section.get("slug") or slugify(name), label=section.get("label", ""),
                      token_env=section.get("token_env", ""), token_file=section.get("token_file", ""),
                      remind=bool(section.get("remind", False)))
        if any(b.slug == bot.slug for b in bots.values()):
            raise ConfigError(f"two bots share the slug {bot.slug!r}; set slug = \"...\" on one of them")
        bots[name] = bot
    if not bots:
        raise ConfigError('no [bots."<Orca bot name>"] sections in config')

    gateways: dict[str, Gateway] = {}
    if mode in ("per-bot", "both"):
        for bot in bots.values():
            if not (bot.token_env or bot.token_file):
                if mode == "per-bot":
                    raise ConfigError(f"bots.{bot.name!r}: token_env or token_file is required in per-bot mode")
                continue
            if bot.slug == UNIFIED_KEY:
                raise ConfigError("a bot slug cannot be 'unified'")
            gateways[bot.slug] = Gateway(key=bot.slug, token_env=bot.token_env, chat_id=owner_chat,
                                         bots=[bot.name], unified=False,
                                         token=token_for({"token_env": bot.token_env,
                                                          "token_file": bot.token_file}, f"bots.{bot.name!r}"))
    if mode in ("unified", "both"):
        section = raw.get("unified") or {}
        var = section.get("token_env") or section.get("token_file", "")
        if not var:
            raise ConfigError("[unified] token_env or token_file is required in unified/both mode")
        served = section.get("bots") or list(bots)
        unknown = [b for b in served if b not in bots]
        if unknown:
            raise ConfigError(f"[unified] bots lists unknown bots: {unknown}")
        gateways[UNIFIED_KEY] = Gateway(key=UNIFIED_KEY, token_env=var, chat_id=owner_chat, bots=list(served),
                                        unified=True, token=token_for(section, "[unified]"))

    seen: dict[str, str] = {}
    for gw in gateways.values():
        if gw.token and gw.token in seen:
            raise ConfigError(f"gateways {seen[gw.token]!r} and {gw.key!r} use the same token; each needs its own")
        seen[gw.token] = gw.key

    return Config(
        allowed_user_ids=set(allowed),
        bots=bots,
        gateways=gateways,
        mode=mode,
        owner_name=str(raw.get("owner_name", "Your owner")),
        send_via=send_via,
        non_reply=non_reply,
        data_dir=Path(raw.get("data_dir", DATA_DIR)).expanduser(),
        orca_bin=find_orca_bin(raw.get("orca_bin", "")),
        max_upload_mb=int(raw.get("max_upload_mb", 50)),
        poll_timeout=int(raw.get("poll_timeout", 50)),
        path=path,
    )
