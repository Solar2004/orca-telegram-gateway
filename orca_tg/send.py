"""Outbound: an Orca bot sends text and files to its owner through a gateway."""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

from .config import Config, ConfigError, Gateway
from .media import MB, METHODS, MediaError, detect_kind, prepare_video
from .store import Store
from .telegram import BotAPI, utf16_len

log = logging.getLogger(__name__)

TEXT_LIMIT = 4096
CAPTION_LIMIT = 1024


@dataclass
class Sent:
    gateway: str
    message_id: int
    kind: str

    @property
    def ref(self) -> str:
        return f"{self.gateway}/{self.message_id}"


def label_for(cfg: Config, gw: Gateway, bot_name: str) -> str:
    """Prefix shown in unified mode so the owner sees which bot is talking."""
    if not gw.unified:
        return ""
    bot = cfg.bot(bot_name)
    return f"{bot.label} {bot.name}".strip() if bot.label else f"[{bot.name}]"


def with_label(label: str, text: str) -> tuple[str, list[dict] | None]:
    if not label:
        return text, None
    full = f"{label}\n{text}" if text else label
    return full, [{"type": "bold", "offset": 0, "length": utf16_len(label)}]


def split_text(text: str, limit: int) -> list[str]:
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


def parse_reply_ref(ref: str | int | None) -> tuple[str | None, int | None]:
    if ref is None or ref == "":
        return None, None
    s = str(ref)
    if "/" in s:
        gw, _, mid = s.rpartition("/")
        return gw, int(mid)
    return None, int(s)


def resolve_gateway(cfg: Config, bot_name: str, via: str | None, reply_gw: str | None) -> Gateway:
    bot = cfg.bot(bot_name)
    if reply_gw:
        gw = cfg.gateways.get(reply_gw)
        if not gw or bot.name not in gw.bots:
            raise ConfigError(f"reply reference names gateway {reply_gw!r}, which does not serve {bot.name!r}")
        return gw
    return cfg.gateway_for(bot.name, via)


def send(cfg: Config, store: Store, api: BotAPI, gw: Gateway, bot_name: str, text: str = "",
         files: list[Path] | None = None, *, kind: str | None = None, reply_to: int | None = None,
         silent: bool = False, orca_chat: str | None = None) -> list[Sent]:
    bot = cfg.bot(bot_name)
    files = [Path(f).expanduser().resolve() for f in (files or [])]
    for f in files:
        if not f.is_file():
            raise MediaError(f"no such file: {f}")
    if kind and kind not in METHODS:
        raise MediaError(f"--as must be one of {', '.join(METHODS)}")
    if not text and not files:
        raise MediaError("nothing to send: give a text and/or --file")

    label = label_for(cfg, gw, bot.name)
    limit = cfg.max_upload_mb * MB
    sent: list[Sent] = []

    def common() -> dict:
        params: dict = {"chat_id": gw.chat_id}
        if silent:
            params["disable_notification"] = True
        if reply_to and not sent:  # only the first message is threaded as the reply
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        return params

    def remember(result: dict, k: str, excerpt: str) -> None:
        mid = int(result["message_id"])
        store.record(gw.key, gw.chat_id, mid, bot.name, direction="out", kind=k, excerpt=excerpt,
                     orca_chat=orca_chat)
        sent.append(Sent(gw.key, mid, k))

    caption = ""
    room = CAPTION_LIMIT - (len(label) + 1 if label else 0)
    if files and text and len(text) <= room:
        caption, text = text, ""

    for chunk in split_text(text, TEXT_LIMIT - len(label) - 1) if text else []:
        body, entities = with_label(label, chunk)
        params = common() | {"text": body, "link_preview_options": {"is_disabled": True}}
        if entities:
            params["entities"] = entities
        remember(api.call("sendMessage", params), "text", chunk)

    tmpdirs: list[Path] = []
    try:
        for f in files:
            k = kind or detect_kind(f)
            path = f
            if k == "video":
                path = prepare_video(f, limit)
                if path != f:
                    tmpdirs.append(path.parent)
            if path.stat().st_size > limit:
                raise MediaError(f"{f.name} is {path.stat().st_size / MB:.1f} MB; the Bot API upload limit is "
                                 f"{cfg.max_upload_mb} MB")
            method, field = METHODS[k]
            cap_text, entities = with_label(label, caption)
            params = common()
            if cap_text:
                params["caption"] = cap_text
                if entities:
                    params["caption_entities"] = entities
            if k == "video":
                params["supports_streaming"] = True
            result = api.call(method, params, files={field: path}, timeout=600)
            remember(result, k, caption or f.name)
            caption = ""  # caption goes on the first file only
    finally:
        for d in tmpdirs:
            shutil.rmtree(d, ignore_errors=True)
    return sent
