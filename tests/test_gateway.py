"""Tests for config, allowlist, routing, commands, the message map and sending.

Run with: python -m unittest discover -s tests
Everything is offline: the Bot API is MockTelegram, Orca is FakeOrca.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from orca_tg import commands, remind
from orca_tg.config import DATA_DIR as DEFAULT_DATA, ConfigError, build_config, slugify
from orca_tg.inbound import Processor
from orca_tg.orca import BotInfo, Item, OrcaCLI, OrcaError
from orca_tg.send import parse_reply_ref, resolve_gateway, send, split_text
from orca_tg.store import Store
from orca_tg.telegram import MockTelegram

OWNER = 111
STRANGER = 999


class FakeOrca:
    def __init__(self):
        self.delivered: list[dict] = []
        self.fail = 0  # number of upcoming deliveries that fail

    def deliver(self, bot, subject, body, chat=None):
        if self.fail:
            self.fail -= 1
            raise OrcaError("orca is down")
        self.delivered.append({"bot": bot, "subject": subject, "body": body, "chat": chat})
        return "home" if not chat else f"chat:{chat}"

    def list_bots(self):
        return [BotInfo("Main delivery", False), BotInfo("Sleepe", False), BotInfo("WhatsSleep", True)]

    def items(self, bot):
        if bot == "Sleepe":
            return [Item(3, "Planned thing", "planned"), Item(21, "Roadmap", "needs_you", "Pick an option")]
        return []


def raw_config(mode="per-bot", **extra):
    raw = {
        "allowed_user_ids": [OWNER],
        "mode": mode,
        "bots": {
            "Main delivery": {"token_env": "T_MAIN", "label": "📦"},
            "Sleepe": {"token_env": "T_SLEEPE"},
            "WhatsSleep": {"token_env": "T_WS"},
        },
        "unified": {"token_env": "T_UNI"},
    }
    raw.update(extra)
    return raw


ENV = {"T_MAIN": "1:main", "T_SLEEPE": "2:sleepe", "T_WS": "3:ws", "T_UNI": "4:uni"}


def message(mid, text="hi", sender=OWNER, reply_to=None, chat_type="private", **more):
    msg = {"message_id": mid, "from": {"id": sender}, "chat": {"id": sender, "type": chat_type}, "date": 0,
           "text": text}
    if reply_to:
        msg["reply_to_message"] = {"message_id": reply_to, "text": "original"}
    msg.update(more)
    return msg


class Base(unittest.TestCase):
    mode = "per-bot"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cfg = build_config(raw_config(self.mode, data_dir=str(self.dir / "data"),
                                           secrets_file=str(self.dir / "none.env")), environ=ENV)
        self.store = Store(self.cfg.db_path)
        self.orca = FakeOrca()
        self.apis: dict[str, MockTelegram] = {}

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def api(self, key):
        return self.apis.setdefault(key, MockTelegram(self.dir / "mock", key))

    def proc(self, key):
        return Processor(self.cfg, self.store, self.api(key), self.cfg.gateways[key], self.orca)

    def bot_says(self, key, bot, text="result", orca_chat=None):
        gw = self.cfg.gateways[key]
        return send(self.cfg, self.store, self.api(key), gw, bot, text, orca_chat=orca_chat)[0]

    def answers(self, key):
        return [c["params"]["text"] for c in self.api(key).calls() if c["method"] == "sendMessage"]


class ConfigTests(unittest.TestCase):
    def test_slugify(self):
        self.assertEqual(slugify("Main delivery"), "main_delivery")
        self.assertEqual(slugify("WhatsSleep"), "whatssleep")

    def test_per_bot_mode_has_one_gateway_per_bot(self):
        cfg = build_config(raw_config("per-bot"), environ=ENV)
        self.assertEqual(sorted(cfg.gateways), ["main_delivery", "sleepe", "whatssleep"])

    def test_unified_mode(self):
        cfg = build_config(raw_config("unified"), environ=ENV)
        self.assertEqual(list(cfg.gateways), ["unified"])
        self.assertEqual(cfg.gateways["unified"].bots, ["Main delivery", "Sleepe", "WhatsSleep"])

    def test_both_mode_and_send_via(self):
        cfg = build_config(raw_config("both", send_via="unified"), environ=ENV)
        self.assertEqual(len(cfg.gateways), 4)
        self.assertEqual(cfg.gateway_for("Sleepe").key, "unified")
        self.assertEqual(cfg.gateway_for("Sleepe", "bot").key, "sleepe")

    def test_missing_token_is_an_error(self):
        with self.assertRaises(ConfigError):
            build_config(raw_config("per-bot"), environ={"T_MAIN": "x"})

    def test_shared_token_rejected(self):
        with self.assertRaises(ConfigError):
            build_config(raw_config("both"), environ=ENV | {"T_UNI": "1:main"})

    def test_allowlist_required(self):
        raw = raw_config()
        raw["allowed_user_ids"] = []
        with self.assertRaises(ConfigError):
            build_config(raw, environ=ENV)

    def test_token_file_must_be_private(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "x.token"
            f.write_text("5:file\n")
            raw = raw_config("unified")
            raw["unified"] = {"token_file": str(f)}
            os.chmod(f, 0o644)
            with self.assertRaises(ConfigError):
                build_config(raw, environ=ENV)
            os.chmod(f, 0o600)
            self.assertEqual(build_config(raw, environ=ENV).gateways["unified"].token, "5:file")

    def test_bot_lookup_by_slug_and_prefix(self):
        cfg = build_config(raw_config(), environ=ENV)
        self.assertEqual(cfg.bot("main_delivery").name, "Main delivery")
        self.assertEqual(cfg.bot("main").name, "Main delivery")
        self.assertEqual(cfg.bot("SLEEPE").name, "Sleepe")
        with self.assertRaises(ConfigError):
            cfg.bot("nobody")

    def test_repr_hides_token(self):
        cfg = build_config(raw_config(), environ=ENV)
        self.assertNotIn("1:main", repr(cfg))


class AllowlistTests(Base):
    def test_stranger_dropped_silently(self):
        sent = self.bot_says("main_delivery", "Main delivery")
        out = self.proc("main_delivery").handle(1, [message(5, sender=STRANGER, reply_to=sent.message_id)])
        self.assertEqual(out.action, "dropped")
        self.assertEqual(self.orca.delivered, [])
        self.assertEqual(self.answers("main_delivery"), ["result"])  # only the bot's own message

    def test_group_chat_dropped(self):
        out = self.proc("main_delivery").handle(1, [message(5, chat_type="group")])
        self.assertEqual(out.action, "dropped")


class PerBotRoutingTests(Base):
    def test_reply_routes_to_bot_and_its_chat(self):
        sent = self.bot_says("main_delivery", "Main delivery", "build done", orca_chat="chat-1")
        out = self.proc("main_delivery").handle(1, [message(50, "ship it", reply_to=sent.message_id)])
        self.assertEqual(out.action, "delivered")
        d = self.orca.delivered[0]
        self.assertEqual((d["bot"], d["chat"]), ("Main delivery", "chat-1"))
        self.assertIn("ship it", d["body"])
        self.assertIn("> build done", d["body"])
        self.assertIn("--reply-to main_delivery/50", d["body"])
        reactions = [c for c in self.api("main_delivery").calls() if c["method"] == "setMessageReaction"]
        self.assertEqual(reactions[0]["params"]["message_id"], 50)

    def test_non_reply_gets_hint(self):
        out = self.proc("sleepe").handle(1, [message(9, "hello")])
        self.assertEqual(out.action, "hint")
        self.assertEqual(self.orca.delivered, [])

    def test_non_reply_home_mode(self):
        self.cfg.non_reply = "home"
        out = self.proc("sleepe").handle(1, [message(9, "hello")])
        self.assertEqual(out.action, "delivered")
        self.assertEqual(self.orca.delivered[0]["chat"], None)

    def test_reply_to_unknown_message_still_goes_to_the_only_bot(self):
        out = self.proc("sleepe").handle(1, [message(9, "re", reply_to=12345)])
        self.assertEqual(out.bot, "Sleepe")

    def test_attachments_downloaded(self):
        sent = self.bot_says("main_delivery", "Main delivery")
        msg = message(51, reply_to=sent.message_id, photo=[{"file_id": "small", "file_size": 10},
                                                           {"file_id": "big", "file_size": 3}])
        del msg["text"]
        msg["caption"] = "look"
        out = self.proc("main_delivery").handle(1, [msg])
        self.assertEqual(len(out.attachments), 1)
        self.assertTrue(out.attachments[0].path.exists())
        self.assertIn(str(out.attachments[0].path), self.orca.delivered[0]["body"])
        get_file = [c for c in self.api("main_delivery").calls() if c["method"] == "getFile"]
        self.assertEqual(get_file[0]["params"]["file_id"], "big")

    def test_too_big_attachment_is_noted_not_downloaded(self):
        sent = self.bot_says("main_delivery", "Main delivery")
        msg = message(52, reply_to=sent.message_id, document={"file_id": "d", "file_size": 30 * 1024 * 1024,
                                                              "file_name": "big.zip"})
        out = self.proc("main_delivery").handle(1, [msg])
        self.assertIsNone(out.attachments[0].path)
        self.assertIn("20 MB", self.orca.delivered[0]["body"])

    def test_album_is_one_delivery(self):
        sent = self.bot_says("main_delivery", "Main delivery")
        parts = [message(60 + i, reply_to=sent.message_id, media_group_id="g", photo=[{"file_id": f"p{i}"}])
                 for i in range(3)]
        updates = [{"update_id": 100 + i, "message": m} for i, m in enumerate(parts)]
        self.proc("main_delivery").handle_batch(updates)
        self.assertEqual(len(self.orca.delivered), 1)
        self.assertEqual(self.orca.delivered[0]["body"].count("- photo:"), 3)


class UnifiedRoutingTests(Base):
    mode = "unified"

    def test_reply_routes_to_the_bot_that_sent(self):
        a = self.bot_says("unified", "Main delivery", "from main")
        b = self.bot_says("unified", "Sleepe", "from sleepe")
        p = self.proc("unified")
        p.handle(1, [message(70, "to sleepe", reply_to=b.message_id)])
        p.handle(2, [message(71, "to main", reply_to=a.message_id)])
        self.assertEqual([d["bot"] for d in self.orca.delivered], ["Sleepe", "Main delivery"])

    def test_messages_are_labeled(self):
        self.bot_says("unified", "Main delivery", "hello")
        self.bot_says("unified", "Sleepe", "hey")
        calls = [c for c in self.api("unified").calls() if c["method"] == "sendMessage"]
        self.assertEqual(calls[0]["params"]["text"], "📦 Main delivery\nhello")
        self.assertEqual(calls[0]["params"]["entities"][0], {"type": "bold", "offset": 0, "length": 16})
        self.assertEqual(calls[1]["params"]["text"], "[Sleepe]\nhey")

    def test_unknown_reply_target_hints(self):
        out = self.proc("unified").handle(1, [message(72, "?", reply_to=4242)])
        self.assertEqual(out.action, "hint")
        self.assertEqual(self.orca.delivered, [])

    def test_non_reply_hints_even_in_home_mode(self):
        self.cfg.non_reply = "home"
        out = self.proc("unified").handle(1, [message(73, "hello")])
        self.assertEqual(out.action, "hint")

    def test_reply_to_own_routed_message(self):
        p = self.proc("unified")
        p.handle(1, [message(80, "/to sleepe start X")])
        p.handle(2, [message(81, "and also Y", reply_to=80)])
        self.assertEqual([d["bot"] for d in self.orca.delivered], ["Sleepe", "Sleepe"])


class CommandTests(Base):
    mode = "both"

    def ctx(self, key):
        return commands.CommandContext(self.cfg, self.cfg.gateways[key], self.orca)

    def test_parse(self):
        self.assertEqual(commands.parse("/to@orca_bot sleepe hi there"), ("to", "sleepe hi there"))
        self.assertEqual(commands.parse("/status"), ("status", ""))
        self.assertIsNone(commands.parse("hello"))

    def test_to_with_multiword_name(self):
        out = self.proc("unified").handle(1, [message(90, "/to Main delivery check the PR")])
        self.assertEqual(out.bot, "Main delivery")
        d = self.orca.delivered[0]
        self.assertIn("check the PR", d["body"])
        self.assertNotIn("/to", d["body"].split("\n")[1])
        self.assertEqual(d["subject"], "Telegram message from Your owner")

    def test_slug_shortcut(self):
        out = self.proc("unified").handle(1, [message(91, "/whatssleep wake up")])
        self.assertEqual(out.bot, "WhatsSleep")

    def test_to_unknown_bot(self):
        out = self.proc("unified").handle(1, [message(92, "/to nobody hi")])
        self.assertEqual(out.action, "command")
        self.assertIn("Usage", self.answers("unified")[-1])

    def test_to_not_offered_per_bot(self):
        self.proc("sleepe").handle(1, [message(93, "/to sleepe hi")])
        self.assertEqual(self.orca.delivered, [])
        self.assertIn("Unknown command", self.answers("sleepe")[-1])

    def test_status_per_bot_defaults_to_its_bot(self):
        text = commands.dispatch(self.ctx("sleepe"), "/status").text
        self.assertIn("Needs you: Roadmap", text)
        self.assertLess(text.index("Roadmap"), text.index("Planned thing"))
        self.assertNotIn("Main delivery", text)

    def test_status_unified_all_and_one(self):
        self.assertIn("Main delivery: nothing open", commands.dispatch(self.ctx("unified"), "/status").text)
        self.assertNotIn("Sleepe", commands.dispatch(self.ctx("unified"), "/status main").text)

    def test_bots(self):
        text = commands.dispatch(self.ctx("unified"), "/bots").text
        self.assertIn("WhatsSleep /whatssleep – paused", text)
        self.assertIn("1 need you", text)

    def test_menu(self):
        uni = [c["command"] for c in commands.menu(self.cfg, self.cfg.gateways["unified"])]
        self.assertEqual(uni[:4], ["help", "bots", "to", "status"])
        self.assertIn("main_delivery", uni)
        per = [c["command"] for c in commands.menu(self.cfg, self.cfg.gateways["sleepe"])]
        self.assertNotIn("to", per)
        self.assertNotIn("sleepe", per)

    def test_registry_is_extensible(self):
        @commands.command("ping", "Check the gateway is alive")
        def ping(ctx, args):
            return commands.Reply(text="pong")
        try:
            self.assertEqual(commands.dispatch(self.ctx("sleepe"), "/ping").text, "pong")
            self.assertIn("ping", [c["command"] for c in commands.menu(self.cfg, self.cfg.gateways["sleepe"])])
        finally:
            del commands.REGISTRY["ping"]


class StoreTests(Base):
    def test_map_survives_reopen(self):
        sent = self.bot_says("main_delivery", "Main delivery", "persist me", orca_chat="c9")
        self.store.close()
        self.store = Store(self.cfg.db_path)
        ref = self.store.lookup("main_delivery", OWNER, sent.message_id)
        self.assertEqual((ref.bot, ref.orca_chat, ref.excerpt), ("Main delivery", "c9", "persist me"))

    def test_map_is_per_gateway(self):
        sent = self.bot_says("main_delivery", "Main delivery")
        self.assertIsNone(self.store.lookup("sleepe", OWNER, sent.message_id))

    def test_offsets(self):
        self.assertEqual(self.store.get_offset("x"), 0)
        self.store.set_offset("x", 42)
        self.assertEqual(self.store.get_offset("x"), 42)

    def test_failed_delivery_is_retried_then_reported(self):
        sent = self.bot_says("main_delivery", "Main delivery")
        self.orca.fail = 1
        p = self.proc("main_delivery")
        out = p.handle(1, [message(55, "later", reply_to=sent.message_id)])
        self.assertEqual(out.action, "queued")
        self.assertEqual(p.flush(), 1)
        self.assertEqual(self.orca.delivered[0]["bot"], "Main delivery")
        self.orca.fail = 99
        p.handle(2, [message(56, "never", reply_to=sent.message_id)])
        for _ in range(5):
            p.flush()
        self.assertIn("Could not deliver", self.answers("main_delivery")[-1])
        self.assertEqual(self.store.pending("main_delivery"), [])

    def test_duplicate_update_not_queued_twice(self):
        sent = self.bot_says("main_delivery", "Main delivery")
        p = self.proc("main_delivery")
        m = message(57, "once", reply_to=sent.message_id)
        p.handle(7, [m])
        p.handle(7, [m])
        self.assertEqual(len(self.orca.delivered), 1)


class SendTests(Base):
    def test_split_text(self):
        chunks = split_text("a" * 5000, 4096)
        self.assertEqual([len(c) for c in chunks], [4096, 904])

    def test_reply_ref(self):
        self.assertEqual(parse_reply_ref("unified/12"), ("unified", 12))
        self.assertEqual(parse_reply_ref("12"), (None, 12))
        self.assertEqual(parse_reply_ref(None), (None, None))

    def test_reply_ref_selects_gateway(self):
        self.cfg.mode = "both"
        with self.assertRaises(ConfigError):
            resolve_gateway(self.cfg, "Sleepe", None, "main_delivery")

    def test_file_with_short_text_uses_caption(self):
        img = self.dir / "a.png"
        img.write_bytes(b"\x89PNG....")
        gw = self.cfg.gateways["main_delivery"]
        sent = send(self.cfg, self.store, self.api("main_delivery"), gw, "Main delivery", "chart", [img],
                    reply_to=7)
        self.assertEqual([s.kind for s in sent], ["photo"])
        call = self.api("main_delivery").calls()[-1]
        self.assertEqual(call["method"], "sendPhoto")
        self.assertEqual(call["params"]["caption"], "chart")
        self.assertEqual(call["params"]["reply_parameters"]["message_id"], 7)

    def test_unknown_extension_goes_as_document(self):
        f = self.dir / "notes.xyz"
        f.write_text("x")
        gw = self.cfg.gateways["main_delivery"]
        send(self.cfg, self.store, self.api("main_delivery"), gw, "Main delivery", "", [f])
        self.assertEqual(self.api("main_delivery").calls()[-1]["method"], "sendDocument")

    def test_missing_file_fails_before_sending(self):
        gw = self.cfg.gateways["main_delivery"]
        with self.assertRaises(Exception):
            send(self.cfg, self.store, self.api("main_delivery"), gw, "Main delivery", "x", [self.dir / "nope.png"])
        self.assertEqual(self.api("main_delivery").calls(), [])


def _rec(kind, content, **more):
    return {"type": kind, "message": {"content": content}, **more}


def _bash(cmd):
    return _rec("assistant", [{"type": "tool_use", "name": "Bash", "input": {"command": cmd}}])


def _result():
    return _rec("user", [{"type": "tool_result", "content": "ok"}])


WORKER_DONE = "──── From: STRUCTWORKER_X (structworker) (worker_done) ────\nSubject: Item 20 done: loop built\nbody"
STATUS_MAIL = "──── From: STRUCTWORKER_X (structworker) (status) ────\nSubject: Worker is retrying the model API"


class OrcaCLITests(unittest.TestCase):
    def test_names_itself_outside_an_orca_terminal(self):
        # A systemd service has no Orca terminal; Orca then needs --from to send mail.
        saved = os.environ.pop("ORCA_TERMINAL_HANDLE", None)
        try:
            self.assertEqual(OrcaCLI("orca")._sender(), ["--from", "telegram-gateway"])
            os.environ["ORCA_TERMINAL_HANDLE"] = "term_x"
            self.assertEqual(OrcaCLI("orca")._sender(), [])
        finally:
            os.environ.pop("ORCA_TERMINAL_HANDLE", None)
            if saved is not None:
                os.environ["ORCA_TERMINAL_HANDLE"] = saved


class RemindTests(unittest.TestCase):
    def transcript(self, *prompt_texts, commands=()):
        recs = [_rec("user", "old request"), _bash("orca-tg send old"), _result(), _rec("assistant", [])]
        recs += [_rec("user", [{"type": "text", "text": t}]) for t in prompt_texts]
        for c in commands:
            recs += [_bash(c), _result()]
        return recs

    def why(self, *prompts, commands=()):
        return remind.reason_for(remind.last_turn(self.transcript(*prompts, commands=commands)))

    def test_worker_done_without_send_reminds(self):
        self.assertIn("worker_done", self.why("[Orca: your live work now]", WORKER_DONE, commands=["git log"]))

    def test_sent_this_turn_no_reminder(self):
        self.assertIsNone(self.why(WORKER_DONE, commands=["orca-tg send 'done'"]))

    def test_send_in_earlier_turn_does_not_count(self):
        turn = remind.last_turn(self.transcript(WORKER_DONE))
        self.assertEqual(turn.commands, [])
        self.assertEqual(len(turn.prompts), 1)

    def test_owner_typing_means_no_reminder(self):
        self.assertIsNone(self.why("how is it going?", commands=["orca bot item done 4"]))

    def test_status_mail_no_reminder(self):
        self.assertIsNone(self.why(STATUS_MAIL, commands=["ls"]))

    def test_item_done_or_needs_you_reminds(self):
        self.assertIsNotNone(self.why(STATUS_MAIL, commands=['orca bot item done 7 --note "ok"']))
        self.assertIsNotNone(self.why(STATUS_MAIL, commands=["orca bot item set 7 --status needs-you --ask x"]))
        self.assertIsNone(self.why(STATUS_MAIL, commands=["orca bot item set 7 --status waiting"]))

    def test_stop_hook_feedback_is_not_a_turn_boundary(self):
        recs = self.transcript(WORKER_DONE, commands=["git push"])
        recs.append(_rec("user", "Stop hook feedback:\n[pulido] ..."))
        recs.append(_bash("make test"))
        turn = remind.last_turn(recs)
        self.assertEqual(turn.commands, ["make test", "git push"])
        self.assertIsNotNone(remind.reason_for(turn))

    def run_hook(self, recs, *, remind_on=True, active=False):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d) / "bots" / "main-delivery"
            home.mkdir(parents=True)
            (home / "bot.json").write_text('{"name": "Main delivery"}')
            t = Path(d) / "t.jsonl"
            t.write_text("\n".join(json.dumps(r) for r in recs) + "\nnot json\n")
            raw = raw_config()
            raw["bots"]["Main delivery"]["remind"] = remind_on
            raw["data_dir"] = d
            cfg = build_config(raw, environ=ENV)
            stdin = json.dumps({"cwd": str(home), "transcript_path": str(t), "stop_hook_active": active})
            return remind.run_stop_hook(stdin, lambda: cfg)

    def test_hook_blocks_once_and_only_when_opted_in(self):
        recs = self.transcript(WORKER_DONE)
        out = json.loads(self.run_hook(recs))
        self.assertEqual(out["decision"], "block")
        self.assertIn("orca-tg send", out["reason"])
        self.assertEqual(self.run_hook(recs, active=True), "")
        self.assertEqual(self.run_hook(recs, remind_on=False), "")
        self.assertFalse((DEFAULT_DATA / "hook.log").exists() and "loop built" in (DEFAULT_DATA / "hook.log").read_text())

    def test_hook_never_raises(self):
        self.assertEqual(remind.run_stop_hook("{not json", lambda: None), "")

    def test_set_hook_keeps_other_settings(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            path = remind.settings_path(home)
            path.parent.mkdir()
            path.write_text(json.dumps({"model": "x", "hooks": {"Stop": [{"hooks": [{"command": "other"}]}]}}))
            self.assertEqual(remind.set_hook(home, True, "/b/orca-tg hook stop"), "added")
            self.assertEqual(remind.set_hook(home, True, "/b/orca-tg hook stop"), "unchanged")
            self.assertEqual(len(json.loads(path.read_text())["hooks"]["Stop"]), 2)
            self.assertEqual(remind.set_hook(home, False, "/b/orca-tg hook stop"), "removed")
            self.assertEqual(json.loads(path.read_text()), {"model": "x", "hooks": {"Stop": [{"hooks": [{"command": "other"}]}]}})
            home2 = Path(d) / "h2"
            home2.mkdir()
            remind.set_hook(home2, True, "orca-tg hook stop")
            remind.set_hook(home2, False, "orca-tg hook stop")
            self.assertFalse(remind.settings_path(home2).exists())


if __name__ == "__main__":
    unittest.main()
