# meme-monitor

A self-hosted **"Meme Alerts"** bot — the core of what paid meme-alert services
(e.g. Memelord's "Monitor the Situation") charge a subscription for, minus the
subscription.

It polls meme subreddits, ranks fresh posts by **velocity** (upvotes *per hour*,
not raw score), dedupes reposts, and pushes an alert for anything new that's
climbing fast. Sorting Reddit's `rising`/`new` feeds by upvotes-per-hour
surfaces memes *before* they hit the front page — which is what makes an alert
feel early.

> **Reality check on what these services actually do.** The "always first"
> feeling from paid apps is ~70% automatable (this bot) and ~30% a human who
> lives on **X/Twitter** and hand-curates. X is where memes break first, and
> it's the one source that's now expensive/locked-down. This bot replaces the
> automatable majority; to close the gap, keep a dedicated X list of ~30–50
> meme accounts and skim it twice a day. That combo is the whole trick.

## What it does

- **Sources:** Reddit `rising` + `new` across a configurable list of subreddits.
- **Ranking:** `velocity = score / max(age_hours, floor)` — catches climbers,
  ignores old posts that already peaked and infant posts that just look spiky.
- **Dedup:** post id + image URL always; **perceptual hash** (optional) collapses
  the same meme reposted across subs into one alert.
- **State:** SQLite, so it never re-alerts the same meme across restarts.
- **Alerts:** console always; **Telegram** and/or **ntfy.sh** when configured.

## Quickstart

```bash
cd meme-monitor
pip install -r requirements.txt          # requests is the only hard dep

# See it work with zero setup (prints to console, notifies nothing):
python3 meme_monitor.py --once --dry-run

# Run for real, polling every 5 minutes:
python3 meme_monitor.py --loop --interval 300
```

Optionally `cp config.example.toml config.toml` and tune subreddits/thresholds.
Defaults work out of the box.

## Getting the alerts on your phone

Set secrets as environment variables (or in a `.env` you source). Pick either
or both channels — both are free.

### ntfy.sh (easiest — no account)

```bash
export NTFY_TOPIC="my-secret-meme-topic-9f3k"   # pick something unguessable
```
Install the **ntfy** app, subscribe to that exact topic. Done.

### Telegram

1. Message [@BotFather](https://t.me/BotFather) → `/newbot` → copy the token.
2. Message your new bot once (so it can DM you), then visit
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy your `chat.id`.

```bash
export TELEGRAM_BOT_TOKEN="123456:ABC-..."
export TELEGRAM_CHAT_ID="987654321"
```

## Running it 24/7

A phone can't keep the loop alive in the background, so let a free cloud runner
do it. Pick whichever fits:

### Option A — GitHub Actions (no computer needed; set up from your phone)

A workflow at `.github/workflows/meme-monitor.yml` runs one pass on a schedule
using free Actions minutes. Setup is entirely phone-doable:

1. **Install the [ntfy](https://ntfy.sh/) app** and pick an unguessable topic
   name, e.g. `memes-7yq2x`. Subscribe to it in the app.
2. In the repo on github.com (mobile browser or GitHub app):
   **Settings → Secrets and variables → Actions → New repository secret** →
   name `NTFY_TOPIC`, value `memes-7yq2x`. (Add `TELEGRAM_BOT_TOKEN` /
   `TELEGRAM_CHAT_ID` too if you want Telegram.)
3. **Merge this workflow to your default branch** — scheduled workflows only
   run from the default branch. (You can test it before merging from the
   **Actions** tab → *meme-monitor* → **Run workflow**.)

That's it — memes now land on your phone every ~15 min. The bot's "already
alerted" DB is cached between runs so you don't get repeats. Tune the interval
via the `cron:` line (mind free-minute limits on private repos — see the
comments in the workflow).

### Option B — any always-on machine (Pi, home server, free-tier VM)

**cron** (one pass every 5 min — state lives in `seen.sqlite3`):
```cron
*/5 * * * * cd /path/to/meme-monitor && /usr/bin/python3 meme_monitor.py --once >> monitor.log 2>&1
```

**systemd / a box you leave on:** just run `python3 meme_monitor.py --loop`.

## Tuning

Everything lives in `config.toml` (see `config.example.toml` for all keys):

- Too noisy? raise `min_velocity` / `min_score`.
- Missing things? add earlier/nicher subreddits, lower the thresholds.
- Catching stale stuff? lower `max_age_hours`.

## Extending it (the natural next sources)

The bot is structured so each source is just something that returns `Post`s.
High-value additions, in rough order of effort:

1. **Know Your Meme** trending — confirmed/named memes with context.
2. **Giphy / Tenor** trending APIs — free keys, great for reaction formats.
3. **An X/Twitter list** — the real edge; hardest because the API is pricey.

## Tests

```bash
python3 test_meme_monitor.py     # offline; no network needed
```

## Notes / etiquette

- Reddit's public JSON needs a descriptive User-Agent (set) and light rate
  limits (a handful of subs every few minutes is fine). Heavy use → use OAuth.
- Respect each source's ToS. This is a personal, low-volume monitor.
