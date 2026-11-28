# orca-telegram-gateway

Telegram gateways for Orca bots. Your Orca bots send you text,
images, videos, documents, reminders and results on Telegram; when you **reply** to
one of their messages, the reply (with any photo, voice note, video or document)
lands in that bot's Orca chat and wakes it up.

```
 Orca bot ── orca-tg send ──────────────► Telegram Bot API ──► your phone
    ▲                                                              │ reply-to
    └── orca orchestration send --to bot:<name> ◄── orca-tg daemon ◄┘ (long polling)
```

- **Per-bot mode**: each Orca bot has its own Telegram bot (one BotFather token each).
- **Unified mode**: one Telegram bot, one chat, all Orca bots post there with a label
  (`📦 Main delivery`); commands start conversations with any bot.
- **Both**: run both side by side.

Python 3.11+ standard library only. No public endpoint: the daemon uses long polling.

## Install

```sh
git clone https://github.com/<you>/orca-telegram-gateway && cd orca-telegram-gateway
scripts/install.sh        # ~/.local/bin/orca-tg, config skeleton, systemd user unit
```

`install.sh` symlinks `bin/orca-tg` into `~/.local/bin`, copies
`config.example.toml` to `~/.config/orca-telegram-gateway/config.toml` (if absent)
and installs `orca-telegram-gateway.service` for `systemd --user`.

## Create the Telegram bot(s) in BotFather

