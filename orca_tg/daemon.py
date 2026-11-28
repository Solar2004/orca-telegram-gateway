"""The long-running poller: one thread per gateway, long polling getUpdates."""

from __future__ import annotations

import logging
import signal
import threading
import time

from . import commands
from .config import Config, Gateway
from .inbound import Processor
from .orca import OrcaAPI
from .store import Store
from .telegram import BotAPI, TelegramError, make_api

log = logging.getLogger(__name__)

RETRY_PENDING_EVERY = 30  # seconds between retries of queued deliveries


class GatewayWorker(threading.Thread):
    def __init__(self, cfg: Config, gw: Gateway, orca: OrcaAPI, stop: threading.Event, api: BotAPI | None = None):
        super().__init__(name=f"gw-{gw.key}", daemon=True)
        self.cfg, self.gw, self.orca, self.stop = cfg, gw, orca, stop
        self.api = api or make_api(gw.token, gw.key)
        self.error: str | None = None

    def setup(self) -> None:
        me = self.api.call("getMe")
        log.info("[%s] connected as @%s (%s)", self.gw.key, me.get("username"), self.gw.describe())
        self.api.call("setMyCommands", {"commands": commands.menu(self.cfg, self.gw)})

    def run(self) -> None:
        store = Store(self.cfg.db_path)  # one sqlite connection per thread
        proc = Processor(self.cfg, store, self.api, self.gw, self.orca)
        backoff = 1.0
        last_retry = 0.0
        while not self.stop.is_set():
            try:
                if not last_retry:
                    self.setup()
                if time.monotonic() - last_retry > RETRY_PENDING_EVERY:
                    proc.flush()
                    last_retry = time.monotonic()
                offset = store.get_offset(self.gw.key)
                updates = self.api.call(
                    "getUpdates",
                    {"offset": offset or None, "timeout": self.cfg.poll_timeout, "allowed_updates": ["message"]},
                    timeout=self.cfg.poll_timeout + 15,
                )
                if updates:
                    proc.handle_batch(updates)
                    store.set_offset(self.gw.key, max(u["update_id"] for u in updates) + 1)
                backoff = 1.0
            except TelegramError as exc:
                if exc.code == 401:
                    self.error = "token rejected by Telegram (401); fix it and restart"
                    log.error("[%s] %s", self.gw.key, self.error)
                    return
                if exc.code == 409:
                    log.error("[%s] another process is polling this bot (409); retrying in 30s", self.gw.key)
                    backoff = 30.0
                else:
                    log.warning("[%s] %s; retrying in %.0fs", self.gw.key, exc, backoff)
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 60.0)
            except Exception:
                log.exception("[%s] unexpected error", self.gw.key)
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 60.0)
        store.close()


def run_daemon(cfg: Config, orca: OrcaAPI) -> int:
    stop = threading.Event()

    def on_signal(signum, _frame):
        log.info("signal %s: stopping", signum)
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    Store(cfg.db_path).close()  # create the schema once before threads start
    workers = [GatewayWorker(cfg, gw, orca, stop) for gw in cfg.gateways.values()]
    log.info("starting %d gateway(s) in %s mode", len(workers), cfg.mode)
    for w in workers:
        w.start()
    while not stop.is_set():
        if workers and all(not w.is_alive() for w in workers):
            log.error("all gateways stopped")
            return 1
        stop.wait(5)
    return 0
