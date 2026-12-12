# telegram-ghost

A Telegram **userbot**: it logs in as *your* account (MTProto, via [Telethon](https://github.com/LonamiWebs/Telethon)),
reads the chats you choose, and alerts you when something matters, loudly enough to get through Android's
**Do Not Disturb** if you want it to.

> **Why a userbot and not a regular bot?** A Bot API bot sees only chats it has been added to, and admins must
> invite it. Watching groups and channels *as you* requires a user session. That session can do anything your
> account can do, so treat the session file like a password.

## Features

- Rules per chat or channel: keywords, regex, specific senders, forum topics, exclusions (words, regex, senders,
  topics), "mentions me", active hours (`22:00-08:00`), cooldowns
- Two alert levels: `notify` (normal push) and `wake` (urgent: overrides DND, repeats, or places phone calls)
- Notifiers: **Pushover** (default; emergency priority), **ntfy**, **Telegram bot**, **Twilio** voice calls
- Reliability:
  - auto-reconnect forever
  - catches up on updates missed while disconnected
  - a **polling safety net** for updates Telegram drops
  - dedupe across the update stream and the poller
  - albums alert once
  - stale messages are ignored after downtime
- Monitoring: a container healthcheck that needs a real API round-trip, plus an optional dead man's switch
  (e.g. healthchecks.io) for when the bot itself dies
- Control from your phone: type commands in your **Saved Messages**:
  `/ghost status | rules | arm | disarm 8h | pause 2h | resume | test wake | pin`, and a pinned
  live status message at the top of that chat

## Quick start (Docker or Podman)

1. Get `api_id`/`api_hash` at <https://my.telegram.org> → *API development tools*.
2. Configure:
   ```bash
   cp .env.example .env                 # fill TG_API_ID, TG_API_HASH, PUSHOVER_APP_TOKEN, PUSHOVER_USER_KEY
   cp config.example.yaml config.yaml   # define your rules
   ```
3. Log in once. This is interactive: Telegram sends a code to your app, and you may need your 2FA password.
   The session is stored in the `ghost-data` volume.
   ```bash
   docker compose run --rm ghost login
   docker compose run --rm ghost list-chats      # copy ids/usernames into config.yaml
   docker compose run --rm ghost list-topics -1001234567890   # topic ids/titles of a forum group
   docker compose run --rm ghost check-config
   docker compose run --rm ghost test-alert --level wake
   ```
4. Run:
   ```bash
   docker compose up -d && docker compose logs -f
   ```

With Podman, replace `docker compose` with `podman compose` (or `podman-compose`). On SELinux hosts, add `,Z`
to the config mount in `compose.yaml`. To run without compose:

```bash
podman build -t telegram-ghost .
podman volume create ghost-data
podman run -it --rm --env-file .env -v ghost-data:/data -v ./config.yaml:/config/config.yaml:ro telegram-ghost login
podman run -d --name telegram-ghost --restart unless-stopped --env-file .env \
  -v ghost-data:/data -v ./config.yaml:/config/config.yaml:ro telegram-ghost
```

To survive reboots with rootless Podman, use `podman generate systemd --new` or a Quadlet `.container` unit,
plus `loginctl enable-linger`.

### Local development

```bash
uv venv && uv pip install -e '.[dev]'
.venv/bin/pytest
TG_SESSION=./data/ghost GHOST_CONFIG=config.yaml .venv/bin/ghost login
```

## Configuration

See [`config.example.yaml`](config.example.yaml). In short:

```yaml
rules:
  - name: prod-alerts
    chats: ["@my_alerts_channel", -1001234567890]   # @username, t.me link, or id from `ghost list-chats`
    level: wake                  # wake | notify
    match:
      keywords: ["CRITICAL"]     # case-insensitive; any keyword OR the regex
      regex: '\bP[01]\b'
      exclude_keywords: ["resolved"]  # any of these vetoes the message (also: exclude_regex)
      from_users: ["@alice"]     # optional sender filter
      exclude_users: ["@noisy_bot"]
      topics: ["Incidents", 42]  # forum groups: only these topics (title or id; also: exclude_topics)
      mentions_me: false
    active_hours: "22:00-08:00"  # optional, in settings.timezone
    cooldown: 300
    notifiers: [pushover, twilio]  # default: all configured
    delay: 60                    # optional: hold the alert, send only if the message still matches then
```

Conditions are ANDed. A rule without conditions matches **every** message in its chats, which in a forum group
means every topic. To watch a single topic of a group with topics, set `match.topics`; `ghost list-topics <chat>`
prints the ids and titles, and the id is also the number after the group in a topic link (`t.me/c/<group>/<topic>`).
To combine rules with OR, add more rules.

## Delayed alerts: don't page if someone already took it

Some sources post an alert and then **edit the same message** as it is handled: a status line changes from
"new" to "in progress", a verdict appears, it gets resolved. If you are awake and take it yourself, you don't
want to be paged. Give the rule a `delay` and make its `match` describe an alert *nobody has taken yet*:

```yaml
- name: new-incidents
  chats: [-1001111111111]
  level: wake
  delay: 60                          # wait a minute before paging
  match:
    regex: 'Status: NEW'             # still untouched...
    exclude_regex: 'Verdict: (?!none)'  # ...and no verdict set
```

How it works:

- When the rule fires, the alert is **held** for `delay` seconds.
- An edit that makes the message stop matching (status changed, verdict set, resolved, deleted) drops the held
  alert at once. Edits that keep it matching (e.g. an automatic "assignee changed" history line) don't.
- When the delay is up, the bot reads the message again (one request per chat) and pages only if it still matches.
  This catches edits Telegram never delivered. The page shows the message as it is at that moment.
- A cancelled held alert doesn't start the rule's `cooldown`. Pause and disarm are checked again when the delay is up.
- Held alerts are saved in `ghost-state.json` and survive restarts. After downtime, messages that were edited
  in the meantime so that they no longer match aren't in the catch-up summary.

**Stopping a page that already went out:** for every `wake` alert (with or without `delay`), the bot keeps
watching the message while the page can still repeat: Pushover's `expire`, or the Twilio follow-up calls. It reacts
to edits and re-reads every 30 s. As soon as the message stops matching, it cancels the Pushover emergency repeats
(emergency pages are tagged per message) and any Twilio call not yet placed. Taking the alert in your tool silences
your phone.

Tip: test `match` against the edited versions of a real message with `ghost check-config` and a few `regex`
experiments before relying on it. Watch the log: it says why each held alert was sent or dropped.

## Waking up through Android Do Not Disturb

Android lets an app's notifications through DND only when **both** of these hold:

1. **The app is allowed to interrupt.** Go to Settings → Notifications → Do Not Disturb (called **Modes** on
   Android 15/16; the menu differs by vendor) → *Apps* → add the app.
2. **The app posts on a channel marked "Override Do Not Disturb"**, or plays sound on the **alarm** stream, which DND
   lets through by default.

Battery optimisation is the other way alerts get lost. For the receiving app, set Settings → Apps → *app* →
Battery → **Unrestricted**. On Samsung, also add it to *Never sleeping apps*. On Xiaomi, enable *Autostart*.

Pushover is the configured default. The other options remain available.

### 1. ntfy (free, open source, self-hostable)

`level: wake` sends **priority 5 (max)**.

- Install ntfy (Play Store or F-Droid) and subscribe to your `NTFY_TOPIC`. Use a long random name: on public
  ntfy.sh the topic name is the only secret. You can self-host and set `token` instead.
- In the subscription's settings, turn on **"Keep alerting for highest priority"**. This makes the alert insistent:
  it keeps ringing until you dismiss it. Also enable the DND override for that subscription or for its
  max-priority notification channel. (Android settings → Apps → ntfy → Notifications → channel *Max priority* →
  **Override Do Not Disturb**.)
- Add ntfy to the DND/Modes *Apps* exceptions, as in step 1 above.
- On phones without Google services, or if FCM is unreliable, enable **Instant delivery**. It keeps a websocket open.

### 2. Pushover ($5 one-time per platform): emergency priority (default)

`level: wake` sends **priority 2 (emergency)**. The alert repeats every `retry` seconds until you acknowledge it
in the app, or until `expire` passes. On Android it can sound through the **alarm channel**, like an alarm clock.
Allow Pushover under Settings → Do Not Disturb → Apps, and enable its DND override in the app's settings.
You may have to repeat this after picking new alert sounds.

Setup:
1. Create an account at <https://pushover.net> and install the Android app. Your **user key** is on the dashboard.
2. *Create an Application/API Token* → that's `PUSHOVER_APP_TOKEN`. Put both in `.env`.
3. In the Android app's settings, enable the DND override / alarm-stream option for emergency messages and give the
   app DND access when asked. Set its battery mode to *Unrestricted*.
4. Emergency alerts keep repeating until you tap **Acknowledge** in the app.
   `retry` (≥30 s) and `expire` (≤3 h) control how often and for how long. Pushover stops after 50 repeats.
5. A short ding every 30–60 s won't wake most people. Set `wake_sound: persistent` (or `alien`, `echo`,
   `updown`): these are Pushover's long sounds. In the app, have emergency messages play through the
   **alarm** channel, then turn the phone's **alarm volume** up. On Android, alarm volume is separate from the
   notification volume.

### 3. Twilio phone call: the strongest backup

The phone dialer is the most privileged app on the phone. In DND/Modes → *People* → *Calls*, either:

- enable **"Allow repeat callers"**: a second call from the same number within 15 minutes rings through. The
  default `calls: 2` does exactly this. Or
- save the Twilio number as a contact, **star** it, and allow *Starred contacts*.

This costs a few cents per call. Use it as an extra notifier on `wake` rules, together with Pushover.

### 4. Telegram bot (free, least reliable)

Alerts arrive as messages from your own bot (`telegram_bot` notifier). Telegram on Android supports per-chat
custom notifications. You can then try marking that chat's notification channel *Override DND*. Delivery still
depends on Telegram's push, and no repeat or alarm stream is used. Use it for `notify`, not for waking up.

### Test it for real

Turn DND on, lock the phone, run `/ghost test wake` from Saved Messages, and put the phone across the room.
Re-test after Android or app updates: OEM updates are known to reset these permissions.

## Arming and disarming paging

`level: wake` rules *page* you: they override DND, repeat, or place calls. When you're off call, disarm paging
instead of pausing everything:

```
/ghost disarm        # until you re-arm
/ghost disarm 8h     # re-arms itself after 8 hours
/ghost arm
```

While disarmed, wake rules still fire but are delivered as `notify` (normal priority, no Twilio call unless
`twilio.on_notify` is set), with a "[paging disarmed]" marker. `/ghost pause` still silences everything. Both
states are saved to `ghost-state.json` next to the session (override with `GHOST_STATE_FILE`), so a restart
doesn't silently re-arm or un-pause; `/ghost status` and the startup log show the current state.

## Pinned live status

The bot keeps one message pinned at the top of your **Saved Messages** and edits it in place:

```
👻 telegram-ghost · 🟢 armed: paging on
watching 12 chats · 5 rules · pushover, twilio
alerts: 3 · last: 03:12 prod-alerts · Alerts channel
updated 2026-12-10 04:50 CET (refreshes every 1 min; older = bot is down)
/ghost arm · /ghost disarm 8h · /ghost pause 1h · /ghost resume · /ghost help
```

The first line shows 🟢 armed, 🟡 paging disarmed, ⏸ paused, or ⚫ stopped (set on a clean shutdown). It updates
right away after an alert or a control command, and every `status_interval` seconds (default 60) otherwise. If the
bot crashes, the `updated` time stops moving, so an old time means the bot is down. Edits never notify. If you
delete or unpin the message, `/ghost pin` posts a fresh one. Turn it off with `settings.status_pin: false`.

## Reliability notes

- **Updates:** Telegram pushes updates over the open connection, and Telethon reconnects and catches up. For large
  channels, Telegram sometimes delays or skips pushes, so the poller re-reads every watched chat every
  `poll_interval` seconds. Messages are deduped by id, so you never get two alerts for one message.
- **Catching up after downtime.** The bot saves how far it has read in each watched chat to `ghost-state.json`
  (every 30 s and after every alert). After a restart, a crash or an outage, it reads everything that arrived in
  the meantime, up to `catchup_limit` messages per chat, and checks it against the rules **as of when each
  message arrived**: pause, disarmed paging, `active_hours` and cooldowns apply as they would have. If anything
  would have alerted, you get **one** summary ("Missed 3 alerts while down", with the downtime window and a line
  per message), sent at `wake` if any of them would have paged. Nothing that was already alerted is alerted again.
  A chat watched for the first time starts at its newest message. Missed messages are only found once the bot runs
  again, so you still need the dead man's switch below to learn that it is down.
- **Bot death is the real risk.** A crashed container, a revoked session, or a lost network means silence, and
  silence looks like "nothing happened". Set `heartbeat_url` to a [healthchecks.io](https://healthchecks.io)
  check (or similar) that alerts you through ntfy or Pushover when the pings stop. The container healthcheck plus
  `restart: unless-stopped` handles the rest.
- **The session file** (`/data/ghost.session`) is full account access. It is created with mode 600 inside a named
  volume. You can revoke it anytime under Telegram → Settings → Devices.
- **Terms of service:** userbots are permitted through Telegram's API, but abusive automation gets accounts
  limited. This bot only reads and replies in your Saved Messages, which is low risk. Don't use it to spam.

## Project layout

```
src/ghost/
  __main__.py   CLI: run, login, list-chats, list-topics, test-alert, check-config
  app.py        Telethon client, handlers, poller, heartbeat, Saved Messages commands
  rules.py      pure matching / dedupe / cooldown engine (unit-tested)
  notifiers.py  ntfy, Pushover, Telegram bot, Twilio + retrying dispatcher
  config.py     YAML + ${ENV} config schema (pydantic)
```