1. Open [@BotFather](https://t.me/BotFather), send `/newbot`, pick a name and a
   username ending in `bot`. Do this once for the unified bot, or once per Orca bot.
2. BotFather answers with a token like `123456789:AA…`. Save it to a file **outside
   any repository** and make it private:
   ```sh
   mkdir -p ~/.config/orca-telegram-gateway/secrets && chmod 700 ~/.config/orca-telegram-gateway/secrets
   $EDITOR ~/.config/orca-telegram-gateway/secrets/unified.token     # paste only the token
   chmod 600 ~/.config/orca-telegram-gateway/secrets/unified.token
   ```
3. Open each new bot in Telegram and press **Start** (a bot cannot message you first).
4. Find your numeric Telegram user id: send the bot any message and run
   `orca-tg whoami` (before starting the daemon), or ask [@userinfobot](https://t.me/userinfobot).

Never paste a token into a chat, an issue or a commit. `scripts/secret-scan.sh` checks
the tree and the git history for token-shaped strings and for the tokens configured on
this machine; run it before pushing.

## Configure

`~/.config/orca-telegram-gateway/config.toml` (full example in `config.example.toml`):

```toml
allowed_user_ids = [123456789]      # only these Telegram users are listened to
owner_name = "Alexander"
mode = "unified"                    # per-bot | unified | both

[bots."Main delivery"]              # names exactly as in `orca bot list`
label = "📦"
[bots."Sleepe"]
label = "🌙"

[unified]
token_file = "~/.config/orca-telegram-gateway/secrets/unified.token"
```

In per-bot mode each `[bots."…"]` section gets a `token_file` (or `token_env`, a
variable read from the environment or from `secrets.env`, which must be chmod 600).
Token files and `secrets.env` readable by others are refused.

Then:

```sh
orca-tg check                                         # tokens, owner chat, Orca reachable
systemctl --user enable --now orca-telegram-gateway   # start the daemon
journalctl --user -u orca-telegram-gateway -f         # logs (tokens are never logged)
```

## How an Orca bot sends

```sh
orca-tg send --bot "Main delivery" "Build finished"
orca-tg send --bot "Main delivery" --file /abs/chart.png "Weekly numbers"
orca-tg send --bot "Main delivery" --file /abs/demo.mp4 --file /abs/notes.pdf
echo "long text" | orca-tg send --bot Sleepe -
```

| Option | Meaning |
| --- | --- |
| `--bot NAME` | Orca bot name, slug or unique prefix. Optional when run from the bot's home (`~/.orca/bots/<bot>/`, read from `bot.json`) or with `$ORCA_TG_BOT`. |
| `--file PATH` | Repeatable. `.jpg/.png/.webp` → photo, video files → video, `.gif` → animation, `.ogg/.opus` → voice, `.mp3/.m4a/…` → audio, anything else → document. |
| `--as KIND` | Force `photo`, `video`, `animation`, `voice`, `audio` or `document`. |
| `--reply-to REF` | Thread under a message (`unified/1234`, as given in a delivered reply). |
| `--via bot\|unified` | In `both` mode, which gateway to use. |
| `--silent` | No notification sound. |
| `--json` | Print `[{"ref", "message_id", "kind"}]`. |

A short text with files becomes the caption of the first file; a long one is sent
first as its own message (split at Telegram's 4096-character limit).

Every sent message is recorded in the map (`~/.local/share/orca-telegram-gateway/gateway.sqlite3`)
with the bot that sent it and, when run inside an Orca agent session, the Orca chat
it came from (`$ORCA_AGENT_SESSION_ID`). `orca-tg map` shows recent entries.

`skill/telegram-gateway/SKILL.md` is a ready-made skill that teaches an Orca bot all
of this; copy it to `~/.orca/bots/<bot>/skills/telegram-gateway/SKILL.md`.

## How replies come back

The daemon long-polls each gateway. For each message it receives:

1. **Allowlist**: anything not from an `allowed_user_ids` user in a private chat is
   dropped silently.
2. **Commands** (`/…`) are handled (see below).
3. **Replies** (Telegram reply-to) to a message the gateway sent are looked up in
   the map and delivered to the bot that sent it, in the Orca chat it was sent from
   (falling back to the bot's Home Chat if that chat is gone). Replying to one of
   your own earlier messages that was routed to a bot goes to the same bot.
4. **Anything else**: the unified bot answers with a hint; a per-bot gateway follows
   `non_reply` (`hint`, `home` = deliver to the bot's Home Chat, or `ignore`).

Delivery uses `orca orchestration send --to "bot:<name>" --type handoff
[--chat <id>] --subject … --body-file …`: it wakes the bot like any handoff,
works from a plain `systemd --user` service, and needs no webhook URL or public
endpoint. (A webhook automation per bot would also work, but its URL can only be
copied by hand from the automation card, and it adds an HTTP hop for no gain on the
same machine.)

The delivered body contains your text, the quoted message you replied to, the local
paths of downloaded attachments (`~/.local/share/orca-telegram-gateway/inbox/<gateway>/`)
and the exact `orca-tg send --reply-to …` line the bot can use to answer. Albums
arrive as one delivery. When delivery succeeds the gateway reacts 👍 to your
message; if Orca is unreachable the message stays queued (it survives restarts) and
is retried every 30 s, and after 5 failed attempts you get a ⚠️ answer.

## Reminder hook (opt-in per bot)

Bots forget to send things. With `remind = true` on a bot, a Claude Code `Stop` hook
in that bot's home (`~/.orca/bots/<bot>/.claude/settings.json`) checks each turn when
it ends and, at most once per turn, tells the bot to send the result if all of this
holds:

- the turn was started by Orca mail with a result (`worker_done`, or a `handoff`,
  which includes Telegram replies), or the bot ran `orca bot item done` or set an
  item to `needs-you`;
- you did not type the message that started the turn (then you are at the computer);
- nothing was sent with `orca-tg send` during the turn.

The bot then either sends a summary or says in one line why it doesn't need to; the
hook never fails a turn.

```toml
[bots."Main delivery"]
label = "📦"
remind = true
```

```sh
orca-tg hook install     # add the hook where remind = true, remove it elsewhere
orca-tg hook status      # per bot: remind on/off, hook installed, last run and result
orca-tg hook uninstall   # remove it from every bot home
```

Re-run `orca-tg hook install` after changing `remind`. Each run is logged to
`~/.local/share/orca-telegram-gateway/hook.log`. Claude Code skips project hooks in a
folder whose trust was declined (`hasTrustDialogAccepted: false` for the bot home in
`~/.claude.json`); `hook status` showing "never ran" for an active bot usually means that. Other settings and hooks in
the bot's `.claude/settings.json` are kept.

## Commands

Registered with `setMyCommands` at startup, so they appear in Telegram's menu
(`orca-tg commands` re-registers them).

| Command | Unified | Per-bot | What it does |
| --- | :---: | :---: | --- |
| `/help` | ✓ | ✓ | How the gateway works and the command list. |
| `/bots` | ✓ | ✓ | The Orca bots on this gateway: active/paused, open items, how many need you. |
| `/status [bot]` | ✓ | ✓ | Open items (`orca bot item list`), *Needs you* first with their question. Per-bot: its own bot. |
| `/to <bot> <text>` | ✓ | | Start a conversation: delivers `<text>` (and any attachment) to that bot's Home Chat. |
| `/<slug> <text>` | ✓ | | Shortcut for `/to`, one per bot (`/main_delivery`, `/sleepe`, …). |

Adding a command is one function in `orca_tg/commands.py`:

```python
@command("ping", "Check the gateway is alive", modes=("unified", "per-bot"))
def cmd_ping(ctx: CommandContext, args: str) -> Reply:
    return Reply(text="pong")          # or Reply(deliver_to="Sleepe", deliver_text=args)
```

It shows up in `/help` and the Telegram menu automatically.

## Limits

- Bot API uploads: 50 MB. Videos over it (or not MP4) are re-encoded with ffmpeg
  to H.264 720p (CRF 28, then 32, then a bitrate fitted to the duration). Other files
  over 50 MB are refused. Photos over 10 MB are sent as documents.
- Bot API downloads: 20 MB. Bigger attachments in your replies are reported to the
  bot by name but not downloaded.
- Captions: 1024 characters; messages: 4096 (split automatically).
- A bot can't message you until you press **Start** in it.
- Only one process may poll a token: don't run the daemon twice, and don't reuse a
  token that another tool (e.g. a webhook) is using.
- Edited messages, reactions and messages in groups are ignored.

## Development

```sh
python3 -m unittest discover -s tests       # offline: Bot API and Orca are mocked
scripts/secret-scan.sh
```

Dry runs: `ORCA_TG_MOCK=/tmp/tgmock orca-tg send …` writes Bot API calls to
`/tmp/tgmock/<gateway>.calls.jsonl` instead of calling Telegram; with the same variable
the daemon reads updates from `/tmp/tgmock/<gateway>.updates.jsonl`.
`orca-tg daemon --dry-run` logs the `orca` deliveries instead of running them.

## License

MIT
