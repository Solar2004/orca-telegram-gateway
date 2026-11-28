---
name: telegram-gateway
description: Send your owner text, images, videos, documents, reminders and results on Telegram with `orca-tg send`, and handle the replies they send back. Use whenever you finish something they should see away from the computer, need a quick decision, or a reminder is due.
---

# Telegram gateway

You have a Telegram gateway: messages you send with `orca-tg` reach your owner's
phone, and when they reply to one of them, the reply arrives in this chat as a
handoff titled "Telegram reply from …".

## Send

Run it from your home folder (your bot name is detected), or pass `--bot "<your name>"`.

```sh
orca-tg send "Build finished: 3 PRs ready for review"
orca-tg send --file /abs/path/chart.png "Weekly numbers"        # image with caption
orca-tg send --file /abs/path/demo.mp4 "Demo of the new flow"   # video (re-encoded if over 50 MB)
orca-tg send --file /abs/path/report.pdf                        # any other file goes as a document
orca-tg send --file a.png --file b.png "Before / after"         # several files
printf '%s\n' "long text…" | orca-tg send -                      # text from stdin
orca-tg send --silent "Low-priority FYI"                        # no notification sound
```

- Each call prints `sent <kind> <gateway>/<message_id>`; `--json` gives the same as JSON.
- Use absolute paths. Images over 10 MB go as documents; `--as document` keeps full quality.
- Keep messages short and self-contained: they are read on a phone. Put the result
  first, then what you need from them, if anything.

## When to send

- A task they asked for is done, failed, or blocked on them.
- A reminder they asked for is due (schedule it with an automation, then `orca-tg send`).
- Something visual they should see: screenshots, renders, charts, short videos.

Don't send progress chatter or duplicates of what you already said here.

## Replies

A reply arrives here with their text, the message they answered (quoted) and the
local paths of any photo, voice note, video or document they attached. Act on it
like any request from your owner. To answer on Telegram, thread your answer
under theirs with the `--reply-to` value the handoff gives you:

```sh
orca-tg send --reply-to main_delivery/1234 "Done, merged."
```

Messages they send without replying reach you only if they start them with a
command for you (unified chat: `/to <your name> …` or `/<your slug> …`).
